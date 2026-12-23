"""Paired holdout comparison. Remote inference is disabled unless requested."""

import argparse
import asyncio
import json
import math
import os
import time
from collections import Counter
from pathlib import Path
from statistics import mean
from types import SimpleNamespace

from core import semantic
from core.intent_recognizer import cache, route
from core.runtime import request_budget
from evaluation.baseline import baseline


async def compare(use_models=False, enable_llm=False):
    if use_models:
        from tools.local_models import configure

        configure()
        await asyncio.to_thread(semantic.local().rank, ["预热"])
    else:
        os.environ.pop("BGE_PATH", None)
    os.environ["ENABLE_LLM"] = "1" if enable_llm else "0"
    manager = None
    if enable_llm:
        from tools.tool_manager import MCPToolManager

        manager = MCPToolManager(
            os.environ["ANTHROPIC_API_KEY"], os.getenv("ANTHROPIC_BASE_URL"), os.environ["ANTHROPIC_MODEL"]
        )
    cases = semantic.dataset("holdout")
    assert not {q for q, _ in cases}.intersection(
        {q for q, _ in semantic.dataset("dev")} | {t for items in semantic.SAMPLES.values() for t in items}
    )
    actor = SimpleNamespace(namespace="holdout")
    result = {"size": len(cases), "semantic": use_models, "remote_enabled": enable_llm}
    try:
        for method in ["baseline", "rules", "tiered"]:
            cache.clear()
            rows = []
            for q, label in cases:
                start = time.perf_counter()
                with request_budget(8192) as budget:
                    if method == "baseline":
                        out = baseline(q)
                    elif method == "rules":
                        from core.intent_recognizer import recognize

                        out = recognize(q)
                    else:
                        out = await route(manager, actor, q, [])
                rows.append(
                    dict(
                        query=q,
                        gold=label,
                        prediction=out["intent"],
                        source=out.get("source", "legacy"),
                        ms=round(1000 * (time.perf_counter() - start), 3),
                        llm=budget["calls"],
                    )
                )
            labels = set(x["gold"] for x in rows) | set(x["prediction"] for x in rows)

            def f1(i):
                return (
                    2
                    * sum(x["gold"] == i == x["prediction"] for x in rows)
                    / sum((x["gold"] == i) + (x["prediction"] == i) for x in rows)
                )

            result[method] = dict(
                accuracy=mean(x["gold"] == x["prediction"] for x in rows),
                macro_f1=mean(map(f1, labels)),
                p95_ms=sorted(x["ms"] for x in rows)[math.ceil(0.95 * len(rows)) - 1],
                llm_rate=mean(x["llm"] > 0 for x in rows),
                sources=Counter(x["source"] for x in rows),
                cases=rows,
            )
    finally:
        if manager:
            await manager.client.close()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", action="store_true")
    parser.add_argument("--llm", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(compare(args.models, args.llm))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    for method in ["baseline", "rules", "tiered"]:
        print(method, {k: v for k, v in result[method].items() if k != "cases"})
