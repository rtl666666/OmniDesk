"""Compare intent classes (not individual paraphrases) by cosine similarity."""

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from threading import Lock

import numpy as np

ROOT = Path(__file__).resolve().parents[1] / "examples"


def dataset(name):
    return json.loads((ROOT / f"intent_{name}.json").read_text(encoding="utf8"))


SAMPLES = dataset("prototypes")
VERSION = hashlib.sha256(json.dumps(SAMPLES, sort_keys=True).encode()).hexdigest()[:12]


def unit(xs):
    a = np.asarray(xs, dtype=np.float32)
    return a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-8)


class Semantic:
    def __init__(self, encoder):
        self.encoder = encoder
        self.prototypes = None
        self.lock = Lock()

    def rank(self, texts):
        with self.lock:
            if self.prototypes is None:
                self.prototypes = unit(self.encoder([t for values in SAMPLES.values() for t in values]))
            similarities = unit(self.encoder(texts)) @ self.prototypes.T
        out = []
        for row in similarities:
            offset = 0
            cls = []
            for label, items in SAMPLES.items():
                cls.append((label, float(max(row[offset : offset + len(items)]))))
                offset += len(items)
            out.append(sorted(cls, key=lambda pair: -pair[1]))
        return out


def accept(ranked, cfg):
    return ranked[0][1] >= cfg["score"] and ranked[0][1] - ranked[1][1] >= cfg["margin"]


@lru_cache(maxsize=1)
def local():
    from multimodal.models import embed

    return Semantic(embed)
