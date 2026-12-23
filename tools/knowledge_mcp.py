"""Stateless Streamable HTTP transport shared by internal and authenticated HTTP clients."""

import asyncio
from contextlib import asynccontextmanager

import httpx
from fastapi import HTTPException
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import BaseModel, ConfigDict, Field

from commerce.service import ACTIONS
from core.runtime import event
from mcp import ClientSession, types
from security.guards import public_only
from tools.operations import DEFINITIONS, invoke, visible


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    top_k: int = Field(default=3, ge=1, le=10)


SEARCH = types.Tool(
    name="knowledge_search",
    description="检索授权的商品手册和政策，查询时保留关键实体和原问题",
    inputSchema=SearchArgs.model_json_schema(),
)


class KnowledgeMCP:
    def __init__(self, rag):
        self.rag = rag
        self.capacity = asyncio.Semaphore(16)

    def endpoint(self, actor, internal=False):
        # Bind identity outside JSON-RPC. Neither arguments nor _meta can override it.
        server = Server("omnidesk-shop")

        @server.list_tools()
        async def tools():
            return [
                SEARCH,
                *(
                    t
                    for name, t in DEFINITIONS.items()
                    if actor is None
                    or (visible(name, actor) and (internal or name not in ACTIONS.values()))
                ),
            ]

        @server.call_tool()
        async def call(name, arguments):
            if (
                actor is None
                or (not internal and name in ACTIONS.values())
                or not visible(name, actor)
                or (name != SEARCH.name and name not in DEFINITIONS)
            ):
                raise ValueError("未授权的工具调用")
            try:
                async with asyncio.timeout(16), self.capacity:
                    if name in DEFINITIONS:
                        return await invoke(name, arguments, actor)
                    args = SearchArgs.model_validate(arguments)
                    guard = public_only.set(not internal or public_only.get())
                    try:
                        return await self.rag.search(args.query, args.top_k, actor)
                    finally:
                        public_only.reset(guard)
            except HTTPException as exc:
                if exc.status_code in (403, 404, 409, 422):
                    return {"rejected": True, "status": exc.status_code}
                return {"temporarily_unavailable": True}
            except Exception as exc:
                event("mcp_failure", tool=name, error=type(exc).__name__)
                raise ValueError("工具调用失败") from None

        async def handle(scope, receive, send):
            # Keep the SDK task group in the request scope for trace and user isolation.
            manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)
            async with manager.run():
                await manager.handle_request(scope, receive, send)

        return handle

    @asynccontextmanager
    async def session(self, actor):
        transport = httpx.ASGITransport(app=self.endpoint(actor, internal=True))
        async with (
            httpx.AsyncClient(transport=transport) as http,
            streamable_http_client("http://localhost/mcp", http_client=http) as (rx, tx, _),
            ClientSession(rx, tx) as session,
        ):
            await session.initialize()
            yield session

    async def discover(self):
        async with asyncio.timeout(5), self.session(None) as session:
            listing = await session.list_tools()
            return listing.tools

    async def invoke(self, name, args, context):
        async with self.session(context["actor"]) as session:
            result = await session.call_tool(name, arguments=args)
        if result.isError or result.structuredContent is None:
            raise RuntimeError("MCP 工具调用失败")
        return result.structuredContent if name == SEARCH.name else [result.structuredContent]
