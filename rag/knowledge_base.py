"""Group-filtered Chroma dense retrieval and BM25 with reciprocal rank fusion."""

import hashlib
import logging
import math
import os
import re
from collections import Counter, defaultdict

import chromadb
import httpx
from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

from core.runtime import event, span

logger = logging.getLogger(__name__)


class Encoder:
    def __init__(self):
        if os.getenv("BGE_PATH"):
            from multimodal.models import embed

            self.local = embed
            self.model = "bge:" + os.environ["BGE_PATH"]
            return
        self.endpoint = os.getenv("OMNIDESK_EMBED_URL")
        self.model = (
            os.getenv("OMNIDESK_EMBED_MODEL", "BAAI/bge-m3") if self.endpoint else "all-MiniLM-L6-v2"
        )
        self.local = None if self.endpoint else DefaultEmbeddingFunction()

    def __call__(self, texts):
        with span("embedding", model=self.model, size=len(texts)):
            if self.local is not None:
                vectors = self.local(texts)
            else:
                key = os.getenv("OMNIDESK_EMBED_KEY")
                response = httpx.post(
                    self.endpoint,
                    timeout=8,
                    headers={"Authorization": "Bearer " + key} if key else {},
                    json={"model": self.model, "input": texts},
                )
                response.raise_for_status()
                rows = sorted(response.json()["data"], key=lambda d: d["index"])
                if [r["index"] for r in rows] != list(range(len(texts))):
                    raise ValueError("向量批次不完整")
                vectors = [row["embedding"] for row in rows]
            return [list(map(float, v)) for v in vectors]


def tokenize(text):
    result = []
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9_-]+", text.lower()):
        if word[0].isascii():
            result.append(word)
        else:
            result.extend(word)
            result.extend(word[i : i + 2] for i in range(len(word) - 1))
    return result


def bm25(query, rows):
    terms = set(tokenize(query))
    corpus = {key: Counter(tokenize(m["title"] + " " + doc)) for key, (doc, m) in rows.items()}
    n = len(corpus)
    avg = sum(sum(c.values()) for c in corpus.values()) / max(n, 1) or 1
    df = Counter(t for c in corpus.values() for t in terms.intersection(c))
    scores = {}
    for key, c in corpus.items():
        norm = 1.5 * (0.25 + 0.75 * sum(c.values()) / avg)
        scores[key] = sum(
            math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) * c[t] * 2.5 / (c[t] + norm)
            for t in terms.intersection(c)
        )
    return sorted((k for k in scores if scores[k]), key=scores.get, reverse=True)


class KnowledgeBase:
    @staticmethod
    def _chunk_text(text, chunk_size=480):
        chunks = []
        heading = current = ""
        for part in re.split(r"(?<=[。！？])|\n+", text):
            part = part.strip()
            if not part:
                continue
            if part.startswith("#") or len(current) + len(part) + 1 > chunk_size:
                if current:
                    chunks.append(current)
                current = ""
            if part.startswith("#"):
                heading = part[:100]
                current = heading
                part = part[len(heading) :]
            while part:
                if not current and heading:
                    current = heading
                room = chunk_size - len(current) - 1
                current = (current + "\n" + part[:room]).strip()
                part = part[room:]
                if part:
                    chunks.append(current)
                    current = ""
        if current:
            chunks.append(current)
        return chunks

    def __init__(self, engine):
        import threading

        self.engine = engine
        self.lock = threading.Lock()
        self.snapshot = None
        self.dense = None
        self.encoder = None
        if os.getenv("CHROMA_HOST") or os.getenv("LOCAL_CHROMA") == "1":
            try:
                self.encoder = Encoder()
                client = (
                    chromadb.EphemeralClient()
                    if os.getenv("INDEX_PATH") == ":memory:"
                    else chromadb.HttpClient(host=os.environ["CHROMA_HOST"], port=8000)
                    if os.getenv("CHROMA_HOST")
                    else chromadb.PersistentClient(path=os.getenv("INDEX_PATH", "data/shop-index"))
                )
                self.dense = client.get_or_create_collection(
                    name="shop_v2_" + hashlib.sha256(self.encoder.model.encode()).hexdigest()[:12],
                    metadata={"hnsw:space": "cosine"},
                    embedding_function=None,
                )
            except Exception:
                self.dense = None
                event("dense_startup_fallback")
        with engine.begin() as db:
            db.exec_driver_sql("""CREATE TABLE IF NOT EXISTS shop_docs(
             id char(64) primary key, title varchar(180),model varchar(16), visibility varchar(16),
             stage varchar(32),version varchar(48), raw_file mediumblob,chunks longtext,embedding longtext,
             error varchar(180),updated double, expires double, lease varchar(36),index(stage,updated))
             DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin""")
            # Only constant identifiers are used for this additive upgrade.
            columns = {r[0] for r in db.exec_driver_sql("SHOW COLUMNS FROM shop_docs")}
            for field, default in [
                ("answer_mode", "generative"),
                ("access_group", ""),
                ("topic", ""),
                ("author", ""),
            ]:
                if field not in columns:
                    db.exec_driver_sql(
                        f"ALTER TABLE shop_docs ADD COLUMN {field} VARCHAR(48) NOT NULL DEFAULT '{default}'"
                    )
            db.exec_driver_sql(
                "CREATE TABLE IF NOT EXISTS shop_index_state(id int primary key,revision bigint)"
            )
            db.exec_driver_sql("INSERT IGNORE INTO shop_index_state VALUES(1,0)")
            db.exec_driver_sql(
                "CREATE TABLE IF NOT EXISTS doc_audit(seq bigint AUTO_INCREMENT primary key,doc_id char(64),reviewer varchar(48),action varchar(32),created double)"
            )
            db.exec_driver_sql(
                "UPDATE shop_docs SET author='system' WHERE author='' AND updated<0 AND version='demo-v1'"
            )
        self.dense_revision = -1
        self.dense_ids = None
        from rag.ingest import examples

        examples(engine)

    def revision(self):
        with self.engine.connect() as db:
            return db.exec_driver_sql("SELECT revision FROM shop_index_state WHERE id=1").scalar_one()

    def refresh(self):
        """Copy-on-write postings. No embedding or chunk decoding on the search path."""
        import json

        from rag.ingest import build_sparse

        with self.lock:
            generation = self.revision()
            if self.snapshot and generation == self.snapshot[0]:
                return
            _, old, (post, lens) = self.snapshot or (-1, {}, ({}, {}))
            known = {k.split("-")[0] for k in old}
            added = {}
            with self.engine.connect() as db:
                active = {
                    r[0] for r in db.exec_driver_sql("SELECT id FROM shop_docs WHERE stage='published'")
                }
                for key in sorted(active - known):
                    raw = db.exec_driver_sql(
                        "SELECT chunks FROM shop_docs WHERE id=%s AND stage='published'", (key,)
                    ).scalar()
                    if not raw:
                        continue
                    for i, c in enumerate(json.loads(raw)):
                        cid = f"{key}-{i}"
                        c.pop("image", None)
                        added[cid] = dict(c, id=cid, chunk=i)
            removed = {k for k in old if k.split("-")[0] not in active}
            docs = {k: v for k, v in old.items() if k not in removed}
            docs.update(added)
            new_post, new_lens = build_sparse(added)
            updated = post.copy()
            affected = set(new_post)
            for k in removed:
                affected.update(tokenize(old[k]["title"] + " " + old[k]["content"]))
            for term in affected:
                items = {k: n for k, n in post.get(term, {}).items() if k not in removed}
                items.update(new_post.get(term, {}))
                if items:
                    updated[term] = items
                else:
                    updated.pop(term, None)
            lengths = {k: v for k, v in lens.items() if k not in removed}
            lengths.update(new_lens)
            if generation == self.revision():
                self.snapshot = (generation, docs, (updated, lengths))
                event("index_refresh", added=len(added), removed=len(removed), generation=generation)

    def sync_dense(self):
        if self.dense is None or not self.snapshot:
            return
        generation, docs, _ = self.snapshot
        if self.dense_revision == generation:
            return
        try:
            if self.dense_ids is None:
                self.dense_ids = set(self.dense.get(include=[])["ids"])
            missing = [
                k
                for k, c in docs.items()
                if k not in self.dense_ids
                and c.get("answer_mode", "generative") == "generative"
                and (not os.getenv("OMNIDESK_EMBED_URL") or c["visibility"] == "public")
            ]
            for start in range(0, len(missing), 32):
                batch = missing[start : start + 32]
                self.dense.upsert(
                    ids=batch,
                    metadatas=[{"cid": k} for k in batch],
                    embeddings=self.encoder([docs[k]["title"] + " " + docs[k]["content"] for k in batch]),
                )
                self.dense_ids.update(batch)
            self.dense_revision = generation
        except Exception:
            event("embedding_fallback")

    async def worker(self):
        import asyncio

        while True:
            await asyncio.sleep(2)
            try:
                await asyncio.to_thread(self.refresh)
                await asyncio.to_thread(self.sync_dense)
            except Exception as e:
                event("index_fallback", error=type(e).__name__)

    def index(self):
        snapshot = self.snapshot
        if snapshot and snapshot[0] == self.revision():
            return snapshot[1:]
        # A different API replica may already have withdrawn the old policy.
        return {}, ({}, {})

    def search(self, query, top_k, actor, mode="hybrid", topic=""):
        import time

        from rag.ingest import expand, rank_sparse
        from security.guards import can_read

        actor.check()
        docs, inverted = self.index()
        models = set(re.findall(r"(?<![A-Z0-9])[A-Z]\d{3,5}(?![A-Z0-9])", query.upper()))
        allowed = {
            k
            for k, c in docs.items()
            if (not c["model"] or not models or c["model"] in models)
            and (not c.get("expires") or c["expires"] > time.time())
            and can_read(actor, c["visibility"], c.get("access_group", ""))
            and c.get("answer_mode", "generative") == ("extractive" if topic else "generative")
            and c.get("topic", "") == topic
        }
        if topic:
            candidates = [docs[k] for k in allowed if not docs[k]["model"] or docs[k]["model"] in models]
            specific = [c for c in candidates if c["model"]]
            hits = specific or candidates
            if topic == "other":
                hits = [c for c in hits if os.path.splitext(c["title"])[0] in query]
            actor.check()
            if not self.snapshot or self.snapshot[1] is not docs or self.snapshot[0] != self.revision():
                return []
            if len(hits) != 1:
                return []
            return [dict({k: v for k, v in hits[0].items() if k not in ("visual", "image")}, score=1.0)]
        scores = defaultdict(float)
        for q in expand(query) if mode == "hybrid" else [query]:
            rankings = []
            if mode != "dense":
                rankings.append(rank_sparse(q, allowed, inverted))
            if self.dense is not None and mode != "sparse" and allowed:
                try:
                    result = self.dense.query(
                        query_embeddings=self.encoder([q]),
                        n_results=min(20, len(allowed)),
                        where={"cid": {"$in": list(allowed)}},
                        include=["distances"],
                    )
                    if set(result["ids"][0]) - allowed:
                        from monitor.telemetry import policy_violations

                        policy_violations.inc()
                        raise ValueError("unexpected retrieval scope")
                    rankings.append(result["ids"][0])
                except Exception:
                    event("dense_fallback")
            if os.getenv("CLIP_PATH") and mode == "hybrid":
                from multimodal.models import features

                try:
                    vec = features([q])[0]
                    visual = {
                        k: float(vec @ docs[k]["visual"])
                        for k in allowed
                        if len(docs[k].get("visual", [])) == len(vec)
                    }
                    rankings.append(sorted(visual, key=visual.get, reverse=True))
                except Exception:
                    event("clip_fallback")
            for ranking in rankings:
                for rank, key in enumerate(ranking[:20], 1):
                    scores[key] += 1 / (60 + rank)
        actor.check()
        if not self.snapshot or self.snapshot[1] is not docs or self.snapshot[0] != self.revision():
            return []
        return [
            dict({k: v for k, v in docs[i].items() if k not in ("visual", "image")}, score=scores[i])
            for i in sorted(scores, key=scores.get, reverse=True)[:top_k]
        ]
