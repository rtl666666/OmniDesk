"""Deterministic fixtures. Dates are relative to the chosen sandbox date."""

import os
import random
from datetime import date, timedelta

from PIL import Image, ImageDraw

from commerce.settlement import TABLES, allocate

SCHEMA = {
    **TABLES,
    "buyers": "id varchar(48) primary key",
    "products": "model varchar(16) primary key, title varchar(80), category varchar(30), specs varchar(300), price int, warranty int",
    "variants": "sku varchar(24) primary key, model varchar(16), color varchar(10), stock int",
    "relations": "src varchar(16), relation varchar(32), dst varchar(32),primary key(src,relation,dst)",
    "orders": "id varchar(24) primary key, buyer varchar(48), status varchar(24), delivered date, policy varchar(50), index(buyer,id)",
    "items": "order_id varchar(24), sku varchar(24), paid int, days int, primary key(order_id,sku)",
    "tracking": "order_id varchar(24), step int, detail varchar(60), primary key(order_id,step)",
    "drafts": "token char(36) primary key,buyer varchar(48),payload text,expires double,result text",
    "cases": "id char(36) primary key,buyer varchar(48),order_id varchar(24),sku varchar(24),kind varchar(20),state varchar(24),amount decimal(18,2),policy varchar(50), evidence varchar(40),reason text,handler varchar(48),created double,index(buyer,created),index(order_id,sku)",
    "resolutions": "case_id char(36) primary key, operation varchar(20), amount decimal(18,2),created double",
    "ticket_priority": "case_id char(36) primary key, priority int not null",
    "case_log": "seq bigint auto_increment primary key, case_id char(36),actor varchar(48),status varchar(24),note text,created double,index(case_id)",
}
BASE = [
    ("A100", "云声降噪耳机", "耳机", "蓝牙 5.3 · AAC · 续航 30 小时 · USB-C", 299),
    ("A200", "极光头戴耳机", "耳机", "蓝牙 5.4 · LDAC · 续航 50 小时 · USB-C", 599),
    ("K100", "雾凇机械键盘", "键盘", "87 键 · 热插拔 · USB-C 有线", 399),
    ("C100", "轻旅快充头", "充电器", "65W · PD 3.0 · 双 USB-C", 129),
]


def product(i):
    if i < 4:
        return BASE[i]
    m, t, c, s, p = BASE[i % 4]
    return m[0] + str(300 + i), t + str(i), c, s, p + i


def picture(model):
    # Local catalogue artwork, also used as a reproducible image retrieval fixture.
    im = Image.new("RGB", (360, 280), "#f1f4f8")
    d = ImageDraw.Draw(im)
    ink = "#243045"
    if model.startswith("A"):
        d.arc((91, 37, 269, 235), 170, 370, ink, 18)
        for x in (81, 222):
            d.rounded_rectangle((x, 129, x + 57, 228), 23, ink)
            d.rounded_rectangle((x + 9, 142, x + 46, 216), 17, "#8794f7" if model == "A100" else "#f58c65")
    elif model.startswith("K"):
        d.rounded_rectangle((26, 74, 334, 205), 12, ink)
        for i in range(10):
            for j in range(4):
                x, y = 36 + 29 * i, 84 + 29 * j
                d.rounded_rectangle((x, y, x + 24, y + 24), 4, "#97a6ff" if i == 9 else "white")
    else:
        for x in (148, 202):
            d.rectangle((x, 35, x + 10, 97), ink)
        d.rounded_rectangle((113, 84, 248, 231), 22, ink)
        for y in (137, 170):
            d.rounded_rectangle((154, y, 207, y + 12), 6, "#ffaf77")
    return im


def seed(engine, large=False):
    n = 10000 if large else 40
    today = date.fromisoformat(os.getenv("SHOP_DATE", date.today().isoformat()))
    rng = random.Random(42)
    with engine.begin() as db:
        sql = db.exec_driver_sql
        for table, columns in SCHEMA.items():
            sql(
                f"CREATE TABLE IF NOT EXISTS {table} ({columns}) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin"
            )
        # Keep the existing yuan display column precise when upgrading an earlier sandbox.
        for name in ("cases", "resolutions"):
            field = sql(f"SHOW COLUMNS FROM {name} LIKE 'amount'").first()
            if field and field[1].startswith("int"):
                sql(f"ALTER TABLE {name} MODIFY amount decimal(18,2)")
        if sql("SELECT 1 FROM products LIMIT 1").first():
            return

        def put(name, rows):
            if not rows:
                return
            fields = ",".join(["%s"] * len(rows[0]))
            sql(f"INSERT INTO {name} VALUES({fields})", rows)

        buyers = ["buyer", "other"] + [f"user{i:04d}" for i in range(998 if large else 4)]
        put("buyers", [(b,) for b in buyers])
        products = [product(i) for i in range(100 if large else 4)]
        put("products", [(*p, 365) for p in products])
        put(
            "variants",
            [
                (p[0] + f"-{j}", p[0], c, rng.randrange(0, 80))
                for p in products
                for j, c in enumerate(["黑", "白", "蓝"])
            ],
        )
        put(
            "relations",
            [(p[0], "支持", p[3].split(" · ")[0]) for p in products]
            + [("C100", "兼容", "A100"), ("C100", "兼容", "A200")],
        )
        orders, items, tracks, cases = [], [], [], []
        for i in range(n):
            oid = f"ORD{10001 + i}"
            owner = buyers[0 if i < 3 else 1 if i == 3 else i % len(buyers)]
            if i == 5:
                owner = "buyer"
            status = (
                "shipped"
                if i == 1
                else "unpaid"
                if i == 2
                else "delivered"
                if i < 1100
                else rng.choice(["delivered", "delivered", "shipped", "unpaid"])
            )
            days = 10 if i == 0 else 3 if i < 1100 else rng.randint(0, 60)
            orders.append(
                (
                    oid,
                    owner,
                    status,
                    today - timedelta(days=days) if status == "delivered" else None,
                    "demo-v1",
                )
            )
            for j in range(1 + int(i % 2 == 1)):
                m, _, category, _, price = products[(i + j) % len(products)]
                sku = m + "-0"
                items.append(
                    (oid, sku, 0 if status == "unpaid" else price, 15 if category == "耳机" else 7)
                )
            steps = (
                [
                    "已揽件",
                    "运输中",
                    "始发仓出库",
                    "到达分拨中心",
                    "跨城运输",
                    "目的地分拨",
                    "到达网点",
                    "派送中",
                    "已签收",
                ]
                if large
                else ["已揽件", "运输中", "到达分拨中心", "派送中", "已签收"]
            )
            tracks.extend(
                (oid, k, s)
                for k, s in enumerate(steps[: {"delivered": len(steps), "shipped": 2, "unpaid": 0}[status]])
            )
            if large and 10 <= i < 1010:
                cases.append(
                    (
                        f"sample-{i}",
                        owner,
                        oid,
                        sku,
                        "return",
                        "completed",
                        price,
                        "demo-v1",
                        "",
                        "样例退货",
                        "support",
                        i,
                    )
                )
            if large and 1010 <= i < 1510:
                cases.append(
                    (
                        f"sample-{i}",
                        owner,
                        oid,
                        sku,
                        "ticket",
                        "closed",
                        0,
                        "demo-v1",
                        "",
                        "样例咨询",
                        "support",
                        i,
                    )
                )
        demo = [r for r in items if r[0] == "ORD10006"]
        gross = [r[2] * (3 if i == 0 else 1) * 100 for i, r in enumerate(demo)]
        discounts = allocate(gross, 1001)
        put(
            "line_pricing",
            [(row[0], row[1], 3 if i == 0 else 1, gross[i], discounts[i]) for i, row in enumerate(demo)],
        )
        for name, rows in [("orders", orders), ("items", items), ("tracking", tracks), ("cases", cases)]:
            put(name, rows)
