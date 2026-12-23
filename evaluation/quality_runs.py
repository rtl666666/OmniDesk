"""Paired evidence replay. The approved labels remain frozen throughout a run."""

import json
import time
from uuid import uuid4

from core.runtime import persist_trace, span, trace_id, trace_owner
from rag.policies import PolicyGraph, Snapshot


def inspect_case(graph, case):
    ids = graph.candidates(case.question)
    rule, state = graph.resolve(case.question)
    hit = rule.id if rule else None
    return dict(
        top=ids[:3],
        rank=ids.index(case.expected_id) + 1 if case.expected_id in ids else 0,
        hit=hit,
        decision=state,
        days=rule.days if rule else None,
        correct=bool(rule and hit == case.expected_id and rule.days == case.expected_days),
    )


def summarize(rows, key):
    items = [r[key] for r in rows if r[key] is not None]
    if not items:
        return None
    return dict(
        n=len(items),
        recall3=sum(0 < a["rank"] <= 3 for a in items) / len(items),
        mrr10=sum(1 / a["rank"] for a in items if a["rank"]) / len(items),
        accuracy=sum(a["correct"] for a in items) / len(items),
    )


def compare(candidate, baseline, record):
    graph = PolicyGraph(candidate)
    old = PolicyGraph(baseline) if baseline else None
    original = {c.id: c for c in baseline.cases} if baseline else {}
    latest = {c.id: c for c in candidate.cases}
    reviews = {r["case_id"]: r["verdict"] for r in record.get("results", [])}
    rows = []
    for key in dict.fromkeys([*original, *latest]):
        case = original.get(key) or latest[key]
        updated = latest.get(key)
        before = inspect_case(old, case) if key in original else None
        after = inspect_case(graph, case)
        changed = bool(
            updated
            and (case.expected_days, case.expected_id) != (updated.expected_days, updated.expected_id)
        )
        actions = []
        if not updated or updated.question != case.question:
            actions.append("恢复原问题，新增问题另用编号")
        if changed:
            actions.append("对照新旧政策原文，确认修改标注的依据")
        if case.expected_id not in graph.by_id:
            actions.append("核查证据是否被删除或改名")
        elif after["decision"] == "clarify":
            actions.append("补问品类、活动或具体售后事项")
        elif after["decision"] == "conflict":
            actions.append("核对例外规则优先级，补充组合条件")
        elif not after["correct"]:
            actions.append("复核生效条款和原标注之间的差异")
        if not after["rank"] or after["rank"] > 3:
            actions.append("检查检索词及切片标题，目标证据未进前三")
        if reviews.get(key) == "days_mismatch":
            actions.append("核对历史答复，按审核过的证据修订话术")
        if reviews.get(key) == "review":
            actions.append("人工确认回复中的时间单位及限定条件")
        rows.append(
            dict(
                id=key,
                before=before,
                after=after,
                label_changed=changed,
                expected=case.expected_id,
                days=case.expected_days,
                actions=actions,
                regression=bool(before and before["correct"] and not after["correct"]),
            )
        )
    paired = [r for r in rows if r["before"]]
    return dict(
        before=summarize(paired, "before"),
        after=summarize(paired or rows, "after"),
        new_cases=len(rows) - len(paired),
        regressions=[r["id"] for r in rows if r["regression"]],
        label_changes=[r["id"] for r in rows if r["label_changed"]],
        rows=rows,
    )


def claim(engine):
    with engine.begin() as db:
        now = time.time()
        row = (
            db.exec_driver_sql(
                """SELECT id,rid,baseline,owner,trace FROM qa_jobs
            WHERE state='queued' OR (state='running' AND expires<%s)
            ORDER BY created LIMIT 1 FOR UPDATE SKIP LOCKED""",
                (now,),
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        lease = str(uuid4())
        db.exec_driver_sql(
            """UPDATE qa_jobs SET state='running',attempts=attempts+1,lease=%s,
            expires=%s WHERE id=%s""",
            (lease, now + 120, row["id"]),
        )
        return dict(row, lease=lease)


def run(engine, job):
    with engine.begin() as db:

        def snapshot(rid):
            return Snapshot.model_validate_json(
                db.exec_driver_sql("SELECT body FROM qa_releases WHERE id=%s", (rid,)).scalar_one()
            )

        new = snapshot(job["rid"])
        old = snapshot(job["baseline"]) if job["baseline"] else None
        raw = db.exec_driver_sql("SELECT report FROM qa_checks WHERE rid=%s", (job["rid"],)).scalar()
    if old and new.group != old.group:
        raise ValueError("group mismatch")
    with span("qa_compare", job=job["id"], release=job["rid"], baseline=job["baseline"]) as fields:
        result = compare(new, old, json.loads(raw or "{}"))
        fields.update(
            cases=len(result["rows"]),
            regressions=len(result["regressions"]),
            changed=len(result["label_changes"]),
        )
        return result


def finish(engine, job, result):
    with engine.begin() as db:
        return db.exec_driver_sql(
            """UPDATE qa_jobs SET state=%s,report=%s,lease=NULL
            WHERE id=%s AND lease=%s AND state='running'""",
            (
                "done" if result else "failed",
                json.dumps(result, ensure_ascii=False) if result else None,
                job["id"],
                job["lease"],
            ),
        ).rowcount


async def worker(engine, once=False):
    import asyncio
    import logging

    async def call(fn, *args):
        return await asyncio.to_thread(fn, engine, *args)

    while True:
        try:
            job = await call(claim)
            if job:
                tid = trace_id.set(job["trace"])
                uid = trace_owner.set(job["owner"])
                try:
                    async with persist_trace(engine):
                        try:
                            result = await call(run, job)
                        except Exception:
                            result = None
                        await call(finish, job, result)
                finally:
                    trace_id.reset(tid)
                    trace_owner.reset(uid)
        except Exception as error:
            if once:
                raise
            logging.warning("quality worker unavailable: %s", type(error).__name__)
            job = None
        if once:
            return
        if not job:
            await asyncio.sleep(2)


if __name__ == "__main__":
    import asyncio

    from core.database import initialize, mysql_engine

    engine = mysql_engine()
    initialize(engine)
    asyncio.run(worker(engine))
