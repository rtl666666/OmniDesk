import json
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from api import main
from core.access import Directory
from core.database import initialize, mysql_engine
from rag.policies import PolicyGraph, Snapshot, evaluate
from rag.r2r import fingerprint, remote_rank
from tests.mysql_fixture import isolated_mysql
from tools.tool_manager import MCPToolManager


def sample():
    return json.loads(
        (Path(__file__).resolve().parents[1] / "examples/returns.json").read_text(encoding="utf8")
    )


class Evaluation(unittest.TestCase):
    def test_supported_formula_limits(self):
        from rag.policies import extract_days

        for text in [
            "退货时间3至7天",
            "退货期限7-15天",
            "7个工作日可退货",
            "预计7天后可以退款",
            "退货期限不超过7天",
            "退款约3天",
            "退货7天内仅支持换货",
            "退货超过7天不支持",
            "退货3天并可7天换货",
        ]:
            self.assertIsNone(extract_days(text), text)

    def test_conflicts_and_regression(self):
        body = sample()
        old = Snapshot.model_validate(body)
        body["cases"].pop()
        body["chunks"].append(dict(body["chunks"][0], id="duplicate"))
        report = evaluate(Snapshot.model_validate(body), old)
        self.assertEqual(report["dropped"], ["q2"])
        self.assertTrue(report["conflicts"])
        self.assertFalse(report["publishable"])

    def test_campaign_exception(self):
        body = sample()
        body["chunks"].append(
            dict(
                body["chunks"][1],
                id="festival",
                campaign="双十一",
                content="双十一耳机退货期30天",
                days=30,
            )
        )
        graph = PolicyGraph(Snapshot.model_validate(body))
        self.assertEqual(graph.resolve("耳机多久退货")[1], "clarify")
        self.assertEqual(graph.resolve("双十一耳机退货多久")[0].days, 30)
        self.assertEqual(graph.resolve("非活动耳机退货几天")[0].days, 15)
        self.assertEqual(graph.resolve("不是耳机退货几天")[1], "clarify")
        self.assertIn(["rule:festival", "OVERRIDES", "rule:headset"], list(graph.edges()))
        body["chunks"][-1]["category"] = "通用"
        other = PolicyGraph(Snapshot.model_validate(body))
        self.assertEqual(other.resolve("双十一耳机退货多久")[1], "conflict")

    def test_sparse_index(self):
        from rag.knowledge_base import bm25

        graph = PolicyGraph(Snapshot.model_validate(sample()))
        rows = {k: (v.content, {"title": v.title}) for k, v in graph.by_id.items()}
        for query in ("退款", "耳机退货", "通用退货期限", "7天"):
            self.assertEqual(graph.sparse(query), bm25(query, rows))
        self.assertIs(graph.index, graph.index)

    def test_ambiguity(self):
        graph = PolicyGraph(Snapshot.model_validate(sample()))
        self.assertEqual(graph.resolve("退货几天")[1], "clarify")
        self.assertEqual(graph.resolve("耳机退货换货几天")[1], "clarify")
        self.assertEqual(graph.audit(graph.snapshot.cases[1])["verdict"], "days_mismatch")
        self.assertTrue(any(e[1] == "OVERRIDES" for e in graph.edges()))

    def test_index_only_approved_fields(self):
        from tools.quality_lab import index

        cfg = dict(
            OMNIDESK_R2R_URL="https://example.invalid",
            OMNIDESK_R2R_KEY="dummy",
            OMNIDESK_R2R_COLLECTIONS=json.dumps({"demo_shop": str(uuid4())}),
        )
        with patch.dict(os.environ, cfg), patch("tools.quality_lab.httpx.post") as post:
            result = index(Snapshot.model_validate(sample()))
            self.assertEqual(len(result["submitted"]), 2)
            self.assertNotIn("expected_days", str(post.call_args_list))
            self.assertNotIn("question", str(post.call_args_list))

    def test_r2r_index_rejects_weak_transport(self):
        from tools.quality_lab import index

        with patch.dict(
            os.environ,
            {
                "OMNIDESK_R2R_URL": "http://localhost",
                "OMNIDESK_R2R_KEY": "x",
                "OMNIDESK_R2R_COLLECTIONS": json.dumps({"demo_shop": str(uuid4())}),
            },
        ):
            with self.assertRaises(ValueError):
                index(Snapshot.model_validate(sample()))

    def test_optional_r2r(self):
        graph = PolicyGraph(Snapshot.model_validate(sample()))
        cid = str(uuid4())
        cfg = dict(
            OMNIDESK_R2R_URL="https://example.invalid",
            OMNIDESK_R2R_KEY="dummy",
            OMNIDESK_R2R_COLLECTIONS=json.dumps({"demo_shop": cid}),
        )
        meta = dict(omnidesk_id="headset", omnidesk_sha256=fingerprint(graph.by_id["headset"]))
        hits = [
            dict(collection_ids=["other"], metadata=meta),
            dict(collection_ids=[cid], metadata=meta),
            dict(collection_ids=[cid], metadata={**meta, "omnidesk_sha256": "stale"}),
        ]
        with patch.dict(os.environ, cfg), patch("rag.r2r.httpx.post") as post:
            post.return_value.json.return_value = {"results": {"chunk_search_results": hits}}
            self.assertEqual(remote_rank(graph, "耳机退货客户姓名"), (["headset"], "matched"))
            self.assertNotIn("客户姓名", str(post.call_args))
            post.side_effect = ValueError()
            self.assertEqual(remote_rank(graph, "耳机退货"), ([], "fallback"))


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated_mysql())
        cls.enterClassContext(
            patch.dict(os.environ, OMNIDESK_ADMIN_PASSWORD="random-for-tests", OMNIDESK_AUTH_DB="absent")
        )
        engine = mysql_engine()
        cls.addClassCleanup(engine.dispose)
        initialize(engine)
        cls.enterClassContext(patch.object(main.app.state, "directory", Directory(engine), create=True))
        manager = MCPToolManager("test", model="test")
        manager.configure(Mock())
        cls.enterClassContext(patch.object(main, "_tool_manager", manager))
        cls.http = TestClient(main.app)

        def login(name):
            token = cls.http.post(
                "/auth/login", json=dict(username=name, password="random-for-tests")
            ).json()["access_token"]
            return {"Authorization": "Bearer " + token}

        cls.a = login("admin")
        for name, role, groups in [
            ("review", "admin", []),
            ("reader", "buyer", ["demo_shop"]),
            ("other", "buyer", []),
        ]:
            cls.http.post(
                "/admin/users",
                json=dict(username=name, password="random-for-tests", role=role, groups=groups),
                headers=cls.a,
            ).raise_for_status()
        cls.b = login("review")
        cls.reader = login("reader")
        cls.other = login("other")

    def test_release_and_rollback(self):
        def post(path, data, headers=None, code=200):
            r = self.http.post("/quality/" + path, json=data, headers=headers or self.a)
            self.assertEqual(r.status_code, code, r.text)
            return r.json()

        self.assertEqual(self.http.get("/quality/console").status_code, 200)
        self.assertEqual(self.http.get("/quality/sample").status_code, 401)
        body = self.http.get("/quality/sample", headers=self.a).json()
        post("drafts", body, self.reader, 403)
        first = post("drafts", body)
        rid = first["id"]
        self.assertEqual(first["report"]["passed"], 2)
        detail = self.http.get(f"/quality/versions/{rid}", headers=self.b).json()
        self.assertIsNone(detail["snapshot"]["cases"][0]["answer"])
        self.assertEqual(detail["author"], "admin")
        self.assertEqual(detail["original_report"]["results"][1]["verdict"], "days_mismatch")
        cmd = dict(reason="复核手册", generation=0)
        post(f"versions/{rid}/publish", cmd, self.a, 403)
        post(f"versions/{rid}/publish", cmd, self.b, 409)
        import asyncio

        from evaluation.quality_runs import worker

        asyncio.run(worker(main.app.state.directory.engine, once=True))
        post(f"versions/{rid}/publish", cmd, self.b)
        question = dict(question="耳机退货几天")
        post("groups/demo_shop/check", question, self.other, 403)
        self.assertEqual(post("groups/demo_shop/check", question, self.reader)["rule"]["days"], 15)

        def lookup():
            r = self.http.post("/search", json={"query": question["question"]}, headers=self.reader)
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()["results"][0]["version"]

        self.assertEqual(lookup(), rid)
        body["chunks"][1].update(days=20, content="耳机退货期限20天。")
        failed = post("drafts", body)
        cmd["generation"] = 1
        post("versions/" + failed["id"] + "/publish", cmd, self.b, 409)
        body["cases"][1]["expected_days"] = 20
        second = post("drafts", body)
        self.assertEqual(second["report"]["impacted"], ["q2"])
        path = "versions/" + second["id"]
        post(path + "/publish", cmd, self.b, 409)
        for _ in range(2):
            asyncio.run(worker(main.app.state.directory.engine, once=True))
        res = self.http.get("/quality/" + path + "/comparison", headers=self.b).json()
        self.assertEqual(res["baseline_chunks"][1]["days"], 15)
        logs = self.http.get("/traces/" + res["trace"], headers=self.b).json()["events"]
        self.assertTrue(any(e["stage"] == "qa_compare" for e in logs))
        self.assertNotIn("耳机", str(logs))
        self.assertEqual(res["report"]["regressions"], ["q2"])
        self.assertEqual(res["report"]["label_changes"], ["q2"])
        self.assertEqual(res["report"]["before"]["accuracy"], 1.0)
        self.assertEqual(res["report"]["after"]["accuracy"], 0.5)
        self.assertEqual(
            self.http.get("/quality/" + path + "/comparison", headers=self.reader).status_code, 403
        )
        post(path + "/publish", cmd, self.b, 409)
        from core.access import digest
        from tools.operations import execute

        def identity(headers):
            return main.app.state.directory.resolve(digest(headers["Authorization"][7:]))

        with self.assertRaises(PermissionError):
            execute("quality_summary", {"version_id": second["id"]}, identity(self.reader))
        summary = execute("quality_summary", {"version_id": second["id"]}, identity(self.b))
        self.assertEqual(summary["regressions"], 1)
        self.assertNotIn("耳机", str(summary))
        cmd["reviewed_run"] = first["run"]
        post(path + "/publish", cmd, self.b, 409)
        cmd["reviewed_run"] = second["run"]
        post(path + "/publish", cmd, self.b)
        self.assertEqual(lookup(), second["id"])
        post(f"versions/{rid}/rollback", cmd, self.b, 409)
        cmd["generation"] = 2
        post(f"versions/{rid}/rollback", cmd, self.b)
        self.assertEqual(lookup(), rid)
        replay = post(f"versions/{rid}/replay", dict(cases=body["cases"]))
        self.assertEqual(replay["passed"], 1)
        history = self.http.get("/quality/groups/demo_shop", headers=self.a).json()
        self.assertEqual(history["events"][0]["action"], "rollback")
        self.assertTrue(history["events"][0]["trace"])

    def test_worker_recovery(self):
        from evaluation.quality_runs import claim, finish

        body = sample()
        body["group"] = "lease_test"
        result = self.http.post("/quality/drafts", json=body, headers=self.a).json()
        engine = main.app.state.directory.engine
        job = claim(engine)
        self.assertEqual(job["id"], result["run"])
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE qa_jobs SET expires=0 WHERE id=%s", (job["id"],))
        fresh = claim(engine)
        self.assertEqual(finish(engine, job, {"old": True}), 0)
        self.assertEqual(finish(engine, fresh, None), 1)
        path = "/quality/versions/" + result["id"] + "/comparison"
        self.assertEqual(self.http.post(path, headers=self.a).json()["id"], job["id"])
        self.assertEqual(self.http.get(path, headers=self.a).json()["state"], "queued")

    def test_denied_sensitive(self):
        body = sample()
        body["cases"][0]["answer"] = "13800000000"
        response = self.http.post("/quality/drafts", headers=self.a, json=body)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("13800000000", response.text)
