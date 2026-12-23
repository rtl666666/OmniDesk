"""Low-cardinality measurements. Issue outcomes require explicit feedback."""

import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from prometheus_client import Counter, Gauge, Histogram

modes = Counter("omnidesk_execution", "Decision route and final mode", ["source", "mode"])
cycles = Histogram("omnidesk_cycles", "Action rounds per request", buckets=(1, 2, 3))
dead = Gauge("omnidesk_failed_handoffs", "Unsent transfers needing manual review")
requests = Counter("omnidesk_tasks", "Customer turns by result", ["outcome"])
tools = Counter("omnidesk_tool_calls", "MCP calls by bounded tool name and result", ["tool", "status"])
business = Gauge("omnidesk_issues_24h", "Issues in rolling 24 hours", ["result"])
pending = Gauge("omnidesk_handoffs_pending", "Queued human requests")
cost_per_task = Histogram(
    "omnidesk_task_cost_usd",
    "Cost for fully priced LLM tasks",
    buckets=(0.001, 0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1, 2),
)
unpriced = Counter("omnidesk_unpriced_tasks", "Model tasks without complete price or usage")
budget = Gauge("omnidesk_token_budget", "Rolling 24h token budget")
try:
    budget.set(float(os.getenv("OMNIDESK_TOKEN_BUDGET", "1000000")))
except ValueError:
    budget.set(1000000)
usage = ContextVar("task_usage", default=None)
policy_violations = Counter("omnidesk_policy_violation", "Unexpected cross-scope candidate detected")
fallback = Counter("omnidesk_fallback", "Fallback events", ["component"])


@contextmanager
def task(fields):
    counts = []
    handle = usage.set(counts)
    try:
        yield
    finally:
        requests.labels(fields.get("outcome", "error")).inc()
        if "mode" in fields:
            modes.labels(fields["route"], fields["mode"]).inc()
            cycles.observe(fields["rounds"])
        if counts:
            if None in counts:
                unpriced.inc()
            else:
                total = sum(counts)
                fields["task_cost_usd"] = total
                cost_per_task.observe(total)
        usage.reset(handle)


def rollup(engine):
    with engine.connect() as db:
        result = (
            db.exec_driver_sql(
                """WITH ranked AS (
            SELECT issue,turn_no,outcome,f.helpful,h.id AS handoff_id,
              ROW_NUMBER() OVER (PARTITION BY issue ORDER BY t.created DESC) AS pos
            FROM service_turns t LEFT JOIN feedback f USING(request_id) LEFT JOIN handoffs h ON h.id=t.issue
            WHERE t.created>=%s AND t.intent!='greet'
          ), issues AS (
            SELECT issue, MAX(turn_no) turns,MAX(outcome='escalated' OR handoff_id IS NOT NULL) escalated,
              MAX(IF(pos=1 AND helpful=1 AND outcome='answered',1,0)) solved FROM ranked GROUP BY issue
          ) SELECT COUNT(*) total, SUM(escalated) escalated,
            SUM(solved AND NOT escalated) self_service,SUM(solved AND turns=1 AND NOT escalated) first_contact
            FROM issues""",
                (time.time() - 86400,),
            )
            .mappings()
            .one()
        )
        values = {key: int(n or 0) for key, n in result.items()}
        for k, n in values.items():
            business.labels(k).set(n)
        values["queued"] = db.exec_driver_sql("SELECT COUNT(*) FROM handoffs WHERE state='queued'").scalar()
        pending.set(values["queued"])
        values["failed"] = db.exec_driver_sql("SELECT COUNT(*) FROM handoffs WHERE state='failed'").scalar()
        dead.set(values["failed"])
        return values


@lru_cache(maxsize=1)
def tracer():
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        return None
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(
        resource=Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "omnidesk")})
    )
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=3)))
    return provider.get_tracer("omnidesk")


@contextmanager
def trace(stage, request_id):
    try:
        active = tracer()
    except Exception:
        active = None
        fallback.labels("otel").inc()
    if active is None:
        yield None
        return
    with active.start_as_current_span(
        stage, record_exception=False, set_status_on_exception=False
    ) as current:
        current.set_attribute("request.id", request_id)
        yield current
