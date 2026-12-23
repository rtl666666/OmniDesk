"""Deterministic controller ablation. Simulated planner, real MCP, service and temporary MySQL."""

import json
import os
import statistics
import time
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from agents.react import ActionLoop
from api.main import app
from tests.mysql_fixture import isolated_mysql

SCENARIOS = [
    ("stock", "A100 有货吗", "", ["剩余"]),
    ("order", "ORD10001 订单", "", ["已签收"]),
    ("shipping", "ORD10002 物流", "", ["运输中", "已揽件"]),
    ("mixed", "查 ORD10002 物流，同时对比 A100 和 A200", "", ["已揽件", "LDAC"]),
    ("eligible", "ORD10001 可以退货吗", "", ["15 天", "符合申请条件"]),
    ("transient", "K100 库存", "once", ["剩余"]),
    ("backup", "A200 库存", "stock", ["剩余"]),
    ("partial", "查 ORD10002 物流，同时对比 A100 和 A200", "carrier", ["LDAC", "部分查询"]),
]


def evaluate():
    summary = {}
    with (
        isolated_mysql(),
        patch.dict(
            os.environ,
            OMNIDESK_ADMIN_PASSWORD="internal-only-demo",
            SHOP_DEMO_PASSWORD="internal-only-demo",
            SHOP_SCALE="small",
            SHOP_URL="",
            SHOP_REDIS="",
            REDIS_URL="",
            CHROMA_HOST="",
            LOCAL_CHROMA="0",
            CLIP_PATH="",
            ENABLE_LLM="1",
            VISION_URL="",
        ),
        TestClient(app) as c,
    ):
        token = c.post("/auth/login", json=dict(username="buyer", password="internal-only-demo")).json()[
            "access_token"
        ]
        gateway = app.state.directory.gateway
        original = gateway.send
        init = ActionLoop.__init__
        for mode in ("fixed", "always", "adaptive"):
            rows = []

            def setup(self, *a, **kw):
                init(self, *a, **kw)
                self.force_planner = mode == "always"
                self.recovery = mode != "fixed"

            for label, q, fault, expected in SCENARIOS:
                attempts = decisions = 0

                async def planner(*a, **kw):
                    nonlocal decisions
                    decisions += 1
                    options = json.loads(kw["messages"][0]["content"])["available"]
                    return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(options))])

                async def send(user, role, op, args):
                    nonlocal attempts
                    if op == "check_inventory" and fault in ("stock", "once"):
                        attempts += 1
                        if attempts == 1 or fault == "stock":
                            raise HTTPException(503)
                    if op == "get_logistics" and fault == "carrier":
                        raise HTTPException(503)
                    return await original(user, role, op, args)

                with (
                    patch.object(gateway, "send", send),
                    patch.object(ActionLoop, "__init__", setup),
                    patch("agents.react.generate", planner),
                    patch.dict(os.environ, ENABLE_LLM="0" if mode == "fixed" else "1"),
                ):
                    start = time.perf_counter()
                    response = c.post(
                        "/chat", json={"message": q}, headers={"Authorization": "Bearer " + token}
                    )
                    response.raise_for_status()
                    r = response.json()
                    elapsed = round((time.perf_counter() - start) * 1000, 2)
                match = all(s in r["response"] for s in expected) and "confirmation" not in r["cards"]
                rows.append(
                    dict(
                        case=label,
                        answer_ok=match,
                        completed=match and r["outcome"] == "answered",
                        mode=r["mode"],
                        rounds=r["rounds"],
                        planner_decisions=decisions,
                        calls=r["tools"],
                        outcome=r["outcome"],
                        ms=elapsed,
                    )
                )
            summary[mode] = dict(
                total=len(rows),
                completed=sum(x["completed"] for x in rows),
                checks_passed=sum(x["answer_ok"] for x in rows),
                decisions=sum(x["planner_decisions"] for x in rows),
                mean_rounds=statistics.mean(x["rounds"] for x in rows),
                cases=rows,
            )
    return dict(planner="scripted, no remote inference", results=summary)


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))
