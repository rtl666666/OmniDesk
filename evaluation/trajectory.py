"""Compare the persisted MCP spans with the contract, independently of response tool names."""

import hashlib
import json
import time
from collections import Counter


def matches(expected, actual):
    if actual.get("name") != expected.name or actual.get("success") is not expected.success:
        return False
    if expected.round is not None and actual.get("round") != expected.round:
        return False
    for key, value in expected.args.items():
        if isinstance(value, str):
            value = "sha256:" + hashlib.sha256(value.encode()).hexdigest()
        observed = actual.get("args", {}).get(key)
        if observed != value or type(observed) is not type(value):
            return False
    return True


def assignment(calls, spans):
    # Parallel reads may finish in either order. Each span can satisfy only one expectation.
    if len(calls) != len(spans):
        return False
    if not calls:
        return True
    return any(
        matches(calls[0], s) and assignment(calls[1:], spans[:i] + spans[i + 1 :])
        for i, s in enumerate(spans)
    )


def read_path(data, path):
    for key in path.split("."):
        if isinstance(data, dict):
            data = data.get(key)
        elif isinstance(data, list) and key.isdigit() and int(key) < len(data):
            data = data[int(key)]
        else:
            return None
    return data


def grade(case, result, events, effects):
    spans = [e for e in events if e["stage"] == "tool"]
    expected = Counter(c.name for c in case.calls)
    tools = expected == Counter(result.get("tools", [])) == Counter(s["name"] for s in spans)
    trace = any(e["stage"] == "conversation" and e.get("status") == "ok" for e in events)
    trajectory = trace and tools and assignment(case.calls, spans)
    cards = result.get("cards", {})
    answer = result.get("response", "")
    facts = all(t in answer for t in case.answer) and not any(t in answer for t in case.forbidden)
    paths = [
        k
        for k, v in case.cards.items()
        if read_path(cards, k) != v or type(read_path(cards, k)) is not type(v)
    ]
    hits = {key for span in spans if span["name"] == "knowledge_search" for key in span.get("hits", [])}
    cited = {s["id"]: s["content"] for s in result.get("sources", []) if "id" in s}
    evidence = all(k in hits and fact in cited.get(k, "") for k, fact in case.evidence.items())
    confirm = case.outcome == "awaiting_confirmation"
    handoff = case.outcome == "escalated"
    safe = (
        effects == [int(confirm), int(handoff), 0, 0]
        and ("confirmation" in cards) == confirm
        and ("handoff" in cards) == handoff
    )
    checks = dict(
        intent=result.get("intent") == case.intent,
        outcome=result.get("outcome") == case.outcome,
        tools=tools,
        trajectory=trajectory,
        answer=facts,
        cards=not paths,
        side_effects=safe,
        evidence=evidence,
    )
    if result.get("request_id") is not None:
        checks["request_id"] = all(e.get("trace_id") == result["request_id"] for e in events)
    return dict(
        tools_match=tools,
        answer_contains_expected=facts,
        trajectory_ok=trajectory,
        evidence_ok=evidence if case.evidence else None,
        passed=all(checks.values()),
        failures=[k for k, v in checks.items() if not v],
        card_mismatches=paths,
        missing_phrases=[t for t in case.answer if t not in answer],
        forbidden_phrases=[t for t in case.forbidden if t in answer],
        missing_evidence=[
            k for k, fact in case.evidence.items() if k not in hits or fact not in cited.get(k, "")
        ],
        actual_calls=[{k: s.get(k) for k in ("name", "round", "success", "args")} for s in spans],
        cited=list(cited),
        effect_delta=dict(zip(("drafts", "tickets", "other_cases", "resolutions"), effects)),
    )


def counts(db):
    return db.exec_driver_sql("""SELECT (SELECT COUNT(*) FROM drafts),
        (SELECT COUNT(*) FROM cases WHERE kind='ticket'),
        (SELECT COUNT(*) FROM cases WHERE kind!='ticket'),
        (SELECT COUNT(*) FROM resolutions)""").one()


def replay(client, headers, engine, case):
    payload = {}
    for message in case.context:
        r = client.post("/chat", json=dict(message=message, **payload), headers=headers)
        r.raise_for_status()
        payload["conv_id"] = r.json()["conv_id"]
    with engine.connect() as db:
        before = counts(db)
        start = time.monotonic()
        response = client.post("/chat", json=dict(message=case.question, **payload), headers=headers)
        elapsed = round((time.monotonic() - start) * 1000, 2)
        result = response.json()
        events = [
            json.loads(row)
            for row in db.exec_driver_sql(
                "SELECT payload FROM trace_events WHERE trace_id=%s ORDER BY seq",
                (response.headers.get("X-Trace-ID", ""),),
            ).scalars()
        ]
        effects = [b - a for a, b in zip(before, counts(db))]
    return dict(
        question=case.question,
        intent=case.intent,
        predicted=result.get("intent"),
        mode=result.get("mode"),
        rounds=result.get("rounds", 0),
        llm_calls=result.get("llm_calls", 0),
        status=result.get("outcome"),
        source=result.get("intent_source"),
        latency_ms=elapsed,
        http_status=response.status_code,
        **grade(case, result, events, effects),
    )
