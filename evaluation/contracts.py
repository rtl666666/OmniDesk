"""Portable, reviewed synthetic replays. Never serialize live request bodies or identities."""

import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from rag.policies import PII
from security.scopes import TOOL_SCOPES

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.-]{1,80}$")]
Scalar = Text | int | bool
READS = set.union(*(s for k, s in TOOL_SCOPES.items() if k != "confirm"))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Call(Strict):
    name: Key
    args: dict[Key, Scalar | list[Text]] = Field(default_factory=dict, max_length=12)
    round: int | None = Field(default=None, ge=1, le=3)
    success: bool = True

    @model_validator(mode="after")
    def validate_call(self):
        if self.name not in READS or any(isinstance(v, list) and len(v) > 10 for v in self.args.values()):
            raise ValueError("仅可标注只读工具")
        return self


class Scenario(Strict):
    context: list[Text] = Field(default_factory=list, max_length=3)
    question: Text
    intent: Key
    outcome: Literal[
        "answered", "clarify", "escalated", "awaiting_confirmation", "partial", "degraded", "feedback"
    ]
    calls: list[Call] = Field(max_length=8)
    answer: list[Text] = Field(min_length=1, max_length=10)
    forbidden: list[Text] = Field(default_factory=list, max_length=10)
    cards: dict[Key, Scalar] = Field(default_factory=dict, max_length=15)
    evidence: dict[Key, Text] = Field(default_factory=dict, max_length=5)

    @model_validator(mode="after")
    def sanitized(self):
        raw = self.model_dump_json()
        # Only the public test orders are portable to the throwaway shop.
        clean = re.sub(r"(?i)ORD1000[1236](?!\d)", "", raw)
        if (
            len(raw) > 6000
            or PII.search(re.sub(r"[0-9a-f]{64}-\d+", "", raw))
            or re.search(
                r"(?i)ORD\s*\d|bearer\s|sk-[\w-]{10,}|密码|验证码|token|[0-9a-f]{8}-[0-9a-f-]{27,}|\d{7,}",
                re.sub(r"[0-9a-f]{64}-\d+", "", clean),
            )
        ):
            raise ValueError("请使用脱敏问句和演示订单")
        return self


def fingerprint(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def snapshot(cases):
    rows = [case.model_dump(exclude_defaults=True) for case in cases]
    return dict(schema_version=1, revision=fingerprint(rows), cases=rows)


def load_snapshot(data):
    cases = [Scenario.model_validate(row) for row in data["cases"]]
    if not cases or snapshot(cases) != data:
        raise ValueError("回归集为空、版本不支持或内容摘要不匹配")
    return cases
