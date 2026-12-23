import asyncio
import base64
import json
import logging
import os
import pathlib
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Response, UploadFile
from fastapi import Request as HTTPRequest
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from agents.agent_orchestrator import Conversation
from api.quality import router as quality_router
from api.regressions import router as regression_router
from commerce.main import Gateway
from commerce.seed import BASE, picture, seed
from commerce.service import ACTIONS
from core.access import Directory, Identity, NewUser, admin, current, router
from core.database import initialize, mysql_engine
from core.runtime import persist_trace, span, trace_id, trace_owner
from core.skill_loader import SkillManager
from evaluation.quality_runs import worker
from memory.conversation_memory import History
from monitor import telemetry
from multimodal.media import Media, png
from rag import ingest
from rag.knowledge_base import KnowledgeBase
from rag.policies import PII
from security.guards import can_read, inspect_text
from security.handoffs import worker as handoff_worker
from tools.tool_manager import MCPToolManager

_ROOT = str(pathlib.Path(__file__).parent.parent.resolve())
logger = logging.getLogger("omnidesk")
_tool_manager = _skill_manager = None


async def process(engine):
    while True:
        try:
            if await asyncio.to_thread(ingest.work, engine):
                continue
        except Exception:
            logger.exception("资料处理失败")
        await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app):
    global _tool_manager, _skill_manager
    engine = mysql_engine()
    initialize(engine)
    d = app.state.directory = Directory(engine)
    if os.getenv("SHOP_URL"):
        d.gateway = Gateway()
    else:
        seed(engine, os.getenv("SHOP_SCALE") == "large")
        d.gateway = Gateway(engine)
    if os.getenv("SHOP_DEMO_PASSWORD"):
        with engine.begin() as db:
            for name, role in [
                ("buyer", "buyer"),
                ("other", "buyer"),
                ("support", "support"),
                ("review", "admin"),
            ]:
                if not db.exec_driver_sql("SELECT 1 FROM users WHERE username=%s", (name,)).first():
                    d.insert(
                        db,
                        NewUser(
                            username=name,
                            role=role,
                            groups=["demo_shop"],
                            password=os.getenv(f"SHOP_{name.upper()}_PASSWORD")
                            or os.environ["SHOP_DEMO_PASSWORD"],
                        ),
                    )
    d.media = Media(engine)
    kb = app.state.kb = KnowledgeBase(engine)
    await asyncio.to_thread(kb.refresh)
    await asyncio.to_thread(kb.sync_dense)
    _skill_manager = SkillManager(str(pathlib.Path(_ROOT) / "skills"), audit_db=engine)
    _skill_manager.load()
    _tool_manager = MCPToolManager(
        os.getenv("ANTHROPIC_API_KEY") or "offline",
        os.getenv("ANTHROPIC_BASE_URL") or None,
        os.getenv("ANTHROPIC_MODEL") or "offline",
    )
    _tool_manager.configure(kb)
    await _tool_manager.discover()
    app.state.memory = History()
    tasks = [
        asyncio.create_task(process(engine)),
        asyncio.create_task(handoff_worker(d)),
        asyncio.create_task(kb.worker()),
    ]
    if not os.getenv("SHOP_URL"):
        from commerce.settlement import worker as recover_shop

        tasks.append(asyncio.create_task(recover_shop(engine)))
    if os.getenv("OMNIDESK_QUALITY_WORKER", "embedded") == "embedded":
        tasks.append(asyncio.create_task(worker(engine)))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await app.state.memory.close()
        await _tool_manager.client.close()
        engine.dispose()


app = FastAPI(title="OmniDesk 多模态电商客服及售后协同系统", version="3.0", lifespan=lifespan)
app.include_router(router)
app.include_router(quality_router)
app.include_router(regression_router)


@app.middleware("http")
async def trace_requests(request: HTTPRequest, call_next):
    async with persist_trace(request.app.state.directory.engine):
        with span("http", method=request.method) as fields:
            response = await call_next(request)
            response.headers["X-Trace-ID"] = trace_id.get()
            fields.update(
                route=getattr(request.scope.get("route"), "path", "unknown"), code=response.status_code
            )
            return response


@app.exception_handler(RequestValidationError)
async def validation_error(request: HTTPRequest, exc: RequestValidationError):
    if request.url.path.startswith("/quality/"):
        return JSONResponse(
            status_code=422,
            content={"detail": [{"loc": e["loc"], "type": e["type"]} for e in exc.errors()[:20]]},
        )
    return JSONResponse(status_code=422, content={"detail": "请检查字段格式及必填项"})


@app.exception_handler(SQLAlchemyError)
async def database_error(request: HTTPRequest, exc: SQLAlchemyError):
    logger.error("MySQL error %s trace_id=%s", type(exc).__name__, trace_id.get())
    return JSONResponse(status_code=503, content={"detail": "业务数据库暂不可用"})


@app.get("/skills", dependencies=[Depends(admin)], tags=["Skills"])
async def skills_summary():
    """查看当前已加载的 Skills，便于确认热加载结果和排查解析错误。"""
    if _skill_manager is None:
        raise HTTPException(503, "Skills 未初始化")
    return _skill_manager.summary()


@app.get("/skills/history", dependencies=[Depends(admin)], tags=["Skills"])
def skills_history(limit: int = 100):
    if not 1 <= limit <= 500:
        raise HTTPException(422, "limit 范围为 1-500")
    with app.state.directory.connect() as db:
        rows = (
            db.exec_driver_sql(
                "SELECT name,version,content_hash,owner,effective_from,effective_until,path,loaded_at FROM skill_versions ORDER BY loaded_at DESC LIMIT %s",
                (limit,),
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


@app.post("/skills/reload", dependencies=[Depends(admin)], tags=["Skills"])
async def reload_skills():
    """运行时重新扫描 Skill 目录，不需要重启服务。"""
    if _skill_manager is None:
        raise HTTPException(503, "Skills 未初始化")
    await asyncio.to_thread(_skill_manager.reload)

    return _skill_manager.summary()


@app.get("/traces/{request_id}")
def get_trace(request_id: str, actor: Identity = Depends(current)):
    actor.check()
    with actor.directory.connect() as db:
        if actor.role == "admin":
            rows = (
                db.exec_driver_sql(
                    "SELECT payload FROM trace_events WHERE trace_id=%s ORDER BY ts,seq", (request_id,)
                )
                .mappings()
                .all()
            )
        else:
            rows = (
                db.exec_driver_sql(
                    "SELECT payload FROM trace_events WHERE trace_id=%s AND owner=%s ORDER BY ts,seq",
                    (request_id, actor.username),
                )
                .mappings()
                .all()
            )
    if not rows:
        raise HTTPException(404, "未找到该请求的追踪记录")
    return {"request_id": request_id, "events": [json.loads(row["payload"]) for row in rows]}


@app.get("/metrics")
async def prometheus_metrics():
    """Prometheus 指标入口。"""
    await asyncio.to_thread(telemetry.rollup, app.state.directory.engine)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


class MCPResponse(Response):
    """Let the SDK handle HTTP status, headers and the JSON-RPC body."""

    def __init__(self, endpoint):
        super().__init__()
        self.endpoint = endpoint

    async def __call__(self, scope, receive, send):
        await self.endpoint(scope, receive, send)


@app.post("/mcp", include_in_schema=False)
async def knowledge_mcp(request: HTTPRequest, actor: Identity = Depends(current)):
    # This endpoint accepts non-browser clients only.
    if "origin" in request.headers:
        raise HTTPException(403, "不允许浏览器跨域访问工具")
    trace_owner.set(actor.username)
    return MCPResponse(_tool_manager.knowledge.endpoint(actor))


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=4000)
    top_k: int = Field(default=5, ge=1, le=10)


@app.post("/search")
async def search(body: SearchInput, actor: Identity = Depends(current)):
    inspect_text(body.query)
    owner_handle = trace_owner.set(actor.username)
    reply = await _tool_manager.dispatch(
        {
            "jsonrpc": "2.0",
            "id": trace_id.get(),
            "method": "tools/call",
            "params": {"name": "knowledge_search", "arguments": body.model_dump()},
        },
        "product",
        {"actor": actor, "allowed_tools": {"knowledge_search"}},
    )
    await asyncio.to_thread(actor.check)
    if "error" in reply:
        raise HTTPException(422, "检索参数无效")
    result = reply["result"]
    if result["isError"]:
        raise HTTPException(503, "检索服务暂不可用")
    trace_owner.reset(owner_handle)
    return {
        "query": body.query,
        "results": json.loads(result["content"][0]["text"]),
        "reranked": result["_meta"]["reranked"],
    }


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Chat(Strict):
    message: str = Field(min_length=1, max_length=3000)
    conv_id: str | None = Field(default=None, pattern=r"^[\w-]{1,64}$")
    image_id: str = Field(default="", max_length=36)


class Confirmation(Strict):
    kind: Literal["return", "exchange", "ticket", "cancel"]
    token: str = Field(min_length=36, max_length=36)


class Action(Strict):
    action: Literal[
        "claim",
        "approve",
        "reject",
        "request_info",
        "supply",
        "receive",
        "complete",
        "reply",
        "close",
        "reconcile",
    ]
    note: str = Field(default="", max_length=1000)


@app.get("/health")
def health():
    with app.state.directory.connect() as db:
        db.exec_driver_sql("SELECT 1")
    return dict(status="ok", mode="shop")


class Rating(Strict):
    helpful: bool


@app.post("/feedback/{request_id}")
async def rate(request_id: uuid.UUID, body: Rating, actor: Identity = Depends(current)):
    from security import handoffs

    def save():
        with actor.directory.connect() as db:
            row = db.exec_driver_sql(
                "SELECT issue,intent,outcome FROM service_turns WHERE owner=%s AND request_id=%s",
                (actor.username, str(request_id)),
            ).first()
            if not row:
                raise HTTPException(404)
            db.exec_driver_sql(
                "INSERT INTO feedback VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE helpful=%s",
                (str(request_id), body.helpful, row.intent, time.time(), body.helpful),
            )
        return row

    row = await asyncio.to_thread(save)
    if (
        not body.helpful
        and row.outcome != "escalated"
        and await asyncio.to_thread(handoffs.feedback, actor, row.issue) == [0, 0]
    ):
        answer, card = await handoffs.transfer(actor, row.issue, "feedback", "问题类型 " + row.intent, {})
        return dict(saved=True, handoff=card, response=answer)
    return {"saved": True}


@app.get("/feedback")
def feedback(actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        return [
            dict(r)
            for r in db.exec_driver_sql(
                "SELECT topic,COUNT(*) total,SUM(1-helpful) unsolved FROM feedback GROUP BY topic ORDER BY unsolved DESC"
            ).mappings()
        ]


@app.get("/eval/results", dependencies=[Depends(admin)])
def reports():
    folder = pathlib.Path(_ROOT) / "wiki/results"
    return {path.stem: json.loads(path.read_text(encoding="utf8")) for path in folder.glob("*.json")}


@app.get("/monitor/issues")
def issue_summary(actor: Identity = Depends(admin)):
    return telemetry.rollup(actor.directory.engine)


@app.get("/monitor", dependencies=[Depends(admin)])
def monitor():
    return _tool_manager.get_stats()


@app.post("/chat")
async def chat(req: Chat, actor: Identity = Depends(current)):
    trace_owner.set(actor.username)
    if actor.role != "buyer":
        raise HTTPException(403, "请使用顾客账号")
    from core.runtime import request_budget

    with (
        span("conversation") as fields,
        telemetry.task(fields),
        request_budget(int(os.getenv("OMNIDESK_TOKEN_BUDGET_REQUEST", "8192"))) as usage,
    ):
        try:
            async with asyncio.timeout(45):
                result = await Conversation(_tool_manager, _skill_manager, actor).run(req, app.state.memory)
        except TimeoutError:
            raise HTTPException(504, "请稍后再试")
        result["llm_calls"] = usage["calls"]
        fields.update(
            agents=result["agent_types"],
            intent=result["intent"],
            outcome=result["outcome"],
            mode=result["mode"],
            rounds=result["rounds"],
            llm_calls=usage["calls"],
            route=result["intent_source"],
        )
        return result


@app.post("/chat/stream")
async def stream(req: Chat, actor: Identity = Depends(current)):
    if actor.role != "buyer":
        raise HTTPException(403)

    async def events():
        yield 'event: status\ndata: "正在核对商品和订单"\n\n'
        try:
            result = await chat(req, actor)
            for s in result["response"].splitlines():
                yield "event: line\ndata: " + json.dumps(s) + "\n\n"
            yield "event: result\ndata: " + json.dumps(result, ensure_ascii=False) + "\n\n"
        except SQLAlchemyError:
            yield 'event: error\ndata: "业务数据暂不可用，请稍后查询"\n\n'
        except HTTPException as e:
            yield "event: error\ndata: " + json.dumps(e.detail) + "\n\n"

    return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


@app.get("/history/{conv}")
async def history(conv: str, actor: Identity = Depends(current)):
    return await app.state.memory.load(actor, conv)


@app.delete("/history/{conv}")
async def clear(conv: str, actor: Identity = Depends(current)):
    await app.state.memory.save(actor, conv, [])
    return {"cleared": True}


@app.post("/confirm")
async def confirm(body: Confirmation, actor: Identity = Depends(current)):
    if actor.role != "buyer":
        raise HTTPException(403)
    trace_owner.set(actor.username)
    op = ACTIONS[body.kind]
    result = await _tool_manager.dispatch(
        dict(id=trace_id.get(), method="tools/call", params=dict(name=op, arguments={"token": body.token})),
        "confirm",
        dict(actor=actor, allowed_tools={op}),
    )
    if "error" in result or result["result"]["isError"]:
        if not result.get("result", {}).get("_meta", {}).get("rejected"):
            raise HTTPException(503, "确认结果暂不明确，请先查售后记录，重试请使用同一确认。")
        raise HTTPException(409, "确认已失效或订单状态改变，请核对最新售后进度")
    return json.loads(result["result"]["content"][0]["text"])[0]


@app.get("/ops/queues")
async def queues(actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        rows = [
            dict(r)
            for r in db.exec_driver_sql(
                "SELECT id,reason,state,attempts FROM handoffs WHERE state IN ('failed','blocked','queued') ORDER BY next_try LIMIT 100"
            ).mappings()
        ]
    try:
        shop = await actor.directory.gateway.call(actor, "workload")
    except HTTPException:
        shop = {"offline": True}
    return dict(transfers=rows, **shop)


@app.post("/ops/handoffs/{key}/retry")
async def retry_handoff(key: uuid.UUID, actor: Identity = Depends(admin)):
    from security.handoffs import deliver

    with actor.directory.connect() as db:
        if not db.exec_driver_sql(
            "UPDATE handoffs SET attempts=0,state='queued',next_try=%s WHERE id=%s AND state='failed'",
            (time.time() + 20, str(key)),
        ).rowcount:
            raise HTTPException(409, "只能重放投递失败的工单")
        db.exec_driver_sql(
            "INSERT INTO audit(ts,actor,subject,changes) VALUES(%s,%s,%s,%s)",
            (time.time(), actor.username, str(key), '{"action":"replay"}'),
        )
    return await deliver(actor.directory, str(key)) or {"state": "queued"}


@app.post("/cases/{key}/assign")
async def assign(key: str, actor: Identity = Depends(admin)):
    info = await actor.directory.gateway.call(actor, "workload")
    load = {r["handler"]: r["tasks"] for r in info["load"]}
    with actor.directory.connect() as db:
        names = (
            db.exec_driver_sql("SELECT username FROM users WHERE active=1 AND role='support'")
            .scalars()
            .all()
        )
    if not names:
        raise HTTPException(409, "暂无可用客服账号")
    name = min(names, key=lambda n: (load.get(n, 0), n))
    return await actor.directory.gateway.call(actor, "assign", case_id=key, handler=name)


@app.get("/cases")
async def cases(actor: Identity = Depends(current)):
    return await actor.directory.gateway.call(actor, "cases")


@app.get("/cases/{key}")
async def detail(key: str, actor: Identity = Depends(current)):
    return await actor.directory.gateway.call(actor, "get_aftersales_status", case_id=key)


@app.post("/cases/{key}/action")
async def transition(key: str, body: Action, actor: Identity = Depends(current)):
    trace_owner.set(actor.username)
    return await actor.directory.gateway.call(actor, "transition", case_id=key, **body.model_dump())


@app.post("/cases/{key}/cancel")
async def cancel(key: str, actor: Identity = Depends(current)):
    if actor.role != "buyer":
        raise HTTPException(403)
    return await actor.directory.gateway.call(actor, "prepare", kind="cancel", case_id=key)


class FAQ(Strict):
    question: str = Field(min_length=4, max_length=250)
    answer: str = Field(min_length=4, max_length=1200)
    model: str = Field(default="", pattern=r"^(?:[A-Z]\d{3,5})?$")


@app.post("/cases/{key}/faq")
async def candidate(key: str, body: FAQ, actor: Identity = Depends(admin)):
    item = await detail(key, actor)
    if item["state"] not in ("closed", "completed"):
        raise HTTPException(409, "请先结单")
    text = body.question + "\n" + body.answer
    if PII.search(text) or re.search(r"(?i)ord\d+|[a-z0-9-]{30,}", text):
        raise HTTPException(422, "请移除个人信息和业务编号")
    # Do not copy the ticket, buyer identity, staff conversation or photos into a knowledge source.
    key = await asyncio.to_thread(
        ingest.enqueue,
        actor.directory.engine,
        "FAQ-" + body.question[:60] + ".md",
        text.encode(),
        body.model,
        "public",
        "1",
        0,
    )
    return dict(id=key)


@app.get("/catalog/{model}.png")
def catalog(model: str):
    if model not in [m for m, *_ in BASE]:
        raise HTTPException(404)
    return Response(png(picture(model)), media_type="image/png")


async def read_upload(file):
    raw = await file.read(8 * 1024 * 1024 + 1)
    if not raw or len(raw) > 8 * 1024 * 1024:
        raise HTTPException(413, "文件需在 8 MB 以内")
    return raw


@app.post("/images")
async def upload(file: UploadFile, consent: bool = False, actor: Identity = Depends(current)):
    if actor.role != "buyer":
        raise HTTPException(403)
    return await asyncio.to_thread(actor.directory.media.save, actor, await read_upload(file), consent)


@app.get("/images/{key}")
async def image(key: str, case_id: str = "", actor: Identity = Depends(current)):
    owner = actor.username
    if case_id:
        row = await detail(case_id, actor)
        if row["evidence"] != key:
            raise HTTPException(403)
        owner = row["buyer"]
    raw, _ = await asyncio.to_thread(actor.directory.media.get, actor, key, owner)
    return Response(raw, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/knowledge/upload")
async def upload_doc(
    file: UploadFile,
    model: str = "",
    visibility: Literal["public", "internal"] = "internal",
    version: str = "1",
    expires: int = 0,
    answer_mode: Literal["generative", "extractive"] = "generative",
    access_group: str = "",
    topic: Literal["", "refund", "privacy", "warranty", "other"] = "",
    actor: Identity = Depends(admin),
):
    if access_group and access_group not in actor.groups:
        raise HTTPException(403, "只能上传至已获授权的内部知识组")
    if access_group and not re.fullmatch(r"[\w-]{1,48}", access_group):
        raise HTTPException(422, "权限组无效")
    if model and not re.fullmatch(r"[A-Z]\d{3,5}", model) or len(version) > 48:
        raise HTTPException(422)
    key = await asyncio.to_thread(
        ingest.enqueue,
        actor.directory.engine,
        (file.filename or "file")[-180:],
        await read_upload(file),
        model,
        visibility,
        version,
        expires,
        answer_mode,
        access_group,
        topic,
        actor.username,
    )
    return {"id": key}


@app.get("/knowledge/versions")
def versions(actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        return [
            dict(r)
            for r in db.exec_driver_sql(
                "SELECT id,title,model,visibility,stage,version,error,updated,access_group,answer_mode,topic,author FROM shop_docs ORDER BY updated DESC LIMIT 150"
            ).mappings()
            if can_read(actor, r["visibility"], r["access_group"])
        ]


@app.get("/knowledge/{key}/chunks")
def chunks(key: str, actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        row = db.exec_driver_sql(
            "SELECT chunks,visibility,access_group FROM shop_docs WHERE id=%s", (key,)
        ).first()
        if not row or not can_read(actor, row.visibility, row.access_group):
            raise HTTPException(404)
        raw = row.chunks
    return [{k: v for k, v in c.items() if k != "visual"} for c in json.loads(raw or "[]")]


@app.post("/knowledge/{key}/{action}")
def change_doc(key: str, action: str, actor: Identity = Depends(admin)):
    with actor.directory.connect() as db:
        row = db.exec_driver_sql(
            "SELECT visibility,access_group FROM shop_docs WHERE id=%s", (key,)
        ).first()
        if not row or not can_read(actor, row.visibility, row.access_group):
            raise HTTPException(404)
    result = ingest.switch(actor.directory.engine, key, action, actor)
    app.state.kb.refresh()
    return result


@app.get("/sources/{cid}")
def source(cid: str, actor: Identity = Depends(current)):
    key, _, i = cid.partition("-")
    with actor.directory.connect() as db:
        raw = db.exec_driver_sql(
            "SELECT chunks FROM shop_docs WHERE id=%s AND stage='published' AND (expires IS NULL OR expires=0 OR expires>%s) AND (visibility='public' OR %s)",
            (key, time.time(), int(actor.role in ("support", "admin"))),
        ).scalar()
    items = json.loads(raw or "[]")
    if len(i) > 5 or not i.isascii() or not i.isdigit() or int(i) >= len(items):
        raise HTTPException(404)
    item = items[int(i)]
    if not can_read(actor, item["visibility"], item.get("access_group", "")) or not item.get("image"):
        raise HTTPException(404)
    return Response(base64.b64decode(items[int(i)]["image"]), media_type="image/png")


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(pathlib.Path(_ROOT) / "web/index.html")


app.mount("/assets", StaticFiles(directory=pathlib.Path(_ROOT) / "web"), name="assets")
