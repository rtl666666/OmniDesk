"""Resolve existing model snapshots locally. Never contact a model registry."""

import os
from pathlib import Path


def configure():
    os.environ.update(HF_HUB_OFFLINE="1", LOCAL_CHROMA="1")
    os.environ.setdefault("OMP_NUM_THREADS", "4")
    for attr, repo in [("BGE_PATH", "BAAI--bge-m3"), ("CLIP_PATH", "openai--clip-vit-base-patch32")]:
        if os.getenv(attr):
            continue
        bundled = Path(__file__).resolve().parents[1] / "models" / repo.split("--", 1)[1]
        if (bundled / "config.json").is_file() and any(
            (bundled / file).is_file() for file in ("model.safetensors", "pytorch_model.bin")
        ):
            os.environ[attr] = str(bundled)
            continue
        base = (
            Path(os.getenv("HF_HOME", Path.home() / ".cache" / "huggingface"))
            / "hub"
            / ("models--" + repo)
            / "snapshots"
        )
        choices = [
            p.parent
            for p in base.glob("*/config.json")
            if any((p.parent / f).exists() for f in ("model.safetensors", "pytorch_model.bin"))
        ]
        if not choices:
            raise SystemExit(f"找不到本地 {repo}，请配置 {attr} 指向完整模型目录")
        os.environ[attr] = str(max(choices, key=lambda x: x.stat().st_mtime))
