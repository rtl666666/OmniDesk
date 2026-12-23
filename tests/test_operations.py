"""Use throwaway MySQL, the real HTTP/MCP transports and no API keys."""

import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import app
from commerce.seed import picture
from multimodal.media import png
from tests.mysql_fixture import isolated_mysql


class Shop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated_mysql())
        cls.enterClassContext(
            patch.dict(
                os.environ,
                OMNIDESK_ADMIN_PASSWORD="shop-test-only",
                SHOP_DEMO_PASSWORD="shop-test-only",
                SHOP_REVIEW_PASSWORD="shop-test-only",
                SHOP_OTHER_PASSWORD="shop-test-only",
                SHOP_SUPPORT_PASSWORD="shop-test-only",
                SHOP_REDIS="",
                SHOP_URL="",
                REDIS_URL="",
                CHROMA_HOST="",
                LOCAL_CHROMA="0",
                ENABLE_LLM="0",
                SHOP_SCALE="small",
                CLIP_PATH="",
                VISION_URL="",
            )
        )
        cls.c = cls.enterClassContext(TestClient(app))
        cls.headers = {}
        for user in ("buyer", "support", "other", "admin", "review"):
            r = cls.c.post("/auth/login", json=dict(username=user, password="shop-test-only"))
            cls.headers[user] = {"Authorization": "Bearer " + r.json()["access_token"]}

    def post(self, path, data, user="buyer", code=200):
        r = self.c.post(path, headers=self.headers[user], json=data)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def ask(self, q, **kw):
        return self.post("/chat", dict(message=q, **kw))

    def test_ownership(self):
        self.assertEqual(self.c.get("/cases").status_code, 401)
        self.post("/chat", dict(message="查订单 ORD10001"), "other", 404)
        self.post("/chat", dict(message="查订单 ORD10001", user_id="buyer"), code=422)
        self.assertNotIn("confirmation", self.ask("ORD10003 退款")["cards"])
        self.assertEqual(self.c.get("/tasks").status_code, 404)

    def test_logistics(self):
        r = self.ask("快递到哪了")
        self.assertIn("orders", r["cards"])
        result = self.ask("ORD10002", conv_id=r["conv_id"])
        self.assertEqual(len(result["cards"]["tracking"]), 2)
        self.post("/feedback/" + result["request_id"], dict(helpful=False))
        self.post("/feedback/" + result["request_id"], dict(helpful=True), "other", 404)
        self.assertEqual(
            self.c.get("/traces/" + result["request_id"], headers=self.headers["other"]).status_code, 404
        )

    def test_ticket(self):
        cid = self.ask("要求人工客服")["cards"]["handoff"]["case_id"]
        path = "/cases/" + cid + "/action"
        self.post(path, dict(action="claim"), code=403)
        self.post(path, dict(action="claim"), "support")
        self.post(path, dict(action="request_info", note="请补充型号"), "support")
        self.post(path, dict(action="supply", note="A100"))
        self.post(path, dict(action="reply", note="请先重置配对"), "support")
        self.post(path, dict(action="close"), "support")
        self.post(
            "/cases/" + cid + "/faq",
            dict(question="我的订单 ORD10001", answer="联系客服确认"),
            "admin",
            422,
        )
        self.post(
            "/cases/" + cid + "/faq", dict(question="如何核对型号", answer="查看商品底部的铭牌"), "admin"
        )
        self.assertEqual(self.c.get("/cases/" + cid, headers=self.headers["other"]).status_code, 404)

    def test_return(self):
        result = self.ask("A100 ORD10001 左耳没声音，换一个")
        self.assertEqual(set(result["agent_types"]), {"technical", "order", "aftersales"})
        p = result["cards"]["confirmation"]
        payload = dict(kind=p["kind"], token=p["token"])
        self.post("/confirm", payload, "other", 409)
        with ThreadPoolExecutor(2) as pool:
            first, second = list(pool.map(lambda _: self.post("/confirm", payload), range(2)))
        self.assertEqual(first, second)
        self.assertNotIn("confirmation", self.ask("ORD10001 退款")["cards"])
        path = "/cases/" + first["case_id"] + "/action"
        for step in ["claim", "approve", "receive", "complete"]:
            self.post(path, dict(action=step), "support")
        self.post(path, dict(action="complete"), "support", 409)
        with app.state.directory.connect() as db:
            self.assertEqual(
                list(
                    db.exec_driver_sql(
                        "SELECT state,amount FROM cases WHERE order_id='ORD10001' AND kind='exchange'"
                    )
                ),
                [("completed", 299)],
            )

    def test_photo(self):
        upload = self.c.post(
            "/images", headers=self.headers["buyer"], files={"file": ("pic.png", png(picture("K100")))}
        )
        key = upload.json()["image_id"]
        self.assertEqual(self.c.get("/images/" + key, headers=self.headers["other"]).status_code, 404)
        result = self.ask("这个是什么", image_id=key)
        self.assertEqual(result["cards"]["candidates"][0]["model"], "K100")

    def test_product(self):
        self.assertEqual(len(self.ask("A100 和 A200 对比")["cards"]["products"]), 2)
        msg = self.ask("A100 蓝牙连不上")
        self.assertEqual(msg["sources"][0]["model"], "A100")
        self.assertIn("5 秒", msg["response"])
        self.assertEqual(self.ask("A100 库存")["intent"], "inventory")

    def test_ingest(self):
        r = self.c.post(
            "/knowledge/upload?model=K100&visibility=internal",
            headers=self.headers["admin"],
            files={"file": ("secret.md", "隐藏配件 密码纸".encode())},
        )
        key = r.json()["id"]
        for _ in range(80):
            if self.c.get("/knowledge/" + key + "/chunks", headers=self.headers["admin"]).json():
                break
            time.sleep(0.15)
        self.post("/knowledge/" + key + "/publish", {}, "admin")
        q = {"query": "隐藏配件"}
        self.assertIn("密码纸", str(self.post("/search", q, "admin")))
        self.assertNotIn("密码纸", str(self.post("/search", q)))
        self.post("/knowledge/" + key + "/archive", {}, "admin")
        self.assertNotIn("密码纸", str(self.post("/search", q, "admin")))

    def test_policy_and_mismatch(self):
        self.assertIn("15天", self.ask("耳机多久可以退货？")["response"])
        self.assertNotIn("confirmation", self.ask("ORD10001 K100 退货")["cards"])
        self.assertNotIn("confirmation", self.ask("ORD10001 ORD10002 退款")["cards"])
        self.assertNotIn("confirmation", self.ask("ORD10001 不要退货了")["cards"])

    def test_cancel(self):
        key = self.ask("转人工")["cards"]["handoff"]["case_id"]
        revoke = self.post("/cases/" + key + "/cancel", {})
        self.post("/confirm", dict(token=revoke["token"], kind="cancel"))
        self.assertEqual(
            self.c.get("/cases/" + key, headers=self.headers["buyer"]).json()["state"], "cancelled"
        )
        self.post("/cases/" + key + "/action", dict(action="claim"), "support", 409)

    def test_stream_and_scopes(self):
        payload = {"message": "A100 库存"}
        r = self.c.post("/chat/stream", headers=self.headers["buyer"], json=payload)
        self.assertIn("event: result", r.text)
        self.assertIn("剩余", r.text)
        self.post("/knowledge/missing/archive", {}, "buyer", 403)
        self.assertEqual(self.c.get("/monitor", headers=self.headers["buyer"]).status_code, 403)
        self.assertEqual(
            self.c.post(
                "/mcp", headers={**self.headers["buyer"], "Origin": "https://example.invalid"}, json={}
            ).status_code,
            403,
        )

    def test_llm_plan_is_bounded(self):
        from types import SimpleNamespace as Obj
        from unittest.mock import AsyncMock

        for tool, expected in [
            ("create_return_request", "get_product_detail"),
            ("check_inventory", "check_inventory"),
        ]:
            llm = AsyncMock(return_value=Obj(content=[Obj(type="tool_use", name=tool, input={})]))
            with patch.dict(os.environ, ENABLE_LLM="1"), patch("agents.specialists.generate", llm):
                r = self.ask("介绍一下 A100")
            self.assertEqual(r["tools"], [expected])
            self.assertFalse(any(t["name"].startswith("create_") for t in llm.call_args.kwargs["tools"]))

    def test_issue_refund_and_evidence(self):
        key = self.c.post(
            "/images", headers=self.headers["other"], files={"file": ("a.png", png(picture("A100")))}
        ).json()["image_id"]
        r = self.post("/chat", dict(message="ORD10004 申请退货 C100-0", image_id=key), "other")
        p = r["cards"]["confirmation"]
        key2 = self.post("/confirm", dict(kind=p["kind"], token=p["token"]), "other")["case_id"]
        self.assertEqual(
            self.c.get(f"/images/{key}?case_id={key2}", headers=self.headers["support"]).status_code, 403
        )
        self.post(f"/cases/{key2}/action", dict(action="claim"), "support")
        self.assertEqual(
            self.c.get(f"/images/{key}?case_id={key2}", headers=self.headers["support"]).status_code, 200
        )
        for action in ("approve", "receive", "complete"):
            self.post(f"/cases/{key2}/action", dict(action=action), "support")
        result = self.c.get("/cases/" + key2, headers=self.headers["other"]).json()
        self.assertEqual(result["resolution"], {"operation": "simulated_refund", "amount": 129})

    def test_expired_and_replay(self):
        draft = self.ask("ORD10001 申请退货")["cards"]["confirmation"]
        with app.state.directory.connect() as db:
            db.exec_driver_sql("UPDATE drafts SET expires=0 WHERE token=%s", (draft["token"],))
        self.post("/confirm", dict(token=draft["token"], kind="return"), code=409)
