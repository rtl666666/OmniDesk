import json
import logging
import math
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from anthropic import AsyncAnthropic

from core.llm_utils import extract_text_content
from core.runtime import generate
from evaluation.contracts import Scenario, fingerprint, load_snapshot
from evaluation.trajectory import replay

logger = logging.getLogger(__name__)


# ── 数据结构 ──────────────────────────────────────────────────────────────────


@dataclass
class QualityScores:
    """LLM-as-Judge 评分结果。"""

    relevance: float  # 相关性：回答是否针对问题
    accuracy: float  # 准确性：信息是否正确
    completeness: float  # 完整性：是否完整解决问题
    helpfulness: float  # 有用性：用户是否能据此行动
    judge_failed: bool = False
    error: Optional[str] = None

    @property
    def overall(self) -> float:
        return statistics.mean([self.relevance, self.accuracy, self.completeness, self.helpfulness])


class LLMJudge:
    """
    用 LLM 评判 Agent 响应质量。

    为什么用 LLM 而不是人工？
    - 可规模化：数千条测试用例自动评测
    - 可重复：相同输入得到稳定评分
    - 多维度：同时评估相关性、准确性等多个维度

    注意：LLM Judge 本身也有偏差，建议定期用人工标注校准。
    """

    JUDGE_PROMPT = """你是一个客服质量评估专家。请对以下客服响应进行评分。

用户问题: {question}
Agent 响应: {response}
{context_section}

请从以下四个维度评分（0.0-1.0），返回 JSON：
- relevance: 响应是否直接针对用户问题（0=完全无关，1=完全相关）
- accuracy: 信息是否准确无误（0=明显错误，1=完全正确）
- completeness: 是否完整解决了用户需求（0=完全没解决，1=完全解决）
- helpfulness: 用户能否据此采取行动（0=毫无帮助，1=非常有帮助）

只返回 JSON，例如: {{"relevance": 0.9, "accuracy": 0.8, "completeness": 0.7, "helpfulness": 0.85}}"""

    def __init__(self, client: AsyncAnthropic, model: str):
        self._client = client
        self._model = model

    async def judge(
        self,
        question: str,
        response: str,
        context: Optional[str] = None,
    ) -> QualityScores:
        ctx_section = f"背景信息: {context}" if context else ""
        prompt = self.JUDGE_PROMPT.format(
            question=question,
            response=response,
            context_section=ctx_section,
        )
        prompt = self._clean_text(prompt)
        try:
            resp = await generate(
                self._client,
                "evaluation",
                model=self._model,
                max_tokens=256,
                temperature=0.0,
                messages=[{"role": "user", "content": prompt}],
            )
            raw = extract_text_content(resp.content)
            s, e = raw.find("{"), raw.rfind("}") + 1
            data = json.loads(raw[s:e])
            return QualityScores(
                relevance=float(data.get("relevance", 0.5)),
                accuracy=float(data.get("accuracy", 0.5)),
                completeness=float(data.get("completeness", 0.5)),
                helpfulness=float(data.get("helpfulness", 0.5)),
            )
        except Exception as ex:
            logger.warning(f"LLM Judge 失败: {type(ex).__name__}")
            return QualityScores(
                0.5,
                0.5,
                0.5,
                0.5,
                judge_failed=True,
                error=str(ex),
            )

    @staticmethod
    def _clean_text(value: Any) -> str:
        """移除 Unicode 代理字符，避免 LLM 请求编码失败。"""
        if value is None:
            return ""
        if not isinstance(value, str):
            value = str(value)
        return value.encode("utf-8", errors="ignore").decode("utf-8")


ROOT = Path(__file__).resolve().parents[1] / "examples"


def dataset(name):
    return json.loads((ROOT / name).read_text(encoding="utf8"))


def score_evidence(docs, expected):
    if not expected:
        raise ValueError("缺少证据标注")
    ranks = {}
    for i, doc in enumerate(docs[:10], 1):
        key = doc["id"]
        if key in expected and expected[key] in doc["content"]:
            ranks.setdefault(key, i)
    dcg = sum(1 / math.log2(r + 1) for r in ranks.values() if r <= 5)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(5, len(expected))))
    first = min(ranks.values(), default=0)
    hits = sum(r <= 3 for r in ranks.values())
    return dict(
        rank=first,
        recall_at_3=hits / len(expected),
        precision_at_3=hits / 3,
        mrr_at_10=1 / first if first else 0,
        ndcg_at_5=dcg / ideal,
        missing_at_3=[k for k in expected if ranks.get(k, 11) > 3],
        top=[d["id"] for d in docs[:3]],
    )


def seed_retrieval_fixture(kb, fixture):
    """Add competing chunks for the same model to the disposable shop only."""
    from rag.ingest import chunk

    with kb.engine.begin() as db:
        for item in fixture:
            title, model = item["title"], item["model"]
            chunks = [
                chunk(title, model, "1", "public", text, page) for page, text in enumerate(item["pages"], 1)
            ]
            db.exec_driver_sql(
                """INSERT INTO shop_docs(id,title,model,visibility,stage,version,chunks,updated)
                   VALUES(%s,%s,%s,'public','published','1',%s,0)""",
                (fingerprint(item), title, model, json.dumps(chunks)),
            )
        db.exec_driver_sql("UPDATE shop_index_state SET revision=revision+1 WHERE id=1")
    kb.refresh()
    kb.sync_dense()


def retrieval(kb, actor):
    output = {}
    for mode in ["sparse", "dense", "single", "hybrid"]:
        if mode == "dense" and kb.dense is None:
            continue
        rows = []
        negatives = []
        for item in dataset("retrieval.json"):
            q = item["question"]
            docs = kb.search(q, 10, actor, mode)
            if item.get("expect_empty"):
                negatives.append(dict(question=q, passed=not docs, top=[d["id"] for d in docs[:3]]))
            else:
                rows.append(dict(question=q, **score_evidence(docs, item["evidence"])))
        output[mode] = dict(
            rows=rows,
            negatives=negatives,
            empty_accuracy=statistics.mean(x["passed"] for x in negatives),
            ranks=[r["rank"] for r in rows],
            **{
                key: statistics.mean(r[key] for r in rows)
                for key in ("recall_at_3", "precision_at_3", "mrr_at_10", "ndcg_at_5")
            },
        )
    return output


def scenarios(extra=None):
    cases = [Scenario.model_validate(row) for row in dataset("shop_cases.json")]
    paths = sorted((ROOT / "regressions").glob("*.json"))
    if extra:
        paths.append(extra)
    unique = {fingerprint(case.model_dump()): case for case in cases}
    for path in paths:
        for case in load_snapshot(json.loads(path.read_text(encoding="utf8"))):
            unique[fingerprint(case.model_dump())] = case
    return unique


def gate(report, baseline=None):
    failures = [r["case_id"] for r in report["chat"]["rows"] if not r["passed"]]
    hybrid = report["retrieval"]["hybrid"]
    if hybrid["recall_at_3"] < 1:
        failures.append("hybrid.recall_at_3")
    if hybrid.get("empty_accuracy", 1) < 1:
        failures.append("hybrid.empty_accuracy")
    if baseline:
        previous = {r["case_id"]: r for r in baseline["chat"]["rows"]}
        current = {r["case_id"]: r for r in report["chat"]["rows"]}
        failures.extend("removed:" + k for k in previous.keys() - current.keys())
        if baseline["retrieval_revision"] != report["retrieval_revision"]:
            failures.append("retrieval dataset changed")
        for key in ("mrr_at_10", "ndcg_at_5"):
            if hybrid[key] + 0.02 < baseline["retrieval"]["hybrid"][key]:
                failures.append("hybrid." + key)
    return failures


def benchmark(extra=None):
    """Fixed synthetic customer, no changes to existing account or commerce data."""
    import os
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from PIL import ImageEnhance

    from api.main import app
    from commerce.seed import BASE, picture
    from core.access import digest
    from multimodal.media import png
    from tests.mysql_fixture import isolated_mysql

    with (
        isolated_mysql(),
        # Replays share a fixture account and may exceed the live per-minute quota.
        patch("security.guards.window.admit", return_value=True),
        patch.dict(
            os.environ,
            ENABLE_LLM="0",
            OTEL_EXPORTER_OTLP_ENDPOINT="",
            INDEX_PATH=":memory:",
            SHOP_DEMO_PASSWORD="demo-only-tests",
            SHOP_BUYER_PASSWORD="demo-only-tests",
            OMNIDESK_ADMIN_PASSWORD="admin-only-tests",
            SHOP_URL="",
            REDIS_URL="",
            CHROMA_HOST="",
            SHOP_REDIS="",
            SHOP_SCALE="small",
            VISION_URL="",
        ),
        TestClient(app) as c,
    ):
        token = c.post("/auth/login", json=dict(username="buyer", password="demo-only-tests")).json()[
            "access_token"
        ]
        headers = {"Authorization": "Bearer " + token}
        actor = app.state.directory.resolve(digest(token))
        cases = scenarios(extra)
        rows = [
            dict(case_id=key, **replay(c, headers, actor.directory.engine, case))
            for key, case in cases.items()
        ]
        fixture = dataset("retrieval_docs.json")
        seed_retrieval_fixture(app.state.kb, fixture)
        report = dict(
            retrieval=retrieval(app.state.kb, actor),
            retrieval_revision=fingerprint([fixture, dataset("retrieval.json")]),
            chat_revision=fingerprint(list(cases)),
        )

        def f1(label):
            true = sum(r["intent"] == r["predicted"] == label for r in rows)
            return 2 * true / sum(int(r["intent"] == label) + int(r["predicted"] == label) for r in rows)

        report["chat"] = dict(
            total=len(rows),
            citation_cases=sum(r["evidence_ok"] is not None for r in rows),
            pass_rate=statistics.mean(r["passed"] for r in rows),
            trajectory_accuracy=statistics.mean(r["trajectory_ok"] for r in rows),
            citation_accuracy=statistics.mean(r["evidence_ok"] for r in rows if r["evidence_ok"] is not None),
            single_round=statistics.mean(r["rounds"] == 1 for r in rows),
            llm_rate=statistics.mean(r["llm_calls"] > 0 for r in rows),
            intent_accuracy=statistics.mean(r["intent"] == r["predicted"] for r in rows),
            macro_f1=statistics.mean(map(f1, {r[k] for r in rows for k in ("intent", "predicted")})),
            tools_exact=statistics.mean(r["tools_match"] for r in rows),
            answer_contains_expected=statistics.mean(r["answer_contains_expected"] for r in rows),
            p95_ms=sorted(r["latency_ms"] for r in rows)[math.ceil(0.95 * len(rows)) - 1],
            rows=rows,
        )
        images = []
        for model, *_ in BASE:
            im = ImageEnhance.Brightness(picture(model)).enhance(0.92)
            raw = png(im.resize((300, 233)))
            photo = c.post("/images", files={"file": ("query.png", raw)}, headers=headers).json()
            matches = actor.directory.media.match(actor, photo["image_id"])
            images.append([model, [x["model"] for x in matches["candidates"]]])
        report["image"] = dict(
            method=matches["method"],
            recall_at_1=statistics.mean(m == a[0] for m, a in images),
            recall_at_3=statistics.mean(m in a for m, a in images),
            rankings=images,
        )
        return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--models", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--cases", type=Path, help="additional approved snapshot")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--gate", action="store_true")
    args = parser.parse_args()
    if args.models:
        from tools.local_models import configure

        configure()
    report = benchmark(args.cases)
    report["failures"] = gate(
        report, json.loads(args.baseline.read_text(encoding="utf8")) if args.baseline else None
    )
    data = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(exist_ok=True, parents=True)
        args.output.write_text(data + "\n", encoding="utf8")
    else:
        print(data)
    if args.gate and report["failures"]:
        raise SystemExit("Regression: " + ", ".join(report["failures"]))
