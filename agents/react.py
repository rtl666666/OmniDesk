"""Bounded action/observation cycles. Only server-built read actions enter the planner."""

import asyncio
import json
import os

from fastapi import HTTPException

from core.llm_utils import extract_text_content
from core.runtime import event, generate


class ActionLoop:
    def __init__(self, manager, mode):
        self.manager = manager
        self.mode = mode
        self.rounds = 0
        self.trace = []
        self.used = set()
        self.calls = 0
        self.errors = {}
        self.recovery = True
        self.force_planner = False
        self.objectives = []
        self.recovered = set()

    async def choose(self, available):
        # Only action names, dependencies and outcomes leave this process.
        if (
            not self.force_planner
            and (self.mode != "react" or len(available) < 2)
            or os.getenv("ENABLE_LLM") != "1"
            or self.rounds >= 3
        ):
            return available
        for attempt in range(2):
            try:
                result = await generate(
                    self.manager.client,
                    "react_select",
                    model=self.manager.model,
                    max_tokens=120,
                    temperature=0,
                    system="选择本轮可并行执行的必要只读操作。只输出动作名称 JSON 数组，不填参数，不能跳过未完成的任务。",
                    messages=[
                        dict(
                            role="user",
                            content=json.dumps(
                                dict(
                                    goals=self.objectives,
                                    available=available,
                                    observations=self.trace,
                                    invalid_previous=bool(attempt),
                                )
                            ),
                        )
                    ],
                )
                labels = json.loads(extract_text_content(result.content))
                if (
                    isinstance(labels, list)
                    and labels
                    and all(isinstance(a, str) and a in available for a in labels)
                    and len(labels) == len(set(labels))
                ):
                    return labels
            except (ValueError, TypeError):
                pass
            except Exception:
                break
        event("react_plan_fallback")
        return available

    async def run(self, plan, observe):
        """plan returns a fresh frontier based on successful observations."""
        while self.rounds < 3:
            frontier = plan()
            if not frontier:
                return
            self.rounds += 1
            keys = await self.choose(list(frontier))
            results = await asyncio.gather(*(frontier[k]() for k in keys), return_exceptions=True)
            for k, value in zip(keys, results):
                if isinstance(value, BaseException):
                    if not isinstance(value, HTTPException) or value.status_code not in (502, 503, 504):
                        raise value
                    self.errors[k] = value.status_code
                    status = "unavailable"
                else:
                    status = observe(k, value)
                self.trace.append(dict(round=self.rounds, action=k, status=status))
                event("react_observation", **self.trace[-1])
            if self.errors or any(x["status"] == "empty" for x in self.trace):
                self.mode = "react"
        if plan():
            self.errors["budget"] = 429

    def charge(self, tool, args, retry=False):
        key = (tool, json.dumps(args, sort_keys=True))
        if self.calls >= 8 or key in self.used and not retry:
            raise HTTPException(503, "调用预算已用完，请补充信息")
        self.used.add(key)
        self.calls += 1
