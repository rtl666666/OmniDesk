"""All paid balances are in CNY fen. A return reserves units until cancelled or rejected."""

import time
from decimal import Decimal

from fastapi import HTTPException

TABLES = {
    "line_pricing": """order_id varchar(24),sku varchar(24),quantity int,gross_cents bigint,discount_cents bigint,
    PRIMARY KEY(order_id,sku),CHECK(quantity>0 AND gross_cents>=discount_cents AND discount_cents>=0)""",
    "case_units": """case_id char(36) PRIMARY KEY,quantity int,amount_cents bigint,offset_units int,
    CHECK(quantity>0 AND amount_cents>=0)""",
    "refund_queue": "case_id char(36) PRIMARY KEY,amount_cents bigint,attempts int DEFAULT 0,next_try double,state varchar(16),INDEX(state,next_try)",
    "channel_receipts": "case_id char(36) PRIMARY KEY,amount_cents bigint,created double",
    "assignments": "case_id char(36) PRIMARY KEY,assigned double,due double,expired int default 0,INDEX(due)",
}


def allocate(gross, discount):
    """Largest remainder, stable line order breaks ties."""
    total = sum(gross)
    if total <= 0 or min(gross) < 0 or not 0 <= discount <= total:
        raise ValueError("invalid discount")
    shares = [x * discount // total for x in gross]
    for i in sorted(range(len(gross)), key=lambda i: -(gross[i] * discount % total))[
        : discount - sum(shares)
    ]:
        shares[i] += 1
    return shares


def available(sql, line, requested):
    rows = sql(
        """SELECT c.state,u.quantity FROM cases c LEFT JOIN case_units u ON c.id=u.case_id
        WHERE c.order_id=%s AND c.sku=%s AND c.kind!='ticket' AND c.state NOT IN ('cancelled','rejected')""",
        (line["order_id"], line["sku"]),
    ).all()
    total = line["units"]
    used = sum(r.quantity or total for r in rows)
    left = total - used
    n = requested or left
    if any(r.state != "completed" for r in rows) or left <= 0:
        return "该商品已有售后记录"
    if not 1 <= n <= left:
        return f"剩余可申请 {left} 件，请核对件数"
    paid = line["paid_cents"]
    amount = paid * (used + n) // total - paid * used // total
    line.update(remaining=left, quantity=n, amount_cents=amount, offset_units=used)
    return ""


def settle(sql, cid, state, user):
    job = sql("SELECT * FROM refund_queue WHERE case_id=%s FOR UPDATE", (cid,)).mappings().one()
    if job["state"] == "done":
        return "completed"
    if state not in ("received", "refunding"):
        raise HTTPException(409, "无需结算")
    # The mock channel has a unique key. Read the receipt before any retry.
    receipt = sql("SELECT amount_cents FROM channel_receipts WHERE case_id=%s", (cid,)).scalar()
    if receipt is None:
        import os

        if os.getenv("SHOP_SIMULATE_CHANNEL_DOWN") != "1":
            sql("INSERT INTO channel_receipts VALUES(%s,%s,%s)", (cid, job["amount_cents"], time.time()))
            receipt = job["amount_cents"]
    attempt = job["attempts"] + 1
    if receipt != job["amount_cents"]:
        status = "review" if receipt is not None or attempt >= 5 else "retry"
        sql(
            "UPDATE refund_queue SET attempts=%s,state=%s,next_try=%s WHERE case_id=%s",
            (attempt, status, time.time() + min(300, 2**attempt * 5), cid),
        )
        return "refunding"
    sql(
        "INSERT INTO resolutions VALUES(%s,'simulated_refund',%s,%s)",
        (cid, Decimal(receipt) / 100, time.time()),
    )
    sql("UPDATE refund_queue SET state='done',attempts=%s WHERE case_id=%s", (attempt, cid))
    return "completed"


def recover(engine):
    with engine.begin() as db:
        sql = db.exec_driver_sql
        # Lock cases before refund_queue, in the same order as the interactive path.
        row = sql(
            """SELECT id,state FROM cases WHERE state='refunding' AND id IN
            (SELECT case_id FROM refund_queue WHERE state='retry' AND next_try<=%s)
            LIMIT 1 FOR UPDATE SKIP LOCKED""",
            (time.time(),),
        ).first()
        if row:
            status = settle(sql, row.id, row.state, "system")
            sql("UPDATE cases SET state=%s WHERE id=%s", (status, row.id))
            sql(
                "INSERT INTO case_log(case_id,actor,status,note,created) VALUES(%s,'system',%s,'核对退款回执',%s)",
                (row.id, status, time.time()),
            )
        expired = sql(
            """SELECT id FROM cases WHERE state='reviewing' AND id IN
            (SELECT case_id FROM assignments WHERE due<%s) LIMIT 50 FOR UPDATE SKIP LOCKED""",
            (time.time(),),
        ).all()
        for (cid,) in expired:
            sql("UPDATE cases SET state='pending',handler=NULL WHERE id=%s", (cid,))
            sql("UPDATE assignments SET expired=expired+1,due=NULL WHERE case_id=%s", (cid,))
            sql("INSERT INTO ticket_priority VALUES(%s,3) ON DUPLICATE KEY UPDATE priority=3", (cid,))
            sql(
                "INSERT INTO case_log(case_id,actor,status,note,created) VALUES(%s,'system','pending','处理超时，重新分派',%s)",
                (cid, time.time()),
            )


async def worker(engine):
    import asyncio
    import logging

    while True:
        try:
            await asyncio.to_thread(recover, engine)
        except Exception as exc:
            logging.warning("shop recovery failed: %s", type(exc).__name__)
        await asyncio.sleep(5)
