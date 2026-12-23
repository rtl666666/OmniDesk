"""After-sales QA, review and atomic activation. A snapshot is scoped to one group."""

import json
from pathlib import Path
from fastapi.responses import FileResponse
from rag.active import lookup
import time
from uuid import uuid4, UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field

from core.access import Identity, admin, Group, current
from core.runtime import span, trace_id
from rag.policies import Case, Snapshot, PolicyGraph, Strict, Text, evaluate, PII
from rag.r2r import remote_rank, fingerprint

router = APIRouter(prefix="/quality", tags=["客服知识治理"])


@router.get("/console", include_in_schema=False)
def console():
    return FileResponse(
        Path(__file__).with_name("quality.html"),
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        },
    )


@router.get("/sample", dependencies=[Depends(admin)])
def sample():
    return Snapshot.model_validate_json(
        (Path(__file__).resolve().parents[1] / "examples/returns.json").read_text(encoding="utf8")
    )


class Revision(Strict):
    generation: int = Field(ge=0)
    reason: str = Field(min_length=2, max_length=120)
    reviewed_run: UUID | None = None


class Replay(Strict):
    cases: list[Case] = Field(min_length=1, max_length=200)


class Probe(Strict):
    question: Text


def head(db, group, lock=False):
    if lock:
        db.exec_driver_sql("INSERT IGNORE INTO qa_heads(scope) VALUES(%s)", (group,))
    return db.exec_driver_sql(
        "SELECT active_id,generation FROM qa_heads WHERE scope=%s" + (" FOR UPDATE" if lock else ""),
        (group,),
    ).first() or (None, 0)


def load(db, rid):
    row = db.exec_driver_sql("SELECT body FROM qa_releases WHERE id=%s", (str(rid),)).first()
    if not row:
        raise HTTPException(404, "未找到知识版本")
    return Snapshot.model_validate_json(row[0])


def audit(db, actor, snapshot, rid, action, generation, reason):
    db.exec_driver_sql(
        """INSERT INTO qa_events(scope,rid,action,actor,generation,reason,trace,created)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (snapshot.group, rid, action, actor.username, generation, reason, trace_id.get(), time.time()),
    )


def enqueue(db, rid, baseline, generation, actor):
    job = str(uuid4())
    db.exec_driver_sql(
        """INSERT INTO qa_jobs(id,rid,baseline,generation,owner,trace,state,created)
        VALUES(%s,%s,%s,%s,%s,%s,'queued',%s)""",
        (job, str(rid), baseline, generation, actor.username, trace_id.get(), time.time()),
    )
    return job


@router.get("/versions/{rid}/comparison")
def comparison(rid: UUID, actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        snapshot = load(db, rid)
        active, generation = head(db, snapshot.group)
        row = (
            db.exec_driver_sql(
                """SELECT id,state,trace,attempts,report,baseline,generation FROM qa_jobs
             WHERE rid=%s ORDER BY generation DESC LIMIT 1""",
                (str(rid),),
            )
            .mappings()
            .first()
        )
        if not row:
            return {"state": "absent"}
        return dict(
            row,
            report=json.loads(row["report"]) if row["report"] else None,
            baseline_chunks=load(db, row["baseline"]).chunks
            if row["baseline"] and row["state"] == "done"
            else [],
            stale=row["generation"] != generation,
            active=active,
        )


@router.post("/versions/{rid}/comparison")
def retry_comparison(rid: UUID, actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        snapshot = load(db, rid)
        active, generation = head(db, snapshot.group, True)
        row = db.exec_driver_sql(
            "SELECT id,state FROM qa_jobs WHERE rid=%s AND generation=%s FOR UPDATE",
            (str(rid), generation),
        ).first()
        if not row:
            return {"id": enqueue(db, rid, active, generation, actor)}
        if row.state == "failed":
            db.exec_driver_sql(
                "UPDATE qa_jobs SET state='queued',trace=%s,owner=%s WHERE id=%s",
                (trace_id.get(), actor.username, row.id),
            )
        return {"id": row.id}


@router.post("/drafts")
def draft(body: Snapshot, actor: Identity = Depends(admin)):
    rid = str(uuid4())
    with span("qa_evaluate", release=rid) as fields, actor.directory.connect() as db:
        active, generation = head(db, body.group, True)
        report = evaluate(body, load(db, active) if active else None)
        fields.update(passed=report["passed"], total=report["total"])
        db.exec_driver_sql(
            """INSERT INTO qa_releases(id,scope,body,author,base_generation)
            VALUES(%s,%s,%s,%s,%s)""",
            (
                rid,
                body.group,
                body.model_dump_json(exclude={"cases": {"__all__": {"answer"}}}),
                actor.username,
                generation,
            ),
        )
        db.exec_driver_sql("INSERT INTO qa_checks(rid,report) VALUES(%s,%s)", (rid, json.dumps(report)))
        audit(db, actor, body, rid, "draft", generation, "离线回放")
        job = enqueue(db, rid, active, generation, actor)
    return {"id": rid, "generation": generation, "report": report, "run": job}


@router.get("/groups/{group}")
def history(group: Group, actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        active, generation = head(db, group)
        events = (
            db.exec_driver_sql(
                """SELECT rid,action,actor,generation,reason,trace,created
            FROM qa_events WHERE scope=%s ORDER BY seq DESC LIMIT 100""",
                (group,),
            )
            .mappings()
            .all()
        )
        return dict(active=active, generation=generation, events=[dict(e) for e in events])


@router.get("/versions/{rid}")
def inspect_version(rid: UUID, actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        snapshot = load(db, rid)
        active, generation = head(db, snapshot.group)
        author, base = db.exec_driver_sql(
            "SELECT author,base_generation FROM qa_releases WHERE id=%s", (str(rid),)
        ).one()
        stored = db.exec_driver_sql("SELECT report FROM qa_checks WHERE rid=%s", (str(rid),)).scalar()
        return dict(
            original_report=json.loads(stored) if stored else None,
            author=author,
            base_generation=base,
            snapshot=snapshot,
            edges=list(PolicyGraph(snapshot).edges()),
            active=active,
            generation=generation,
            report=evaluate(snapshot, load(db, active) if active else None),
            metadata=[dict(omnidesk_id=c.id, omnidesk_sha256=fingerprint(c)) for c in snapshot.chunks],
        )


def switch(rid, body, actor, rollback):
    if PII.search(body.reason):
        raise HTTPException(422, "请勿在复核原因中填写个人信息")
    rid = str(rid)
    with span("qa_switch", release=rid, rollback=rollback) as fields, actor.directory.connect() as db:
        item = load(db, rid)
        active, generation = head(db, item.group, True)
        author, base = db.exec_driver_sql(
            "SELECT author,base_generation FROM qa_releases WHERE id=%s", (rid,)
        ).one()
        if body.generation != generation or rid == active:
            raise HTTPException(409, "版本已变化或已启用，请刷新")
        if rollback:
            if not db.exec_driver_sql(
                "SELECT 1 FROM qa_events WHERE rid=%s AND action='publish'", (rid,)
            ).first():
                raise HTTPException(409, "只能回滚到已发布版本")
        else:
            if author == actor.username:
                raise HTTPException(403, "请由另一位管理员复核")
            if (
                base != generation
                or not evaluate(item, load(db, active) if active else None)["publishable"]
            ):
                raise HTTPException(409, "基线变化或评测未通过，请重新创建候选")
            if (
                not active
                and not db.exec_driver_sql(
                    "SELECT 1 FROM qa_jobs WHERE rid=%s AND generation=%s AND baseline IS NULL AND state='done'",
                    (rid, generation),
                ).first()
            ):
                raise HTTPException(409, "请等待首次评测完成")
            if active:
                run = db.exec_driver_sql(
                    """SELECT id,report FROM qa_jobs WHERE rid=%s AND generation=%s
                    AND baseline=%s AND state='done'""",
                    (rid, generation, active),
                ).first()
                if not run:
                    raise HTTPException(409, "请等待同题对照评测完成")
                report = json.loads(run.report)
                if report["regressions"] or report["label_changes"]:
                    if str(body.reviewed_run) != run.id:
                        raise HTTPException(409, "请复核基线退化和标注差异，提交本次对照编号")
                    fields.update(reviewed_run=run.id)
        if actor.directory._resolve(db, actor.session) != actor:
            raise HTTPException(403, "权限已变化")
        db.exec_driver_sql(
            "UPDATE qa_heads SET active_id=%s,generation=generation+1 WHERE scope=%s", (rid, item.group)
        )
        audit(db, actor, item, rid, "rollback" if rollback else "publish", generation + 1, body.reason)
        fields.update(generation=generation + 1)
    return {"active": rid, "generation": generation + 1}


@router.post("/versions/{rid}/publish")
def publish(rid: UUID, body: Revision, actor: Identity = Depends(admin)):
    return switch(rid, body, actor, False)


@router.post("/versions/{rid}/rollback")
def rollback(rid: UUID, body: Revision, actor: Identity = Depends(admin)):
    return switch(rid, body, actor, True)


@router.post("/versions/{rid}/replay")
def replay(rid: UUID, body: Replay, actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        graph = PolicyGraph(load(db, rid))
    if PII.search(body.model_dump_json()):
        raise HTTPException(422, "请先离线脱敏")
    with span("qa_replay", release=str(rid), total=len(body.cases)) as fields:
        results = [graph.audit(c) for c in body.cases]
        fields["passed"] = sum(r["passed"] for r in results)
        return {"results": results, "passed": fields["passed"], "total": len(results)}


@router.post("/versions/{rid}/probe")
def probe(rid: UUID, body: Probe, actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        graph = PolicyGraph(load(db, rid))
    remote, status = remote_rank(graph, body.question)
    ids = graph.candidates(body.question, remote)
    rule, state = graph.resolve(body.question)
    actor.check()
    with span("qa_probe", release=str(rid), remote=status, count=len(ids), decision=state):
        return dict(ranked=ids, remote=status, decision=state, rule=rule)


@router.post("/groups/{group}/check")
def check(group: Group, body: Probe, actor: Identity = Depends(current)):
    return lookup(actor, body.question, group) or {"decision": "out_of_scope", "rule": None}
