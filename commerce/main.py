"""Private shop API. Only the authenticated gateway holds the service secret."""

import os
import secrets
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

from commerce.seed import seed
from commerce.service import operate
from core.database import mysql_engine


@asynccontextmanager
async def lifespan(app):
    engine = mysql_engine()
    try:
        seed(engine, os.getenv("SHOP_SCALE") == "large")
        app.state.engine = engine
        app.state.key = os.environ["SHOP_KEY"]
        if len(app.state.key) < 24:
            raise RuntimeError("SHOP_KEY 至少 24 字符")
        import asyncio

        from commerce.settlement import worker

        recovery = asyncio.create_task(worker(engine))
        try:
            yield
        finally:
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)
    finally:
        engine.dispose()


shop = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


class Call(BaseModel):
    user: str
    role: str
    args: dict


@shop.post("/internal/{op}")
def dispatch(op: str, body: Call, request: Request, authorization: str = Header()):
    if not secrets.compare_digest(authorization, "Bearer " + shop.state.key):
        raise HTTPException(403)
    from uuid import UUID, uuid4

    from opentelemetry import context
    from opentelemetry.trace.propagation.tracecontext import (
        TraceContextTextMapPropagator,
    )

    from core.runtime import span, trace_id

    try:
        rid = str(UUID(request.headers.get("x-trace-id", "")))
    except ValueError:
        rid = str(uuid4())
    handle = trace_id.set(rid)
    linked = context.attach(TraceContextTextMapPropagator().extract(request.headers))
    try:
        with span("commerce_request"), shop.state.engine.begin() as db:
            return operate(db, body.user, body.role, op, body.args)
    finally:
        context.detach(linked)
        trace_id.reset(handle)


class Gateway:
    def __init__(self, local=None):
        self.key = secrets.token_urlsafe(32) if local is not None else os.environ["SHOP_KEY"]
        self.url = os.getenv("SHOP_URL") or "http://localhost:8010"
        self.transport = None
        if local is not None:
            shop.state.key = self.key
            shop.state.engine = local
            self.transport = httpx.ASGITransport(app=shop)

    async def call(self, actor, op, **args):
        import asyncio

        await asyncio.to_thread(actor.check)
        result = await self.send(actor.username, actor.role, op, args)
        await asyncio.to_thread(actor.check)
        return result

    async def send(self, user, role, op, args):
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        from core.runtime import span, trace_id

        with span("shop", operation=op):
            headers = {"Authorization": "Bearer " + self.key, "X-Trace-ID": trace_id.get()}
            TraceContextTextMapPropagator().inject(headers)
            async with httpx.AsyncClient(
                base_url=self.url, transport=self.transport, timeout=4, trust_env=False
            ) as c:
                try:
                    r = await c.post(
                        "/internal/" + op,
                        headers=headers,
                        json=dict(user=user, role=role, args=args),
                    )
                except httpx.HTTPError:
                    raise HTTPException(503, "商城服务暂不可用，请稍后核对记录") from None
            if r.status_code >= 500:
                raise HTTPException(503, "商城处理异常，请核对进度")
            try:
                body = r.json()
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                raise HTTPException(503, "商城响应异常，请稍后核对记录") from None
            if not r.is_success:
                raise HTTPException(r.status_code, body.get("detail", "商城服务暂不可用"))
            return body


@shop.get("/health")
def health():
    with shop.state.engine.connect() as db:
        db.exec_driver_sql("SELECT 1")
    return {"status": "ok"}
