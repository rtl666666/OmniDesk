import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from api.main import app
from evaluation.contracts import Scenario, load_snapshot, snapshot
from evaluation.evaluator import dataset, gate, score_evidence
from evaluation.trajectory import assignment, grade, replay
from tests import test_operations


class Scoring(unittest.TestCase):
    def test_parallel_reads_and_dependencies(self):
        case = Scenario.model_validate(dataset("shop_cases.json")[2])
        import hashlib

        args = {"order_id": "sha256:" + hashlib.sha256(b"ORD10002").hexdigest()}
        tools = [dict(name=c.name, args=args, round=1, success=True) for c in reversed(case.calls)]
        self.assertTrue(assignment(case.calls, tools))
        self.assertFalse(assignment(case.calls, [tools[0]] * 2))
        for change in [dict(args={"order_id": "wrong"}), dict(round=2), dict(success=False)]:
            self.assertFalse(assignment(case.calls, [tools[0], dict(tools[1], **change)]))

    def test_evidence_and_effects(self):
        item = Scenario(
            question="测试",
            intent="technical",
            outcome="answered",
            answer=["支持"],
            forbidden=["不支持"],
            evidence={"manual-1": "原文"},
            calls=[{"name": "knowledge_search"}],
        )
        result = dict(
            intent=item.intent,
            outcome=item.outcome,
            response="不支持",
            tools=["knowledge_search"],
            sources=[dict(id="manual-1", content="原文")],
        )
        events = [
            dict(stage="conversation", status="ok"),
            dict(stage="tool", name="knowledge_search", success=True, hits=["manual-2"]),
        ]
        row = grade(item, result, events, [0, 0, 1, 0])
        self.assertEqual(set(row["failures"]), {"answer", "evidence", "side_effects"})
        events[1]["hits"] = ["manual-1"]
        result["response"] = "支持"
        self.assertTrue(grade(item, result, events, [0] * 4)["passed"])

    def test_rank_and_content(self):
        docs = [dict(id=k, model="A100", content=v) for k, v in [("x", "续航"), ("y", "蓝牙"), ("z", "错误")]]
        row = score_evidence(docs, {"y": "蓝牙", "z": "音量"})
        self.assertEqual(row["recall_at_3"], 0.5)
        self.assertEqual(row["mrr_at_10"], 0.5)
        self.assertEqual(row["missing_at_3"], ["z"])
        self.assertEqual(score_evidence([], {"y": "蓝牙"})["ndcg_at_5"], 0)

    def test_gate(self):
        old = dict(
            chat=dict(rows=[dict(case_id="a", passed=True)]),
            retrieval_revision="1",
            retrieval=dict(hybrid=dict(recall_at_3=1, mrr_at_10=1, ndcg_at_5=1)),
        )
        new = dict(
            old,
            chat=dict(rows=[dict(case_id="b", passed=False)]),
            retrieval=dict(hybrid=dict(recall_at_3=0.5, mrr_at_10=0.8, ndcg_at_5=1)),
        )
        self.assertEqual(set(gate(new, old)), {"b", "removed:a", "hybrid.recall_at_3", "hybrid.mrr_at_10"})

    def test_snapshot(self):
        case = Scenario.model_validate(dataset("shop_cases.json")[0])
        doc = snapshot([case])
        self.assertEqual(load_snapshot(doc), [case])
        doc["cases"][0]["answer"] = ["改过"]
        with self.assertRaises(ValueError):
            load_snapshot(doc)
        for change in [
            dict(question="ORD55555"),
            dict(answer=["13800000000"]),
            dict(calls=[{"name": "create_ticket"}]),
        ]:
            with self.assertRaises(ValidationError):
                Scenario.model_validate(dict(case.model_dump(), **change))


class Review(unittest.TestCase):
    setUpClass = classmethod(test_operations.Shop.setUpClass.__func__)
    post = test_operations.Shop.post
    ask = test_operations.Shop.ask

    def test_feedback_to_replay(self):
        req = self.ask("你好呀")["request_id"]
        url = "/eval/cases"
        path = url + "/" + req
        body = dict(action="approve", scenario=dataset("shop_cases.json")[7])
        self.post(path, body, "admin", 404)
        self.post("/feedback/" + req, dict(helpful=False))
        for role in ("buyer", "support"):
            for endpoint in (url, url + "/export"):
                self.assertEqual(self.c.get(endpoint, headers=self.headers[role]).status_code, 403)
            self.post(path, body, role, 403)
        admin = self.headers["admin"]
        pending = self.c.get(url, headers=admin)
        self.assertIn(req, pending.text)
        self.assertNotIn("你好呀", pending.text)
        self.post(
            path,
            dict(action="approve", scenario=dict(body["scenario"], question="alice@example.org")),
            "admin",
            422,
        )
        self.post(path, body, "admin")
        self.post(path, dict(action="reject"), "review", 409)
        self.assertNotIn(req, self.c.get(url, headers=admin).text)
        export = self.c.get(url + "/export", headers=admin)
        self.assertNotIn(req, export.text)
        self.assertNotIn("admin", export.text)
        case = load_snapshot(export.json())[0]
        self.assertTrue(replay(self.c, self.headers["buyer"], app.state.directory.engine, case)["passed"])

    def test_outage_and_rejection(self):
        with patch.object(app.state.directory.gateway, "send", AsyncMock(side_effect=HTTPException(503))):
            req = self.ask("查 ORD10001")["request_id"]
        url = "/eval/cases"
        admin = self.headers["admin"]
        pending = self.c.get(url, headers=admin).json()["items"]
        self.assertTrue(any(x["request_id"] == req and x["trigger_reason"] == "degraded" for x in pending))
        self.post(url + "/" + req, dict(action="reject"), "admin")
        self.assertIn(req, self.c.get(url + "?state=rejected", headers=admin).text)
        self.assertNotIn(req, self.c.get(url + "/export", headers=admin).text)
