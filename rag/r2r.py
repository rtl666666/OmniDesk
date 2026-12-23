"""Optional read-only R2R v3 ranker. Send only local taxonomy terms."""

import hashlib
import json
import os
from uuid import UUID

import httpx

from core.runtime import event, span


def fingerprint(chunk):
    return hashlib.sha256(chunk.model_dump_json(exclude_none=True).encode()).hexdigest()


def remote_rank(graph, question):
    base = os.getenv("OMNIDESK_R2R_URL", "").rstrip("/")
    if not base:
        return [], "disabled"
    try:
        collection = str(UUID(json.loads(os.environ["OMNIDESK_R2R_COLLECTIONS"])[graph.snapshot.group]))
        key = os.environ["OMNIDESK_R2R_KEY"]
        if not key or not base.startswith("https://"):
            raise ValueError()
        terms = {k for c in graph.by_id.values() for k in (c.category, c.topic) if k in question}
        if not terms:
            return [], "no_terms"
        settings = {
            "use_semantic_search": True,
            "use_hybrid_search": True,
            "use_fulltext_search": True,
            "limit": 20,
            "filters": {"collection_ids": {"$overlap": [collection]}},
            "graph_settings": {"enabled": False},
        }
        with span("policy_r2r"):
            response = httpx.post(
                base + "/v3/retrieval/search",
                json={"query": " ".join(sorted(terms)), "search_settings": settings},
                headers={"X-API-Key": key},
                timeout=3,
                trust_env=False,
            )
            response.raise_for_status()
            hits = response.json()["results"]["chunk_search_results"]
            ids = []
            for hit in hits[:20]:
                meta = hit.get("metadata") or {}
                item = graph.by_id.get(meta.get("omnidesk_id"))
                if (
                    item
                    and isinstance(hit["collection_ids"], list)
                    and collection in hit["collection_ids"]
                    and meta.get("omnidesk_sha256") == fingerprint(item)
                ):
                    ids.append(item.id)
            return ids, "matched" if ids else "no_verified_hits"
    except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError) as exc:
        event("policy_r2r_fallback", error=type(exc).__name__)
        return [], "fallback"
