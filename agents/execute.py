"""Bind a typed goal to a finite set of shop capabilities. Keep writes outside planning."""

import re
from functools import partial

from fastapi import HTTPException

STATES = {
    "delivered": "已签收",
    "shipped": "运输中",
    "unpaid": "待付款",
    "reviewing": "处理中",
    "pending": "待接单",
    "completed": "已完成",
    "closed": "已关闭",
    "received": "已收货",
    "needs_info": "待补充",
    "cancelled": "已撤销",
    "rejected": "已拒绝",
    "awaiting_return": "等待寄回",
}


async def execute(c, r, q, photo, info, previous):
    c.loop.objectives = r["intents"]
    intents = set(r["intents"])
    intent = r["intent"]
    oid, models, sku = r["order_id"], r["models"], r["sku"]
    parts = {}
    done = set()
    pending = ""
    evidence_query = q
    if r["multiple"]:
        return "请一次选择一笔订单和一个 SKU。", "", True
    if intent == "greet":
        return "你好，我可以帮你选购数码产品、查物流或办理售后。", "", False
    if intent == "ack":
        return "收到，谢谢反馈。本轮没有提交新的申请。", "", False
    if intent in ("OTHER", "clarify"):
        return "请补充具体的商品型号、订单号或需要办理的业务。我能协助选购、排障、查物流和售后。", "", True
    if intent == "ticket":
        return "", "", True
    if intent == "policy":
        return await c.knowledge("aftersales", q), "", False
    if intent == "progress":
        if oid:
            data = await c.tool("aftersales", "order_cases", order_id=oid)
        else:
            c.agents.append("aftersales")
            data = await c.actor.directory.gateway.call(c.actor, "cases")
        c.cards.update(data)
        c.loop.rounds = 1
        rows = data["cases"]
        if not rows:
            return (oid or "当前账号") + " 暂无售后记录。", "", False
        return (
            "；".join(
                (x["order_id"] or "人工工单") + " · " + STATES.get(x["state"], x["state"]) for x in rows[:5]
            )
            + "。请在我的售后查看详情或发起撤销。",
            "",
            False,
        )
    if photo and not models and intent == "product":
        c.cards.update(await c.tool("product", "search_by_image", image_id=photo))
        c.loop.rounds = 1
        if not c.cards.get("candidates"):
            return "没有可靠的商品匹配，请重拍清晰的商品正面或输入型号。", "", True
        return (
            "请核对候选型号，图片仅供参考。"
            + ("\n图片初步观察：" + info["observation"] if info.get("observation") else ""),
            "",
            False,
        )
    trade = intent in ("return", "exchange")
    order_needed = trade or bool(intents & {"order", "logistics"})
    if order_needed and not oid:
        c.cards.update(await c.tool("order", "list_my_orders"))
        c.loop.rounds = 1
        return "请选择要查询的本人订单。", intent, True
    if trade and r["quantity"] < 0:
        return "请指定该商品要办理的件数。", "", True
    if "technical" in intents:
        codes = re.findall(r"\b(?:E|ERR)[0-9]{2,5}\b", info.get("ocr", "").upper())
        evidence_query = " ".join([q, *codes[:3]])

    def goal():
        actions = {}
        if order_needed and "order" not in done:
            actions["order"] = partial(c.tool, "order", "get_order_detail", order_id=oid)
        if "logistics" in intents and "logistics" not in done:
            actions["logistics"] = partial(c.tool, "order", "get_logistics", order_id=oid)
        if trade and "order" in c.cards and not c.clarification and "eligibility" not in done:
            actions["eligibility"] = partial(
                c.tool,
                "aftersales",
                "check_return_eligibility",
                order_id=oid,
                sku=r["sku"],
                quantity=r["quantity"],
            )
        if "compare" in intents and "compare" not in done:
            if len(models) >= 2:
                actions["compare"] = partial(c.product, q, models, "compare")
            else:
                parts["compare"] = "请指定要比较的两款商品。"
                c.clarification = True
        if intents & {"product", "inventory"} and "product" not in done:
            actions["product"] = partial(
                c.product, q, models, "inventory" if "inventory" in intents else "product"
            )
        if (
            c.loop.recovery
            and "inventory" in intents
            and "product" in c.loop.errors
            and models
            and "inventory_backup" not in done
        ):
            actions["inventory_backup"] = partial(c.tool, "product", "get_product_detail", model=models[0])
        if intents & {"technical", "manual"} and not c.clarification:
            if models:
                if "manual" not in done:
                    actions["manual"] = partial(
                        c.knowledge, "technical" if "technical" in intents else "product", evidence_query
                    )
                elif (
                    c.loop.recovery
                    and c.missing
                    and "manual_retry" not in done
                    and "manual" not in c.loop.errors
                ):
                    actions["manual_retry"] = partial(
                        c.knowledge, "technical", models[0] + " 使用手册 常见故障 排查"
                    )
            elif not order_needed or "order" in done:
                parts["manual"] = "请补充设备型号，以便检索对应说明书。"
                c.clarification = True
        return {k: v for k, v in actions.items() if k not in c.loop.errors}

    def observe(key, value):
        nonlocal pending, evidence_query
        done.add(key)
        if key == "order":
            c.cards["order"] = value
            items = value["items"]
            parts[key] = (
                oid
                + " · "
                + STATES.get(value["status"], value["status"])
                + " · "
                + "、".join(x["title"] + " " + x["sku"] for x in items)
            )
            if trade:
                options = [
                    x
                    for x in items
                    if (not sku or x["sku"] == sku) and (not models or x["model"] in models)
                ]
                if not options or len(models) > 1:
                    c.clarification = True
                    parts[key] = "商品型号与订单不符，请核对后重试。"
                    return "mismatch"
                if len(options) > 1:
                    c.clarification = True
                    parts[key] += "。请指定申请的商品 SKU。"
                    pending = intent
                    return "need_sku"
                r["sku"] = options[0]["sku"]
                if not models:
                    models.append(options[0]["model"])
                    evidence_query = models[0] + " " + evidence_query
        elif key == "inventory_backup":
            c.loop.errors.pop("product", None)
            done.add("product")
            c.loop.recovered.add("product")
            c.cards["products"] = [value]
            parts["product"] = " / ".join(f"{x['color']}色剩余 {x['stock']} 件" for x in value["variants"])
            return "recovered"
        elif key == "logistics":
            c.cards.update(value)
            parts[key] = " → ".join(x["detail"] for x in value["tracking"]) or "暂无物流轨迹"
        elif key == "eligibility":
            c.cards[key] = value
            c.sources.append(
                dict(
                    title="下单时退换约定",
                    version=value["policy"],
                    content=f"签收后 {value['days']} 天内可申请",
                )
            )
            if not value["eligible"]:
                parts[key] = value["reason"] + "。有争议可申请人工复核。"
                return "ineligible"
            parts[key] = (
                f"已签收 {value['elapsed']} 天，退换期限 {value['days']} 天。本次 {value['quantity']} 件，按优惠分摊后金额 ¥{value['amount_cents'] / 100:.2f}。"
            )
        elif key.startswith("manual"):
            parts["manual"] = value
            if c.missing:
                return "empty"
            if key == "manual_retry":
                c.loop.recovered.add("manual")
        else:
            parts[key] = value
            if value.startswith(("请提供", "请指定", "请补充")):
                c.clarification = True
        return "ok"

    await c.loop.run(goal, observe)
    if c.loop.errors:
        if not parts:
            raise HTTPException(503, "暂时无法核实")
        parts["failure"] = "部分查询暂不可用，未创建申请，请稍后核对。"
    elif trade and c.cards.get("eligibility", {}).get("eligible") and not c.clarification:
        item = c.cards["eligibility"]
        if r["action"] == "apply":
            draft = await c.actor.directory.gateway.call(
                c.actor,
                "prepare",
                kind=intent,
                reason=q[:1000],
                image_id=photo,
                order_id=oid,
                sku=item["sku"],
                quantity=item["quantity"],
            )
            if "token" in draft:
                c.cards["confirmation"] = draft
                parts["eligibility"] += "请核对后确认提交，后续由客服审核。"
            else:
                parts["eligibility"] = draft.get("reason", "订单已变化，请重新查询。")
                c.clarification = True
        else:
            parts["eligibility"] += "符合申请条件。如需办理，请明确提出申请。"
    return (
        "\n".join(
            parts[k]
            for k in ["order", "logistics", "compare", "product", "manual", "eligibility", "failure"]
            if parts.get(k)
        ),
        pending,
        c.clarification,
    )
