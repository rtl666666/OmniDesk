"""Only synthetic, manually approved scenarios leave the review queue."""

import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from core.access import Identity, admin
from evaluation.contracts import Scenario, Strict, snapshot

router = APIRouter(prefix="/eval/cases", tags=["regressions"])

# Derive negative feedback from the current vote, including votes predating this feature.
SOURCE = """ FROM service_turns t LEFT JOIN feedback f USING(request_id)
    LEFT JOIN eval_reviews v USING(request_id)
    WHERE (f.helpful=0 OR v.request_id IS NOT NULL) """


@router.get("")
def queue(
    state: Literal["pending", "approved", "rejected"] = "pending",
    offset: int = Query(default=0, ge=0),
    actor: Identity = Depends(admin),
):
    with actor.directory.connect() as db:
        rows = (
            db.exec_driver_sql(
                """SELECT t.request_id,t.created,t.intent,t.outcome,t.turn_no,
            IF(f.helpful=0,'negative',v.trigger_reason) AS trigger_reason,v.reviewer,v.reviewed,v.scenario"""
                + SOURCE
                + """ AND COALESCE(v.state,'pending')=%s ORDER BY t.created DESC,t.request_id LIMIT 51 OFFSET %s""",
                (state, offset),
            )
            .mappings()
            .all()
        )
    return dict(items=[dict(row) for row in rows[:50]], more=len(rows) > 50)


class Decision(Strict):
    action: Literal["approve", "reject"]
    scenario: Scenario | None = None


@router.post("/{request_id}")
def review(request_id: UUID, body: Decision, actor: Identity = Depends(admin)):
    if (body.action == "approve") != (body.scenario is not None):
        raise HTTPException(422, "通过时必须提供脱敏回归样本，忽略时不保存内容")
    key = str(request_id)
    state = "approved" if body.scenario else "rejected"
    content = body.scenario.model_dump_json(exclude_defaults=True) if body.scenario else None
    with actor.directory.connect() as db:
        # Serialize competing decisions even when the only source is a feedback row.
        db.exec_driver_sql(
            "SELECT request_id FROM service_turns WHERE request_id=%s FOR UPDATE", (key,)
        ).first()
        item = db.exec_driver_sql(
            "SELECT v.state,COALESCE(v.trigger_reason,'negative') AS trigger_reason"
            + SOURCE
            + " AND t.request_id=%s",
            (key,),
        ).first()
        if not item:
            raise HTTPException(404, "未找到待审核请求")
        if item.state not in (None, "pending"):
            raise HTTPException(409, "该请求已审核")
        if actor.directory._resolve(db, actor.session) != actor:
            raise HTTPException(403, "权限已变化")
        db.exec_driver_sql(
            """INSERT INTO eval_reviews(request_id,trigger_reason,state,scenario,reviewer,reviewed)
            VALUES(%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE state=%s,scenario=%s,reviewer=%s,reviewed=%s""",
            (key, item.trigger_reason, *((state, content, actor.username, time.time()) * 2)),
        )
    return dict(state=state)


@router.get("/export")
def export(actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        cases = [
            Scenario.model_validate_json(s)
            for s in db.exec_driver_sql(
                "SELECT scenario FROM eval_reviews WHERE state='approved' ORDER BY reviewed,request_id"
            ).scalars()
        ]
    if not cases:
        raise HTTPException(409, "没有已审核样本")
    return snapshot(cases)
