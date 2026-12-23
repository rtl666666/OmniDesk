"""Offline CSV/JSONL preparation, retrieval benchmark and opt-in R2R indexing."""

import argparse
import csv
import json
import os
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from pydantic import ValidationError

from rag.policies import PolicyGraph, Snapshot, evaluate
from rag.r2r import fingerprint, remote_rank


def rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        data = (
            csv.DictReader(stream)
            if path.suffix.lower() == ".csv"
            else (json.loads(s) for s in stream if s.strip())
        )
        for row in data:
            for name in ("days", "expected_days"):
                if name in row and isinstance(row[name], str):
                    row[name] = int(row[name])
            yield row


def benchmark(snapshot, remote=False):
    graph = PolicyGraph(snapshot)
    results = []
    for case in snapshot.cases:
        ids, status = remote_rank(graph, case.question) if remote else ([], "disabled")
        local = graph.candidates(case.question)
        fused = graph.candidates(case.question, ids)

        def rank(keys):
            return keys.index(case.expected_id) + 1 if case.expected_id in keys else 0

        audit = graph.audit(case)
        hint = (
            "check_reference"
            if case.expected_id not in graph.by_id
            else "check_conditions"
            if not audit["passed"]
            else "inspect_recall"
            if not rank(fused)
            else "inspect_ranking"
            if rank(fused) > 3
            else "review_reply"
            if audit["verdict"] == "days_mismatch"
            else "none"
        )
        results.append(dict(**audit, bm25=rank(local), fusion=rank(fused), remote=status, review=hint))

    def metrics(key):
        ranks = [r[key] for r in results]
        return {
            "recall_at_3": sum(0 < r <= 3 for r in ranks) / len(ranks),
            "mrr_at_10": sum(1 / r for r in ranks if r) / len(ranks),
        }

    return dict(
        bm25=metrics("bm25"),
        fusion=metrics("fusion") if remote else None,
        verified_remote_cases=sum(r["remote"] == "matched" for r in results),
        cases=results,
    )


def index(snapshot):
    """Use only explicitly mapped, isolated R2R collections. Never upload cases."""
    root = os.environ["OMNIDESK_R2R_URL"].rstrip("/")
    collection = str(UUID(json.loads(os.environ["OMNIDESK_R2R_COLLECTIONS"])[snapshot.group]))
    key = os.environ["OMNIDESK_R2R_KEY"]
    if not root.startswith("https://") or not key:
        raise ValueError("HTTPS and dedicated API key required")
    submitted = []
    for item in snapshot.chunks:
        sha = fingerprint(item)
        meta = dict(omnidesk_id=item.id, omnidesk_sha256=sha, title=item.title)
        doc_id = str(uuid5(NAMESPACE_URL, collection + ":" + sha))
        payload = {
            "id": doc_id,
            "metadata": json.dumps(meta, ensure_ascii=False),
            "collection_ids": json.dumps([collection]),
            "chunks": json.dumps([item.content], ensure_ascii=False),
        }
        response = httpx.post(
            root + "/v3/documents",
            files={k: (None, v) for k, v in payload.items()},
            headers={"X-API-Key": key},
            trust_env=False,
            timeout=20,
        )
        response.raise_for_status()
        submitted.append(doc_id)
    return {"submitted": submitted, "state": "verify_with_benchmark"}


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="cmd", required=True)
    build = commands.add_parser("prepare")
    build.add_argument("group")
    for name in ["chunks", "cases", "output"]:
        build.add_argument(name, type=Path)
    for action in ["check", "index"]:
        sub = commands.add_parser(action)
        sub.add_argument("path", type=Path)
        if action == "check":
            sub.add_argument("--remote", action="store_true")
        else:
            sub.add_argument("--submit-reviewed-chunks", action="store_true", required=True)
    args = parser.parse_args()
    if args.cmd == "prepare":
        snapshot = Snapshot(
            group=args.group, chunks=list(rows(args.chunks)), cases=list(rows(args.cases))
        )
        with args.output.open("x", encoding="utf8") as out:
            out.write(snapshot.model_dump_json(indent=2))
        return
    snapshot = Snapshot.model_validate_json(args.path.read_text(encoding="utf-8-sig"))
    result = (
        index(snapshot)
        if args.cmd == "index"
        else dict(gate=evaluate(snapshot), retrieval=benchmark(snapshot, args.remote))
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except ValidationError as exc:
        raise SystemExit([(e["loc"], e["type"]) for e in exc.errors()[:10]]) from None
    except (KeyError, ValueError, httpx.HTTPError) as exc:
        raise SystemExit("请检查输入或服务配置 " + type(exc).__name__) from None
