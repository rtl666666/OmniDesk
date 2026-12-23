"""Fit only on dev, penalizing false direct routing more than a clarification."""

import json

from core.semantic import ROOT, VERSION, accept, dataset, local


def fit():
    dev = dataset("dev")
    ranks = local().rank([q for q, label in dev])

    def score(cfg):
        selected = [(r[0][0], label) for r, (_, label) in zip(ranks, dev) if accept(r, cfg)]
        right = sum(a == b for a, b in selected)
        wrong = len(selected) - right
        return (right - 4 * wrong, -wrong, cfg["score"], cfg["margin"]), right, wrong

    configs = [dict(score=i / 100, margin=j / 100) for i in range(40, 96) for j in range(1, 19)]
    best = max(configs, key=lambda c: score(c)[0])
    _, right, wrong = score(best)
    return dict(
        **best, version=VERSION, encoder="BGE-M3", dev=len(dev), accepted=right + wrong, errors=wrong
    )


if __name__ == "__main__":
    from tools.local_models import configure

    configure()
    data = fit()
    print(data)
    (ROOT / "intent_thresholds.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf8")
