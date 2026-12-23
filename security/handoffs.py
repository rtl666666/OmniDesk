"""Persistent handoff queue. Replays only the same ticket ID, never a refund."""

import asyncio
import time

from fastapi import HTTPException

from agents.specialists import public_query
from core.runtime import event, trace_id

REASONS = {
    "requested": "用户要求人工",
    "legal": "投诉或法律赔偿",
    "emotion": "强烈不满",
    "round_limit": "同一问题已沟通三轮",
    "unclear": "多次澄清未解决",
    "feedback": "连续未解决",
    "policy": "条款缺失或有冲突",
    "failure": "服务连续不可用",
    "existing": "继续人工处理",
    "evidence": "多次缺少依据",
}


def feedback(actor, issue):
    with actor.directory.connect() as db:
        return list(
            db.exec_driver_sql(
                """SELECT f.helpful FROM service_turns t JOIN feedback f USING(request_id)
            WHERE t.owner=%s AND t.issue=%s ORDER BY t.created DESC LIMIT 2""",
                (actor.username, issue),
            ).scalars()
        )


def record(actor, issue, turn, intent, outcome, signal=None):
    with actor.directory.connect() as db:
        db.exec_driver_sql(
            "INSERT INTO service_turns VALUES(%s,%s,%s,%s,%s,%s,%s)",
            (trace_id.get(), actor.username, issue, turn, intent, outcome, time.time()),
        )
        if signal:
            db.exec_driver_sql(
                "INSERT INTO eval_reviews(request_id,trigger_reason) VALUES(%s,%s)", (trace_id.get(), signal)
            )


def enqueue(actor, key, reason, summary):
    actor.check()
    with actor.directory.connect() as db:
        db.exec_driver_sql(
            """INSERT IGNORE INTO handoffs(id,buyer,revision,reason,summary,state,next_try)
            VALUES(%s,%s,%s,%s,%s,'queued',%s)""",
            (key, actor.username, actor.revision, reason, summary, time.time() + 20),
        )


def job(directory, key=None):
    with directory.connect() as db:
        if not key:
            key = db.exec_driver_sql(
                """SELECT id FROM handoffs WHERE state='queued' AND next_try<=%s
                ORDER BY next_try LIMIT 1 FOR UPDATE SKIP LOCKED""",
                (time.time(),),
            ).scalar()
        if not key:
            return None
        row = (
            db.exec_driver_sql(
                """SELECT h.*,u.active,u.revision current_revision,u.role FROM handoffs h
            JOIN users u ON u.username=h.buyer WHERE h.id=%s FOR UPDATE""",
                (key,),
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        if not row["active"] or row["role"] != "buyer" or row["revision"] != row["current_revision"]:
            db.exec_driver_sql("UPDATE handoffs SET state='blocked' WHERE id=%s", (key,))
            return None
        if row["state"] in ("failed", "blocked"):
            return None
        if row["state"] == "queued" and row["attempts"] >= 5:
            db.exec_driver_sql("UPDATE handoffs SET state='failed' WHERE id=%s", (key,))
            event("handoff_exhausted")
            return None
        db.exec_driver_sql(
            "UPDATE handoffs SET next_try=%s,attempts=attempts+1 WHERE id=%s",
            (time.time() + min(300, 10 * 2 ** min(5, row["attempts"])), key),
        )
        return row


def complete(directory, key):
    with directory.connect() as db:
        db.exec_driver_sql("UPDATE handoffs SET state='sent',summary='' WHERE id=%s", (key,))


async def deliver(directory, key=None):
    row = await asyncio.to_thread(job, directory, key)
    if not row:
        if key:
            with directory.connect() as db:
                state = db.exec_driver_sql("SELECT state FROM handoffs WHERE id=%s", (key,)).scalar()
            if state == "failed":
                return {"state": "failed"}
            raise HTTPException(403, "权限已变化，请重新登录")
        return None
    try:
        result = await directory.gateway.send(
            row["buyer"],
            "buyer",
            "handoff",
            dict(
                case_id=row["id"],
                reason=row["summary"],
                priority=2 if row["reason"] in ("legal", "emotion", "requested") else 1,
            ),
        )
    except HTTPException:
        with directory.connect() as db:
            db.exec_driver_sql(
                "UPDATE handoffs SET state='failed' WHERE id=%s AND attempts>=5 AND state='queued'",
                (row["id"],),
            )
        if row["attempts"] >= 4 and row["state"] == "queued":
            return {"state": "failed"}
        event("handoff_deferred")
        return None
    await asyncio.to_thread(complete, directory, row["id"])
    return result


async def worker(directory):
    while True:
        try:
            if await deliver(directory):
                continue
        except Exception as exc:
            event("handoff_retry_error", error=type(exc).__name__)
        await asyncio.sleep(3)


async def transfer(actor, key, reason, q, prev):
    # Only include the current problem. Never forward arbitrary attachments or prior conversations.
    summary = REASONS[reason] + " · " + public_query(q)[:300]
    if reason in ("requested", "round_limit", "feedback", "existing") and prev.get("message"):
        summary += " / " + public_query(prev["message"])[:200]
    await asyncio.to_thread(enqueue, actor, key, reason, summary)
    result = await deliver(actor.directory, key)
    event("handoff", reason=reason, queued=not bool(result))
    if result and result["state"] == "failed":
        return "工单尚未送达，已标记为待人工重试。", dict(state="failed", reason=reason)
    if result:
        return "已转交人工客服，请在「我的售后」查看接单与回复。", dict(**result, reason=reason)
    return "人工请求已保存，商城暂时不可用。系统会自动重试，请稍后查看「我的售后」。", dict(
        state="queued", reason=reason
    )
