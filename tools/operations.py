"""Strict MCP arguments. Order identity is bound to the server session."""

import asyncio
import json
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from commerce.service import ACTIONS
from mcp import types

IDENTIFIER = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"


class Arguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class QueueArgs(Arguments):
    limit: int = Field(default=5, ge=1, le=10)


class ComparisonArgs(QueueArgs):
    version_id: str = Field(pattern=f"^{IDENTIFIER}$")


def quality_summary(actor, args):
    """Keep large artifacts in MySQL. Never send questions, source text or replies to a model."""
    with actor.directory.connect() as db:
        row = (
            db.exec_driver_sql(
                """SELECT j.id,j.state,j.trace,j.report,j.generation,h.generation AS current_gen
            FROM qa_jobs j JOIN qa_releases r ON r.id=j.rid JOIN qa_heads h ON h.scope=r.scope
            WHERE j.rid=%s ORDER BY j.generation DESC LIMIT 1""",
                (args.version_id.lower(),),
            )
            .mappings()
            .first()
        )
    if not row:
        raise HTTPException(404, "未找到版本对照")
    data = dict(
        run=row["id"],
        state=row["state"],
        trace=row["trace"],
        stale=row["current_gen"] != row["generation"],
    )
    if row["report"]:
        report = json.loads(row["report"])
        risks = [r for r in report["rows"] if r["actions"]]
        risks.sort(key=lambda r: not r["regression"])
        data.update(
            before=report["before"],
            after=report["after"],
            regressions=len(report["regressions"]),
            changes=len(report["label_changes"]),
            total_flags=len(risks),
            samples=[dict(case=r["id"], actions=r["actions"]) for r in risks[: args.limit]],
        )
    return data


class Product(Arguments):
    model: str = Field(pattern=r"^[A-Z]\d{3,5}$")


class Compare(Arguments):
    models: list[Annotated[str, Field(pattern=r"^[A-Z]\d{3,5}$")]] = Field(min_length=2, max_length=5)


class Search(Arguments):
    query: str = Field(min_length=1, max_length=100)


class Order(Arguments):
    order_id: str = Field(pattern=r"^ORD\d{5,16}$")


class Eligibility(Order):
    quantity: int = Field(default=0, ge=0, le=9999)
    sku: str = Field(default="", max_length=24)


class Case(Arguments):
    case_id: str = Field(max_length=40)


class Photo(Arguments):
    image_id: str = Field(pattern=f"^{IDENTIFIER}$")


class Confirm(Arguments):
    token: str = Field(pattern=f"^{IDENTIFIER}$")


OPERATIONS = {
    "quality_summary": (ComparisonArgs, "已审核规则的评测摘要，仅管理员"),
    "list_my_orders": (Arguments, "列出本人订单"),
    "get_order_detail": (Order, "本人订单及明细"),
    "order_cases": (Order, "按本人订单筛选售后记录"),
    "get_logistics": (Order, "本人订单物流轨迹"),
    "check_return_eligibility": (Eligibility, "按购买时的条款核验退换资格"),
    "get_aftersales_status": (Case, "售后记录及处理进度"),
    "search_products": (Search, "按名称、品类或型号查商品"),
    "get_product_detail": (Product, "规格、兼容关系与颜色"),
    "compare_products": (Compare, "对比多个型号"),
    "check_inventory": (Product, "库存查询"),
    "search_by_image": (Photo, "对比本人上传图片与商品目录"),
    **{op: (Confirm, "仅凭用户确认凭证执行" + kind) for kind, op in ACTIONS.items()},
}
DEFINITIONS = {
    n: types.Tool(
        name=n,
        description=desc,
        inputSchema=model.model_json_schema(),
        annotations=types.ToolAnnotations(readOnlyHint=n not in ACTIONS.values(), openWorldHint=False),
    )
    for n, (model, desc) in OPERATIONS.items()
}


def visible(name, actor):
    if name == "quality_summary":
        return getattr(actor, "role", None) == "admin"
    if name in ACTIONS.values() or name in {
        "order_cases",
        "list_my_orders",
        "get_order_detail",
        "get_logistics",
        "check_return_eligibility",
        "search_by_image",
    }:
        return getattr(actor, "role", None) == "buyer"
    return name in DEFINITIONS or name == "knowledge_search"


def execute(name, arguments, actor):
    actor.check()
    if name != "quality_summary" or not visible(name, actor):
        raise PermissionError
    result = quality_summary(actor, ComparisonArgs.model_validate(arguments))
    actor.check()
    return result


async def invoke(name, arguments, actor):
    if not visible(name, actor):
        raise PermissionError
    if name == "quality_summary":
        return await asyncio.to_thread(execute, name, arguments, actor)
    args = OPERATIONS[name][0].model_validate(arguments).model_dump()
    if name == "search_by_image":
        return await asyncio.to_thread(actor.directory.media.match, actor, args["image_id"])
    return await actor.directory.gateway.call(actor, name, **args)
