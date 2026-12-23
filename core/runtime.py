"""Request-scoped events and bounded upstream calls."""

import asyncio
import json
import logging
import os
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from threading import Lock

from prometheus_client import Counter, Histogram
from sqlalchemy.exc import SQLAlchemyError

from monitor import telemetry

trace_batch = ContextVar("trace_batch", default=None)
trace_id = ContextVar("trace_id", default="")
parent = ContextVar("parent", default="")
trace_owner = ContextVar("trace_owner", default="")
duration = Histogram("omnidesk_duration_seconds", "Actual call durations", ["stage", "status"])
tokens = Counter("omnidesk_tokens", "Reported tokens", ["model", "direction"])
cost = Counter("omnidesk_cost_usd", "Estimated cost from configured rates", ["model"])
logger = logging.getLogger("omnidesk.events")
if not logger.handlers:
    logger.addHandler(logging.StreamHandler())
logger.propagate = False
logger.setLevel(getattr(logging, os.getenv("OMNIDESK_EVENT_LEVEL", "INFO").upper(), logging.INFO))


def event(stage, **fields):
    if stage.endswith("_fallback") or stage in {"handoff_deferred", "tool_degraded"}:
        telemetry.fallback.labels(stage).inc()
    record = dict(
        trace_id=trace_id.get(), span_id=parent.get(), stage=stage, timestamp=time.time(), **fields
    )
    logger.info(json.dumps(record, ensure_ascii=False))
    batch = trace_batch.get()
    if batch is not None:
        batch.append(
            (
                record["trace_id"],
                trace_owner.get(),
                record["timestamp"],
                json.dumps(record, ensure_ascii=False, default=str),
            )
        )


class TraceBatch:
    """One insert per HTTP request, including spans emitted by worker threads."""

    def __init__(self, engine):
        self.engine = engine
        self.pending = []
        self.lock = Lock()

    def append(self, row):
        with self.lock:
            if self.pending is not None:
                self.pending.append(row)
                return
        # Background profile updates can finish after the HTTP response.
        self.write([row])

    def write(self, rows):
        if not rows:
            return
        try:
            with self.engine.begin() as db:
                db.exec_driver_sql(
                    "INSERT INTO trace_events(trace_id,owner,ts,payload) VALUES(%s,%s,%s,%s)", rows
                )
        except SQLAlchemyError:
            logger.warning("trace persistence unavailable trace_id=%s", rows[0][0])


@asynccontextmanager
async def persist_trace(engine):
    batch = TraceBatch(engine)
    token = trace_batch.set(batch)
    try:
        yield
    finally:
        trace_batch.reset(token)
        with batch.lock:
            rows, batch.pending = batch.pending, None
        await asyncio.to_thread(batch.write, rows)


@contextmanager
def span(stage, **fields):
    root = trace_id.set(trace_id.get() or str(uuid.uuid4()))
    previous = parent.get()
    handle = parent.set(uuid.uuid4().hex[:16])
    start = time.monotonic()
    status = "ok"
    with telemetry.trace(stage, trace_id.get()) as otel:
        try:
            yield fields
        except BaseException as exc:
            status = "error"
            fields["error"] = type(exc).__name__
            raise
        finally:
            if fields.get("success") is False or fields.get("code", 200) >= 500:
                status = "error"
            seconds = time.monotonic() - start
            if stage == "tool":
                result = "denied" if fields.get("reason") == "rejected" else status
                telemetry.tools.labels(fields["name"], result).inc()
            if otel:
                from opentelemetry.trace import StatusCode

                otel.set_status(StatusCode.ERROR if status == "error" else StatusCode.OK)
                fields["otel_trace_id"] = format(otel.get_span_context().trace_id, "032x")
                for k in ("name", "operation", "intent", "outcome", "agent", "model", "code", "route"):
                    if k in fields and fields[k] is not None:
                        otel.set_attribute(k, fields[k])
            duration.labels(stage, status).observe(seconds, exemplar={"trace_id": trace_id.get()})
            event(stage, parent_id=previous, latency_ms=round(seconds * 1000, 2), status=status, **fields)
            parent.reset(handle)
            trace_id.reset(root)


class Breaker:
    """One probe per process after cooldown. No awaits during state transitions."""

    def __init__(self, threshold=5, cooldown=60):
        self.failures = 0
        self.threshold = threshold
        self.cooldown = cooldown
        self.until = 0
        self.probing = False

    @property
    def state(self):
        return "half_open" if self.probing else "open" if self.until else "closed"

    def allow(self):
        if self.probing or time.monotonic() < self.until:
            return False
        self.probing = bool(self.until)
        return True

    def success(self):
        self.failures = self.until = 0
        self.probing = False

    def failure(self):
        self.probing = False
        self.failures += 1
        if self.failures >= self.threshold:
            self.until = time.monotonic() + self.cooldown


_breakers = defaultdict(Breaker)


def record_usage(fields, response, model):
    usage = getattr(response, "usage", None)
    model = getattr(response, "model", None) or model
    fields.update(model=model, cost_usd=None)
    if not usage:
        return
    counts = {
        k: getattr(usage, k, None) or 0
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    }
    fields.update(counts)
    for key, count in counts.items():
        tokens.labels(model, key).inc(count)
    try:
        rates = json.loads(os.getenv("OMNIDESK_USD_PER_MILLION", "{}"))[model]
        value = sum(n * float(rates[k]) for k, n in counts.items() if n) / 1e6
        if 0 <= value < float("inf"):
            fields["cost_usd"] = round(value, 10)
            cost.labels(model).inc(value)
    except (KeyError, TypeError, ValueError):
        pass


model_budget = ContextVar("model_budget", default=None)


@contextmanager
def request_budget(limit=4096):
    handle = model_budget.set({"remaining": limit, "calls": 0})
    try:
        yield model_budget.get()
    finally:
        model_budget.reset(handle)


async def generate(client, stage, **kwargs):
    models = [kwargs.pop("model")]
    alternate = os.getenv("OMNIDESK_BACKUP_MODEL", "").strip()
    if alternate and alternate not in models:
        models.append(alternate)
    for i, model in enumerate(models):
        budget = model_budget.get()
        if budget is not None:
            # Conservative preflight for input plus the full requested output allowance.
            charge = len(json.dumps(kwargs, ensure_ascii=False, default=str).encode("utf8")) + kwargs.get(
                "max_tokens", 0
            )
            if budget["calls"] >= 5 or charge > budget["remaining"]:
                event("budget_fallback", operation=stage)
                raise RuntimeError("model budget")
            budget["remaining"] -= charge
            budget["calls"] += 1
        breaker = _breakers[model]
        try:
            with span(
                "llm",
                operation=stage,
                model=model,
                backup=bool(i),
                input_tokens=None,
                output_tokens=None,
                cost_usd=None,
            ) as fields:
                if not breaker.allow():
                    raise RuntimeError("模型熔断中")
                try:
                    response = await asyncio.wait_for(
                        client.messages.create(model=model, **kwargs),
                        float(os.getenv("OMNIDESK_LLM_TIMEOUT", "15")),
                    )
                except BaseException:
                    breaker.failure()
                    raise
                breaker.success()
                record_usage(fields, response, model)
                task_usage = telemetry.usage.get()
                if task_usage is not None:
                    task_usage.append(fields.get("cost_usd"))
                return response
        except Exception:
            if i + 1 == len(models):
                raise
