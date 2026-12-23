"""Optional read-only model planning. All identities, slots and writes stay server-side."""

import os
import re

from core.runtime import event, generate
from rag.policies import PII

TOOLS = {
    "product": {
        "get_product_detail": "product",
        "compare_products": "compare",
        "check_inventory": "inventory",
        "knowledge_search": "manual",
    },
    "order": {"get_order_detail": "order", "get_logistics": "logistics"},
    "technical": {"knowledge_search": "technical"},
    "aftersales": {
        "check_return_eligibility": "eligibility",
        "get_aftersales_status": "progress",
        "knowledge_search": "policy",
    },
}


def public_query(text):
    value = PII.sub("[已隐藏]", text)
    return re.sub(r"(?i)ORD\d+|[a-z0-9]{8}-[a-z0-9-]{27,}", "", value)[:1200]


async def plan(manager, skills, q, intent, models, oid):
    """The caller binds user-provided parameters after the model selects a capability."""
    if os.getenv("ENABLE_LLM") != "1":
        return intent
    if intent == "product" and len(models) == 1:
        agent = "product"
        options = ["get_product_detail", "check_inventory", "knowledge_search"]
    elif intent == "order" and oid:
        agent = "order"
        options = ["get_order_detail", "get_logistics"]
    else:
        return intent
    tools = [
        dict(
            name=n,
            description=manager._tools[n].description,
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )
        for n in options
    ]
    try:
        result = await generate(
            manager.client,
            "specialist_plan",
            model=manager.model,
            max_tokens=160,
            temperature=0,
            tools=tools,
            tool_choice={"type": "any"},
            system="选择一个只读工具。型号、订单号由服务端核验并填写。" + skills.prompt_for(q, agent),
            messages=[dict(role="user", content=public_query(q) or "查询订单")],
        )
        calls = [x for x in result.content if getattr(x, "type", "") == "tool_use"]
        if len(calls) == 1 and calls[0].name in options and not calls[0].input:
            event("planned", agent=agent, tool=calls[0].name)
            return TOOLS[agent][calls[0].name]
    except Exception as exc:
        event("planning_fallback", error=type(exc).__name__)
    return intent
