"""MCP tool registry with per-agent policy."""

import asyncio
import hashlib
import json
import time
import unicodedata
from dataclasses import dataclass, field
from functools import partial
from typing import Callable

from anthropic import AsyncAnthropic
from fastapi import HTTPException

from core.runtime import Breaker, span
from rag.policies import is_deadline
from rag.service import RAGService
from security.scopes import TOOL_SCOPES
from tools.knowledge_mcp import KnowledgeMCP
from tools.operations import visible


@dataclass
class Tool:
    name: str
    description: str
    handler: Callable
    schema: dict
    agents: tuple = ("product", "order", "technical", "aftersales")
    timeout_s: float = 10
    breaker: Breaker = field(default_factory=Breaker)
    total: int = 0
    success: int = 0
    elapsed: float = 0
    cache: dict = field(default_factory=dict)
    cache_hits: int = 0
    cache_ttl: float = 0
    fallback: Callable | None = None


@dataclass
class ToolResult:
    success: bool
    data: list
    reranked: bool = False
    error: str = ""


class MCPToolManager:
    def __init__(self, api_key, base_url=None, model=None):
        self.client = AsyncAnthropic(api_key=api_key, base_url=base_url, max_retries=0)
        self.model = model
        self._tools = {}
        self.knowledge = None
        self._discovered = False

    def register(self, tool):
        self._tools[tool.name] = tool

    def configure(self, kb):
        self.rag = RAGService(kb, self.client, self.model)
        self.knowledge = KnowledgeMCP(self.rag)
        self._discovered = False

    async def discover(self):
        if self._discovered:
            return
        for definition in await self.knowledge.discover():
            search = definition.name == "knowledge_search"
            self.register(
                Tool(
                    definition.name,
                    definition.description,
                    partial(self.knowledge.invoke, definition.name),
                    definition.inputSchema,
                    timeout_s=18 if search or definition.name == "search_by_image" else 5,
                    agents=tuple(a for a, allowed in TOOL_SCOPES.items() if definition.name in allowed),
                    cache_ttl=0,
                )
            )
        self._discovered = True

    def get_stats(self):
        return {
            name: dict(
                total=t.total,
                success_rate=t.success / t.total if t.total else 1,
                avg_latency_ms=t.elapsed / max(1, t.total),
                consecutive_fails=t.breaker.failures,
                circuit_state=t.breaker.state,
                cache_hits=t.cache_hits,
            )
            for name, t in self._tools.items()
        }

    async def dispatch(self, rpc, agent, context):
        """The server supplies actor and agent outside the model arguments."""
        if self.knowledge is not None:
            await self.discover()
        reply = {"jsonrpc": "2.0", "id": rpc["id"]}
        if rpc["method"] == "tools/list":
            return {
                **reply,
                "result": {
                    "tools": [
                        dict(name=t.name, description=t.description, inputSchema=t.schema)
                        for t in self._tools.values()
                        if agent in t.agents and visible(t.name, context.get("actor"))
                    ]
                },
            }
        if rpc["method"] != "tools/call":
            return {**reply, "error": {"code": -32601, "message": "未知方法"}}
        params = rpc.get("params", {})
        name = params.get("name", "")
        args = params.get("arguments", {})
        tool = self._tools.get(name)
        if not tool or agent not in tool.agents or not isinstance(args, dict) or not context.get("actor"):
            return {**reply, "error": {"code": -32602, "message": "工具或参数无效"}}
        allowed = context.get("allowed_tools")
        if not visible(name, context["actor"]) or (allowed is not None and name not in allowed):
            return {**reply, "error": {"code": -32602, "message": "当前请求策略未授权此工具"}}
        if set(args) - set(tool.schema["properties"]):
            return {**reply, "error": {"code": -32602, "message": "不允许的参数"}}
        if any(key not in args for key in tool.schema.get("required", [])):
            return {**reply, "error": {"code": -32602, "message": "缺少必需参数"}}
        types = {
            "string": str,
            "integer": int,
            "number": (int, float),
            "array": list,
            "object": dict,
            "boolean": bool,
        }
        for key, value in args.items():
            expected = types.get(tool.schema["properties"].get(key, {}).get("type"))
            if expected and (not isinstance(value, expected) or expected is int and type(value) is not int):
                return {**reply, "error": {"code": -32602, "message": "参数类型无效"}}
        query = args.get("query", "")
        k = args.get("top_k", 3)
        if name == "knowledge_search" and not (
            isinstance(query, str) and 0 < len(query.strip()) <= 4000 and type(k) is int and 1 <= k <= 10
        ):
            return {**reply, "error": {"code": -32602, "message": "检索参数无效"}}
        await asyncio.to_thread(context["actor"].check)
        safe_args = {
            key: (
                "sha256:" + hashlib.sha256(value.encode()).hexdigest() if isinstance(value, str) else value
            )
            for key, value in args.items()
        }
        with span("tool", agent=agent, name=name, args=safe_args, round=context.get("round")) as fields:
            result, cached = await self.call(tool, args, context)
            await asyncio.to_thread(context["actor"].check)
            fields.update(
                success=result.success,
                count=len(result.data),
                reranked=result.reranked,
                cached=cached,
                hits=[r["id"] for r in result.data if "id" in r] if name == "knowledge_search" else [],
                reason=result.error,
            )
            return {
                **reply,
                "result": {
                    "isError": not result.success,
                    "_meta": {
                        "reranked": result.reranked,
                        "cached": cached,
                        "rejected": result.error == "rejected",
                        "transient": result.error
                        in {
                            "TimeoutError",
                            "ConnectTimeout",
                            "ReadTimeout",
                            "upstream_unavailable",
                            "ConnectError",
                        },
                    },
                    "content": [{"type": "text", "text": json.dumps(result.data, ensure_ascii=False)}],
                },
            }

    async def call(self, tool, args, context):
        key = hashlib.sha256(
            json.dumps([args, context["actor"].namespace], sort_keys=True, default=str).encode()
        ).hexdigest()
        managed = tool.name == "knowledge_search" and is_deadline(
            unicodedata.normalize("NFKC", args.get("query", ""))
        )
        cached = None if managed else tool.cache.get(key)
        if tool.cache_ttl and cached and cached[0] > time.monotonic():
            tool.cache_hits += 1
            return cached[1], True
        if not tool.breaker.allow():
            if tool.fallback:
                try:
                    data = await asyncio.wait_for(tool.fallback(args, context, "circuit_open"), 2)
                    return ToolResult(True, data, error="circuit_open"), False
                except Exception:
                    pass
            return ToolResult(False, [], error="circuit_open"), False
        start = time.monotonic()
        tool.total += 1
        try:
            data = await asyncio.wait_for(tool.handler(args, context), tool.timeout_s)
            if (isinstance(data, list) and data and data[0].get("temporarily_unavailable")) or (
                isinstance(data, dict) and data.get("temporarily_unavailable")
            ):
                tool.breaker.failure()
                return ToolResult(False, [], error="upstream_unavailable"), False
            if isinstance(data, list) and data and data[0].get("rejected"):
                tool.breaker.success()
                return ToolResult(False, [], error="rejected"), False
            result = (
                ToolResult(True, data["documents"], data["reranked"])
                if tool.name == "knowledge_search"
                else ToolResult(True, data)
            )
            tool.breaker.success()
            tool.success += 1
            if tool.cache_ttl and not managed:
                if len(tool.cache) >= 1024:
                    tool.cache.clear()
                tool.cache[key] = (time.monotonic() + tool.cache_ttl, result)
            return result, False
        except (HTTPException, asyncio.CancelledError):
            if tool.breaker.probing:
                tool.breaker.failure()
            raise
        except Exception as exc:
            tool.breaker.failure()
            if tool.fallback:
                try:
                    data = await asyncio.wait_for(tool.fallback(args, context, type(exc).__name__), 2)
                    return ToolResult(True, data, error=type(exc).__name__), False
                except Exception:
                    pass
            return ToolResult(False, [], error=type(exc).__name__), False
        finally:
            tool.elapsed += (time.monotonic() - start) * 1000
