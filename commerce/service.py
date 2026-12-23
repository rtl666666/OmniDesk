"""Order ownership, row locks and legal transitions live in the shop, never in prompts."""

import json
import os
import time
from datetime import date
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException

from commerce.settlement import available, settle

STEPS = {
    "pending": {"claim": "reviewing"},
    "reviewing": {
        "approve": "awaiting_return",
        "reject": "rejected",
        "request_info": "needs_info",
        "reply": "reviewing",
    },
    "awaiting_return": {"receive": "received"},
    "received": {"complete": "completed"},
}
END = {"closed", "cancelled", "completed", "rejected"}


def require(value, message="未找到记录或无访问权限", code=404):
    if not value:
        raise HTTPException(code, message)
    return value


def operate(db, user, role, op, a):
    sql = db.exec_driver_sql

    def rows(q, *args):
        return [dict(r) for r in sql(q, args).mappings()]

    def one(q, *args):
        return require(next(iter(rows(q, *args)), None))

    staff = role in ("support", "admin")
    oid = a.get("order_id", "")
    cid = a.get("case_id", "")

    def log(key, state, note):
        sql(
            "INSERT INTO case_log(case_id,actor,status,note,created) VALUES(%s,%s,%s,%s,%s)",
            (key, user, state, note, time.time()),
        )

    def order(lock=False):
        o = one(
            "SELECT * FROM orders WHERE id=%s AND buyer=%s" + (" FOR UPDATE" if lock else ""), oid, user
        )
        o["items"] = rows(
            """SELECT i.*,p.model,p.title,p.category,v.color,coalesce(b.quantity,1) units,
                coalesce(b.gross_cents-b.discount_cents,i.paid*100) paid_cents,coalesce(b.discount_cents,0) discount_cents
                FROM items i JOIN variants v USING(sku) JOIN products p USING(model) LEFT JOIN line_pricing b USING(order_id,sku) WHERE i.order_id=%s ORDER BY i.sku""",
            oid,
        )
        for x in o["items"]:
            x["paid"] = x["paid_cents"] / 100
        return o

    def check(sku, quantity=0):
        o = order(True)
        if not sku and len(o["items"]) == 1:
            sku = o["items"][0]["sku"]
        line = require(
            next((x for x in o["items"] if x["sku"] == sku), None), "请指定订单中的商品 SKU", 422
        )
        days = (
            (date.fromisoformat(os.getenv("SHOP_DATE", date.today().isoformat())) - o["delivered"]).days
            if o["delivered"]
            else None
        )
        reason = ""
        if o["status"] != "delivered" or not line["paid"]:
            reason = "订单尚未付款或未签收"
        elif days is None or not 0 <= days <= line["days"]:
            reason = "超出订单约定的退换期限"
        else:
            reason = available(sql, line, quantity)
        return dict(eligible=not reason, reason=reason, elapsed=days, policy=o["policy"], **line)

    if op == "list_my_orders":
        return dict(
            orders=rows("SELECT id,status,delivered FROM orders WHERE buyer=%s ORDER BY id LIMIT 30", user)
        )
    if op == "get_order_detail":
        return order()
    if op == "order_cases":
        order()
        return dict(
            cases=rows(
                "SELECT id,order_id,state,kind FROM cases WHERE buyer=%s AND order_id=%s ORDER BY created DESC",
                user,
                oid,
            )
        )
    if op == "get_logistics":
        order()
        return dict(tracking=rows("SELECT step,detail FROM tracking WHERE order_id=%s ORDER BY step", oid))
    if op == "check_return_eligibility":
        return check(a.get("sku"), a.get("quantity", 0))
    if op == "search_products":
        term = a["query"]
        return dict(
            products=rows(
                "SELECT * FROM products WHERE LOCATE(%s,concat(model,title,category,specs))>0 ORDER BY model LIMIT 10",
                term,
            )
        )
    if op == "compare_products":
        return dict(
            products=[operate(db, user, role, "get_product_detail", {"model": m}) for m in a["models"]]
        )
    if op in ("get_product_detail", "check_inventory"):
        m = a["model"]
        product = one("SELECT * FROM products WHERE model=%s", m)
        product["variants"] = rows("SELECT * FROM variants WHERE model=%s", m)
        product["relations"] = rows("SELECT relation,dst FROM relations WHERE src=%s", m)
        return product
    if op == "handoff":
        require(role == "buyer", "需要顾客身份", 403)
        # The gateway creates this ID, never the model. Lost replies can be safely replayed.
        inserted = sql(
            """INSERT IGNORE INTO cases VALUES(%s,%s,'','','ticket','pending',0,'','',%s,NULL,%s)""",
            (cid, user, a["reason"], time.time()),
        )
        case = one(
            "SELECT state FROM cases WHERE id=%s AND buyer=%s AND kind='ticket' FOR UPDATE", cid, user
        )
        if inserted.rowcount:
            log(cid, "pending", "智能客服转交")
        sql(
            "INSERT INTO ticket_priority VALUES(%s,%s) ON DUPLICATE KEY UPDATE priority=GREATEST(priority,%s)",
            (cid, a["priority"], a["priority"]),
        )
        return dict(case_id=cid, state=case["state"], kind="ticket")
    if op == "assign":
        require(role == "admin", "需要管理员权限", 403)
        row = one("SELECT id FROM cases WHERE id=%s AND state='pending' FOR UPDATE", cid)
        handler = a["handler"]
        sql("UPDATE cases SET state='reviewing',handler=%s WHERE id=%s", (handler, cid))
        due = time.time() + max(60, int(os.getenv("SHOP_CASE_SLA_SECONDS", "1800")))
        sql(
            "INSERT INTO assignments VALUES(%s,%s,%s,0) ON DUPLICATE KEY UPDATE assigned=%s,due=%s",
            (cid, time.time(), due, time.time(), due),
        )
        log(cid, "reviewing", "分派给 " + handler)
        return dict(case_id=cid, state="reviewing", handler=handler)
    if op == "workload":
        require(role == "admin", "需要管理员权限", 403)
        return {
            "load": rows(
                "SELECT handler,COUNT(*) tasks FROM cases WHERE handler IS NOT NULL AND state IN ('reviewing','needs_info','received','awaiting_return') GROUP BY handler"
            ),
            "refunds": rows(
                "SELECT case_id,state,attempts FROM refund_queue WHERE state!='done' ORDER BY next_try LIMIT 100"
            ),
            "expired": sql("SELECT COALESCE(SUM(expired),0) FROM assignments").scalar(),
            "settled": sql("SELECT COUNT(*) FROM refund_queue WHERE state='done'").scalar(),
        }
    if op == "cases":
        if role == "support":
            return dict(
                cases=rows(
                    """SELECT id,kind,state,handler,created,COALESCE(priority,0) urgency,IF(handler=%s,buyer,'待接单') buyer,
                IF(handler=%s,reason,'接单后查看详情') reason,IF(handler=%s,order_id,'') order_id FROM cases LEFT JOIN ticket_priority ON cases.id=ticket_priority.case_id
                WHERE handler=%s OR (handler IS NULL AND state='pending')
                ORDER BY (state IN ('closed','completed','rejected','cancelled')), urgency DESC,created DESC LIMIT 100""",
                    user,
                    user,
                    user,
                    user,
                )
            )
        filt, params = ("", ()) if staff else (" WHERE buyer=%s", (user,))
        return dict(cases=rows("SELECT * FROM cases" + filt + " ORDER BY created DESC LIMIT 100", *params))
    if op == "get_aftersales_status":
        row = one("SELECT * FROM cases WHERE id=%s AND (buyer=%s OR %s)", cid, user, int(staff))
        if role == "support" and row["handler"] != user:
            require(row["state"] == "pending", "无权访问该工单", 403)
            return dict(
                id=cid,
                buyer="待接单",
                kind=row["kind"],
                state="pending",
                order_id="",
                reason="接单后查看详情",
                events=[],
                evidence="",
            )
        row["resolution"] = next(
            iter(rows("SELECT operation,amount FROM resolutions WHERE case_id=%s", cid)), None
        )
        units = rows("SELECT quantity,amount_cents FROM case_units WHERE case_id=%s", cid)
        if units:
            row.update(units[0])
            row["amount"] = row["amount_cents"] / 100
            if row["resolution"] and row["kind"] == "return":
                row["resolution"]["amount"] = row["amount"]
        if role == "admin":
            row["settlement"] = next(
                iter(rows("SELECT state,attempts FROM refund_queue WHERE case_id=%s", cid)), None
            )
        row["events"] = rows(
            "SELECT actor,status,note,created FROM case_log WHERE case_id=%s ORDER BY seq", cid
        )
        return row
    if op == "prepare":
        kind = a["kind"]
        require(kind in ("return", "exchange", "ticket", "cancel"), "操作无效", 422)
        if kind == "cancel":
            one(
                "SELECT id FROM cases WHERE buyer=%s AND id=%s AND state IN ('pending','reviewing','needs_info')",
                user,
                cid,
            )
        elif kind != "ticket":
            item = check(a.get("sku"), a.get("quantity", 0))
            if not item["eligible"]:
                return item
            a.update(
                sku=item["sku"],
                amount=item["amount_cents"] / 100,
                amount_cents=item["amount_cents"],
                quantity=item["quantity"],
                offset_units=item["offset_units"],
                policy=item["policy"],
            )
        elif oid:
            order()
        key = str(uuid4())
        sql("INSERT INTO drafts VALUES(%s,%s,%s,%s,NULL)", (key, user, json.dumps(a), time.time() + 600))
        return dict(token=key, **a)
    if op in ("create_exchange_request", "create_return_request", "create_ticket", "cancel_aftersales"):
        d = one("SELECT * FROM drafts WHERE token=%s AND buyer=%s FOR UPDATE", a["token"], user)
        p = json.loads(d["payload"])
        kind = p["kind"]
        require(op == ACTIONS[kind], "确认内容不一致", 409)
        if d["result"]:
            return json.loads(d["result"])
        require(d["expires"] > time.time(), "确认已过期，请重新申请", 409)
        oid = p.get("order_id", "")
        if kind == "cancel":
            cid = p["case_id"]
            require(
                sql(
                    "UPDATE cases SET state='cancelled' WHERE id=%s AND buyer=%s AND state IN ('pending','reviewing','needs_info')",
                    (cid, user),
                ).rowcount,
                "当前状态无法撤销",
                409,
            )
            state = "cancelled"
        else:
            if kind != "ticket":
                item = check(p["sku"], p.get("quantity", 0))
                require(
                    item["eligible"]
                    and all(p.get(k) == item[k] for k in ("amount_cents", "offset_units", "quantity"))
                    and p["policy"] == item["policy"],
                    "订单已变更或已申请，请重新核对",
                    409,
                )
            cid = str(uuid4())
            state = "pending"
            sql(
                "INSERT INTO cases VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s)",
                (
                    cid,
                    user,
                    oid,
                    p.get("sku", ""),
                    kind,
                    state,
                    Decimal(p.get("amount_cents", 0)) / 100,
                    p.get("policy", ""),
                    p.get("image_id", ""),
                    p["reason"],
                    time.time(),
                ),
            )
            if kind != "ticket":
                sql(
                    "INSERT INTO case_units VALUES(%s,%s,%s,%s)",
                    (cid, p["quantity"], p["amount_cents"], p["offset_units"]),
                )
        log(cid, state, "用户确认")
        result = dict(case_id=cid, state=state, kind=kind)
        sql("UPDATE drafts SET result=%s WHERE token=%s", (json.dumps(result), a["token"]))
        return result
    if op == "transition":
        row = one("SELECT * FROM cases WHERE id=%s FOR UPDATE", cid)
        action = a["action"]
        state = row["state"]
        handler = row["handler"]
        if action in ("reply", "request_info", "reject"):
            require(a["note"].strip(), "请填写处理说明", 422)
        if action == "reconcile":
            require(role == "admin" and state == "refunding", "需要管理员核对待退款记录", 403)
            new = settle(sql, cid, state, user)
        elif action == "supply":
            require(user == row["buyer"] and state == "needs_info" and a["note"].strip(), "请补充说明", 409)
            new = "reviewing"
        else:
            require(staff, "需要客服权限", 403)
            require(action == "claim" or handler == user, "请由接单客服处理", 403)
            options = dict(STEPS.get(state, {}))
            if row["kind"] == "ticket" and state == "reviewing":
                options = {"reply": state, "close": "closed", "request_info": "needs_info"}
            new = require(options.get(action), "不允许的状态变更", 409)
            handler = user
        if new == "reviewing":
            due = time.time() + max(60, int(os.getenv("SHOP_CASE_SLA_SECONDS", "1800")))
            sql(
                "INSERT INTO assignments VALUES(%s,%s,%s,0) ON DUPLICATE KEY UPDATE assigned=%s,due=%s",
                (cid, time.time(), due, time.time(), due),
            )
        if action == "complete":
            if row["kind"] == "return":
                amount = sql("SELECT amount_cents FROM case_units WHERE case_id=%s", (cid,)).scalar()
                if amount is None:
                    amount = row["amount"] * 100
                sql(
                    "INSERT INTO refund_queue(case_id,amount_cents,next_try,state) VALUES(%s,%s,%s,'retry')",
                    (cid, amount, time.time()),
                )
                new = settle(sql, cid, state, user)
            else:
                sql("INSERT INTO resolutions VALUES(%s,'replacement',0,%s)", (cid, time.time()))
        sql("UPDATE cases SET handler=%s,state=%s WHERE id=%s", (handler, new, cid))
        log(cid, new, a["note"] or action)
        return dict(case_id=cid, state=new)
    raise HTTPException(404, "未知操作")


ACTIONS = {
    "return": "create_return_request",
    "exchange": "create_exchange_request",
    "ticket": "create_ticket",
    "cancel": "cancel_aftersales",
}
