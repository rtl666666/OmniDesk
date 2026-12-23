"""Business outcomes and failure recovery. Runs against disposable MySQL."""

import asyncio
import os
import time
from types import SimpleNamespace as Obj
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from PIL import Image

from api import main
from multimodal.media import png
from tests import test_operations


class Upgrade(TestCase):
    setUpClass = classmethod(test_operations.Shop.setUpClass.__func__)
    ask = test_operations.Shop.ask
    post = test_operations.Shop.post

    def test_no_accidental_writes(self):
        with main.app.state.directory.connect() as db:
            count = db.exec_driver_sql("SELECT COUNT(*) FROM drafts").scalar()
        for text in [
            "ORD10001 退款已收到，谢谢",
            "我不是想退货 ORD10001",
            "ORD10001 可以退吗",
            "ORD10001 可以换货吗",
            "ORD10001 怎么退货",
            "ORD10001 先不要换货",
        ]:
            r = self.ask(text)
            self.assertNotIn("confirmation", r["cards"], text)
        with main.app.state.directory.connect() as db:
            self.assertEqual(db.exec_driver_sql("SELECT COUNT(*) FROM drafts").scalar(), count)

    def test_field_issues(self):
        self.assertIn("tracking", self.ask("不用转人工，帮我查 ORD10002 物流")["cards"])
        self.assertIn("PD 3.0", self.ask("C100 支持 PD 3.0 协议吗？")["response"])
        self.assertIn("黑", self.ask("A100 是什么颜色")["response"])
        self.assertIn("暂无", self.ask("查 ORD10002 的售后进度")["response"])
        self.assertEqual(self.ask("订单 ORD10001 是不是买的 K100？想换货")["outcome"], "clarify")
        self.assertEqual(self.ask("ORD10001 想换 K100")["outcome"], "clarify")
        r = self.ask("查 ORD10002 物流，同时对比 A100 和 A200")
        self.assertEqual(r["mode"], "react")
        self.assertEqual(len(r["cards"]["products"]), 2)
        self.assertIn("tracking", r["cards"])
        self.assertTrue({"compare", "logistics"}.issubset(r["intents"]))

    def test_blank_photo(self):
        photo = self.c.post(
            "/images",
            headers=self.headers["buyer"],
            files={"file": ("blank.png", png(Image.new("RGB", (256, 256), "white")))},
        )
        r = self.ask("这是什么商品", image_id=photo.json()["image_id"])
        self.assertEqual(r["cards"]["candidates"], [])
        self.assertEqual(r["outcome"], "clarify")

    def test_troubleshooting(self):
        r = self.ask("A100 蓝牙连不上")
        answers = {r["response"]}
        for i in range(2):
            r = self.ask("还是不行", conv_id=r["conv_id"])
            answers.add(r["response"])
        self.assertEqual(len(answers), 3)
        self.assertEqual(self.ask("还是没解决", conv_id=r["conv_id"])["intent"], "ticket")

    def test_partial_refund_and_recovery(self):
        from commerce.settlement import recover

        d = main.app.state.directory
        oid = "ORD10006"
        with d.connect() as db:
            sku, net = db.exec_driver_sql(
                "SELECT sku,gross_cents-discount_cents FROM line_pricing WHERE order_id=%s AND quantity=3",
                (oid,),
            ).one()
            discount = db.exec_driver_sql(
                "SELECT SUM(discount_cents) FROM line_pricing WHERE order_id=%s", (oid,)
            ).scalar()
        self.assertEqual(discount, 1001)

        def draft(n):
            return self.ask(f"{oid} {sku} 申请退货{n}件")["cards"]["confirmation"]

        first = draft(1)
        stale = draft(1)
        amounts = []
        for idx, n in enumerate([1, 2]):
            p = first if idx == 0 else draft(n)
            self.assertEqual(p["quantity"], n)
            amounts.append(p["amount_cents"])
            cid = self.post("/confirm", dict(kind="return", token=p["token"]))["case_id"]
            path = "/cases/" + cid + "/action"
            for act in ("claim", "approve", "receive"):
                self.post(path, dict(action=act), "support")
            with patch.dict(os.environ, SHOP_SIMULATE_CHANNEL_DOWN="1"):
                self.assertEqual(self.post(path, dict(action="complete"), "support")["state"], "refunding")
            with d.connect() as db:
                db.exec_driver_sql("UPDATE refund_queue SET next_try=0 WHERE case_id=%s", (cid,))
            recover(d.engine)
            recover(d.engine)
            detail = self.c.get("/cases/" + cid, headers=self.headers["buyer"]).json()
            self.assertEqual(detail["state"], "completed")
            self.assertEqual(detail["amount_cents"], amounts[-1])
            if idx == 0:
                self.post("/confirm", dict(kind="return", token=stale["token"]), code=409)
            with d.connect() as db:
                self.assertEqual(
                    int(
                        db.exec_driver_sql(
                            "SELECT amount FROM resolutions WHERE case_id=%s", (cid,)
                        ).scalar_one()
                        * 100
                    ),
                    p["amount_cents"],
                )
        self.assertEqual(sum(amounts), net)
        self.assertNotIn("confirmation", self.ask(f"{oid} {sku} 申请退货1件")["cards"])
        self.assertEqual(len(self.ask("查 ORD10006 的售后进度")["cards"]["cases"]), 2)

    def test_reassign(self):
        from commerce.settlement import recover

        d = main.app.state.directory
        cid = self.ask("转人工")["cards"]["handoff"]["case_id"]
        self.post("/cases/" + cid + "/action", dict(action="claim"), "support")
        with d.connect() as db:
            db.exec_driver_sql("UPDATE assignments SET due=0 WHERE case_id=%s", (cid,))
        recover(d.engine)
        self.assertEqual(
            self.c.get("/cases/" + cid, headers=self.headers["buyer"]).json()["state"], "pending"
        )

    def test_context_and_cache(self):
        one = self.ask("查 ORD10002 物流")
        two = self.ask("查 ORD10002 物流")
        self.assertEqual(two["intent_source"], "cache")
        self.assertEqual(two["tools"], one["tools"])
        self.assertEqual(two["llm_calls"], 0)
        follow = self.ask("A100 库存")
        self.assertEqual(self.ask("它的颜色", conv_id=follow["conv_id"])["entities"]["models"], ["A100"])
        self.assertEqual(self.ask("它的颜色")["entities"]["models"], [])

    def test_react_rejects_write_and_duplicate(self):
        from fastapi import HTTPException

        from agents.react import ActionLoop

        loop = ActionLoop(Obj(model="test", client=None), "react")
        loop.charge("get_logistics", {"order_id": "x"})
        with self.assertRaises(HTTPException):
            loop.charge("get_logistics", {"order_id": "x"})
        res = Obj(content=[Obj(type="text", text='["create_return_request"]')])
        with (
            patch.dict(os.environ, ENABLE_LLM="1"),
            patch("agents.react.generate", AsyncMock(return_value=res)) as llm,
        ):
            r = self.ask("查 ORD10002 物流，同时对比 A100 和 A200")
            self.assertTrue(llm.called)
            self.assertNotIn("confirmation", r["cards"])
            self.assertLessEqual(r["rounds"], 3)

    def test_uncertain_llm(self):
        res = Obj(content=[Obj(type="text", text='["return"]')])
        with (
            patch.dict(os.environ, ENABLE_LLM="1"),
            patch("core.intent_recognizer.generate", AsyncMock(return_value=res)),
        ):
            r = self.ask("那上次的呢")
            self.assertNotIn("confirmation", r["cards"])
            self.assertEqual(r["action"], "consult")

    def test_recovery_and_partial(self):
        from fastapi import HTTPException

        gateway = main.app.state.directory.gateway
        original = gateway.send

        async def down(user, role, op, args):
            if op in ("check_inventory", "get_logistics"):
                raise HTTPException(503)
            return await original(user, role, op, args)

        with patch.object(gateway, "send", down):
            r = self.ask("A200 有货吗")
            self.assertEqual(r["tools"], ["check_inventory", "check_inventory", "get_product_detail"])
            self.assertEqual(r["mode"], "react")
            self.assertEqual(r["recovered"], ["product"])
            self.assertEqual(r["rounds"], 2)
            r = self.ask("查 ORD10002 物流，同时对比 A100 和 A200")
            self.assertEqual(r["outcome"], "partial")
            self.assertIn("LDAC", r["response"])
            self.assertNotIn("tracking", r["cards"])

    def test_missing_and_untrusted_arguments(self):
        r = self.ask("帮我申请退货")
        self.assertNotIn("confirmation", r["cards"])
        follow = self.ask("ORD10001", conv_id=r["conv_id"])
        self.assertIn("confirmation", follow["cards"])
        question = self.ask("ORD10001 退款申请到哪了")
        self.assertNotIn("confirmation", question["cards"])
        self.post("/chat", dict(message="退款", action="apply"), code=422)

    def test_manual_distribution(self):
        key = self.ask("找人工客服")["cards"]["handoff"]["case_id"]
        path = f"/cases/{key}/assign"
        self.post(path, {}, "buyer", 403)
        self.assertEqual(self.post(path, {}, "admin")["handler"], "support")
        self.post(path, {}, "admin", 404)
        self.assertIn("load", self.c.get("/ops/queues", headers=self.headers["admin"]).json())

    def test_dead_letter_replay(self):
        from fastapi import HTTPException

        from security import handoffs

        d = main.app.state.directory
        with patch.object(d.gateway, "send", AsyncMock(side_effect=HTTPException(503))):
            self.ask("人工客服")
            with d.connect() as db:
                key = db.exec_driver_sql(
                    "SELECT id FROM handoffs WHERE state='queued' ORDER BY next_try LIMIT 1"
                ).scalar()
                db.exec_driver_sql("UPDATE handoffs SET attempts=4 WHERE id=%s", (key,))
            asyncio.run(handoffs.deliver(d, key))
        path = f"/ops/handoffs/{key}/retry"
        self.post(path, {}, "buyer", 403)
        self.assertEqual(self.post(path, {}, "admin")["case_id"], key)
        self.post(path, {}, "admin", 409)

    def test_no_self_grant(self):
        for name in ["review", "admin"]:
            r = self.c.patch("/admin/users/" + name, headers=self.headers[name], json={"groups": ["risk"]})
            self.assertEqual(r.status_code, 403)

    def test_token_budget(self):
        from core.runtime import generate, request_budget

        mock = AsyncMock()
        with request_budget(1):
            with self.assertRaises(RuntimeError):
                asyncio.run(generate(Obj(messages=Obj(create=mock)), "test", model="test", max_tokens=10))
        mock.assert_not_called()

    def test_semantic_thresholds_and_llm_fallback(self):
        from core import semantic
        from core.intent_recognizer import route

        actor = Obj(namespace="routing-test")
        manager = Obj(client=None, model="test")
        encoder = Obj(rank=lambda qs: [[("logistics", 0.92), ("order", 0.89)]])
        model = AsyncMock(return_value=Obj(content=[Obj(type="text", text='["logistics"]')]))
        with (
            patch.dict(os.environ, BGE_PATH="testencoder", ENABLE_LLM="1"),
            patch.object(semantic, "local", return_value=encoder),
            patch("core.intent_recognizer.generate", model),
        ):
            r = asyncio.run(route(manager, actor, "寄的东西什么时候来", []))
            self.assertEqual(r["source"], "llm")
            self.assertEqual(model.await_count, 1)
            encoder.rank = lambda qs: [[("inventory", 0.95), ("order", 0.55)]]
            r = asyncio.run(route(manager, actor, "尚有多少可卖", []))
            self.assertEqual((r["intent"], r["source"]), ("inventory", "embedding"))
            self.assertEqual(model.await_count, 1)

    def test_invalid_plan_repaired_once(self):
        def msg(t):
            return Obj(content=[Obj(type="text", text=t)])

        llm = AsyncMock(
            side_effect=[msg('["create_return_request"]'), msg('["order","compare","logistics"]')]
        )
        with patch.dict(os.environ, ENABLE_LLM="1"), patch("agents.react.generate", llm):
            r = self.ask("ORD10002 查物流并比较 A100 和 A200")
        self.assertEqual(llm.await_count, 2)
        self.assertNotIn("confirmation", r["cards"])
        self.assertIn("tracking", r["cards"])

    def test_read_retry_limits(self):
        from fastapi import HTTPException

        gateway = main.app.state.directory.gateway
        wrapper = AsyncMock(side_effect=HTTPException(404))
        with patch.object(gateway, "send", wrapper):
            self.post("/chat", dict(message="ORD10004 订单"), code=404)
            self.assertEqual(wrapper.await_count, 1)

    def test_sensitive_approval_and_index_delta(self):
        from rag import ingest

        t = self.c.post(
            "/knowledge/upload?visibility=public&topic=warranty&answer_mode=extractive",
            headers=self.headers["admin"],
            files={"file": ("warranty.txt", "保修原文。".encode())},
        ).json()["id"]
        for _ in range(80):
            if self.c.get("/knowledge/" + t + "/chunks", headers=self.headers["admin"]).json():
                break
            time.sleep(0.1)
        action = "/knowledge/" + t + "/publish"
        self.post(action, {}, "admin", 403)
        with patch("rag.ingest.build_sparse", wraps=ingest.build_sparse) as sparse:
            self.post(action, {}, "review")
            self.assertEqual(len(sparse.call_args.args[0]), 1)
            self.assertEqual(self.ask("保修条款")["response"], "保修原文。")
        self.post("/knowledge/" + t + "/archive", {}, "review")
        self.assertIn("handoff", self.ask("保修条款")["cards"])
