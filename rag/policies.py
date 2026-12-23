"""Versioned after-sales rules. A graph edge must have an explicit source."""

import math
import re
import unicodedata
from collections import Counter, defaultdict
from functools import cached_property
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.access import Group
from rag.knowledge_base import tokenize

Key = Annotated[str, Field(pattern=r"^[\w-]{1,48}$")]
Text = Annotated[str, Field(min_length=1, max_length=1200, pattern=r"\S")]


def is_deadline(text):
    return bool(
        re.search(r"退货|换货|退款到账|发货", text)
        and re.search(r"几天|多久|期限|时限|时间|天内|多少天|\d+天", text)
    )


Topic = Literal["退货", "换货", "退款到账", "发货"]
Days = Annotated[int, Field(ge=0, le=3650, strict=True)]
NUMBER = re.compile(r"(?<![\d.])(\d{1,4})\s*天")
PII = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)|[\w.+-]+@[\w.-]+\.\w+|\d{15,}")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Chunk(Strict):
    id: Key
    title: Annotated[str, Field(min_length=1, max_length=120)]
    content: Text
    source: Annotated[str, Field(min_length=1, max_length=180)]
    topic: Topic
    category: Key = "通用"
    campaign: Key | None = None
    days: Days

    @model_validator(mode="after")
    def grounded(self):
        if (
            extract_days(self.content) != self.days
            or self.topic not in self.content
            or (self.campaign and self.campaign not in self.content)
            or (self.category != "通用" and self.category not in self.content)
        ):
            raise ValueError("请拆成单一规则，正文应含主题、适用品类和唯一的 N 天期限")
        return self


class Case(Strict):
    id: Key
    question: Text
    expected_id: Key
    expected_days: Days
    answer: Text | None = None


class Snapshot(Strict):
    group: Group
    chunks: list[Chunk] = Field(min_length=1, max_length=500)
    cases: list[Case] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_data(self):
        if any(not is_deadline(c.question) for c in self.cases):
            raise ValueError("案例必须明确询问退货、换货、发货或退款到账期限")
        for items in (self.chunks, self.cases):
            if len({v.id for v in items}) != len(items):
                raise ValueError("切片或案例 ID 重复")
        if PII.search(self.model_dump_json()):
            raise ValueError("含疑似个人信息，请先离线脱敏")
        return self


def extract_days(text):
    s = unicodedata.normalize("NFKC", text)
    matches = NUMBER.findall(s)
    if len(matches) != 1 or re.search(
        r"工作日|不超过|约|仅支持|不支持|不适用|不能|不是|不保证|不确定|预计|可能|小时|至|[~～—]|[0-9]\s*[-到]|[?？]|(?:超过|多于)\s*\d",
        s,
    ):
        return None
    return int(matches[0])


class PolicyGraph:
    """Only an explicit category rule overrides a general rule. Ambiguity fails closed."""

    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.by_id = {c.id: c for c in snapshot.chunks}
        self.slots = {}
        for c in snapshot.chunks:
            self.slots.setdefault((c.topic, c.category, c.campaign), []).append(c.id)
        self.categories = {c.category for c in snapshot.chunks if c.category != "通用"}

    def edges(self):
        for c in self.by_id.values():
            yield [f"rule:{c.id}", "APPLIES_TO", f"category:{c.category}"]
            yield [f"rule:{c.id}", "SUPPORTED_BY", f"source:{c.source}"]
            if c.campaign:
                yield [f"rule:{c.id}", "DURING", f"campaign:{c.campaign}"]
                for parent in self.slots.get((c.topic, c.category, None), []):
                    yield [f"rule:{c.id}", "OVERRIDES", f"rule:{parent}"]
            if c.category != "通用":
                for parent in self.slots.get((c.topic, "通用", c.campaign), []):
                    yield [f"rule:{c.id}", "OVERRIDES", f"rule:{parent}"]
        for case in self.snapshot.cases:
            yield [f"case:{case.id}", "TESTS", f"rule:{case.expected_id}"]

    def resolve(self, question):
        question = unicodedata.normalize("NFKC", question)
        if re.search(r"不是|不属于|除了|不含|除外|非会员|不参加", question):
            return None, "clarify"
        topics = [t for t in ("退货", "换货", "退款到账", "发货") if t in question]
        if not topics:
            return None, "out_of_scope"
        if len(topics) != 1:
            return None, "clarify"
        topic = topics[0]
        categories = [k for k in self.categories if k in question]
        if len(categories) > 1 or ("通用" in question and categories):
            return None, "clarify"
        if (
            not categories
            and "通用" not in question
            and any(t == topic and k != "通用" for t, k, _ in self.slots)
        ):
            return None, "clarify"
        category = categories[0] if categories else "通用"
        available = {p for t, k, p in self.slots if t == topic and k in ("通用", category) and p}
        promos = [p for p in available if p in question]
        if len(promos) > 1 or (promos and "非活动" in question):
            return None, "clarify"
        if available and not promos and not re.search(r"非活动|日常价|平时", question):
            return None, "clarify"
        campaign = promos[0] if promos else None
        ids = self.slots.get((topic, category, campaign), [])
        if not ids and campaign:
            special = self.slots.get((topic, category, None), [])
            promotion = self.slots.get((topic, "通用", campaign), [])
            if category != "通用" and special and promotion:
                return None, "conflict"
            ids = promotion or special
        ids = ids or self.slots.get((topic, "通用", None), [])
        if len(ids) != 1:
            return None, "conflict" if ids else "missing"
        return self.by_id[ids[0]], "matched"

    def audit(self, case):
        rule, state = self.resolve(case.question)
        passed = bool(rule and rule.id == case.expected_id and rule.days == case.expected_days)
        observed = extract_days(case.answer) if case.answer else None
        if not passed:
            verdict = state if not rule else "reference_mismatch"
        elif observed is None:
            verdict = "review" if case.answer else "unlabeled_answer"
        else:
            verdict = "days_match" if observed == rule.days else "days_mismatch"
        return dict(
            case_id=case.id,
            hit=rule.id if rule else None,
            days=rule.days if rule else None,
            passed=passed,
            verdict=verdict,
        )

    @cached_property
    def index(self):
        postings = defaultdict(dict)
        lengths = {}
        for k, rule in self.by_id.items():
            counts = Counter(tokenize(rule.title + " " + rule.content))
            lengths[k] = sum(counts.values())
            for term, freq in counts.items():
                postings[term][k] = freq
        avg = sum(lengths.values()) / len(lengths) or 1
        norm = {k: 1.5 * (0.25 + 0.75 * length / avg) for k, length in lengths.items()}
        return postings, norm, {k: i for i, k in enumerate(lengths)}

    def sparse(self, query):
        postings, norm, order = self.index
        scores = defaultdict(float)
        for t in sorted(set(tokenize(query))):
            hits = postings.get(t, {})
            idf = math.log(1 + (len(order) - len(hits) + 0.5) / (len(hits) + 0.5))
            for k, tf in hits.items():
                scores[k] += idf * tf * 2.5 / (tf + norm[k])
        return sorted(scores, key=lambda k: (-scores[k], order[k]))

    def candidates(self, query, remote=()):
        # Reciprocal rank fusion, keeping one canonical, locally vetted copy of the evidence.
        scores = {}
        for rank in (self.sparse(query), remote):
            for i, key in enumerate(dict.fromkeys(rank), 1):
                if key in self.by_id:
                    scores[key] = scores.get(key, 0) + 1 / (60 + i)
        return sorted(scores, key=scores.get, reverse=True)[:10]


def evaluate(snapshot, previous=None):
    graph = PolicyGraph(snapshot)
    old = PolicyGraph(previous) if previous else None
    results = [graph.audit(c) for c in snapshot.cases]
    conflicts = [ids for ids in graph.slots.values() if len(ids) > 1]
    tested = {r["hit"] for r in results if r["passed"]}
    uncovered = sorted(graph.by_id.keys() - tested)
    cases = {c.id: c for c in snapshot.cases}
    dropped = []
    impacted = []
    if old:
        for c in previous.cases:
            new = cases.get(c.id)
            if not new or c.question != new.question:
                dropped.append(c.id)
            before, _ = old.resolve(c.question)
            after, _ = graph.resolve(c.question)
            if (
                new
                and before == after
                and (new.expected_days, new.expected_id) != (c.expected_days, c.expected_id)
            ):
                dropped.append(c.id)
            if before != after or (
                new and (new.expected_days, new.expected_id) != (c.expected_days, c.expected_id)
            ):
                impacted.append(c.id)
    passed = sum(r["passed"] for r in results)
    return dict(
        results=results,
        passed=passed,
        total=len(results),
        conflicts=conflicts,
        uncovered=uncovered,
        dropped=dropped,
        impacted=impacted,
        publishable=passed == len(results) and not (conflicts or uncovered or dropped),
    )
