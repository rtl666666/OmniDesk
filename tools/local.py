"""Loopback-only, persistent OmniDesk. Loads credentials and models from this directory."""

import argparse
import os

from dotenv import dotenv_values

from tools.local_database import ROOT, database


def prepare(light=False, llm=False):
    os.chdir(ROOT)
    for file, keys in [
        (".env", ("ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_BASE_URL")),
        (".env.demo", ("OMNIDESK_ADMIN_PASSWORD", "SHOP_DEMO_PASSWORD")),
        (".env.staff", ("SHOP_SUPPORT_PASSWORD", "SHOP_REVIEW_PASSWORD", "SHOP_OTHER_PASSWORD")),
    ]:
        config = dotenv_values(ROOT / file, interpolate=False)
        for key in keys:
            value = config.get(key)
            if not value and file != ".env":
                raise SystemExit("本地配置不完整，请检查 " + file + " 的 " + key)
            os.environ[key] = value or ""
    if llm and not all(os.environ.get(k) for k in ["ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"]):
        raise SystemExit("请在 .env 中填写聊天服务和密钥")
    os.environ.update(
        ENABLE_LLM="1" if llm else "0",
        SHOP_SCALE="large",
        SHOP_URL="",
        REDIS_URL="",
        SHOP_REDIS="",
        CHROMA_HOST="",
        LOCAL_CHROMA="0" if light else "1",
        INDEX_PATH="data/shop-index",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HOME=str(ROOT / "models" / "hf"),
        OMNIDESK_EMBED_URL="",
        OMNIDESK_R2R_URL="",
        VISION_URL="",
        OMNIDESK_QUALITY_WORKER="embedded",
        OTEL_EXPORTER_OTLP_ENDPOINT="",
        ANONYMIZED_TELEMETRY="FALSE",
        OMNIDESK_EVENT_LEVEL="WARNING",
        BGE_PATH="" if light else "models/bge-m3",
        CLIP_PATH="" if light else "models/clip-vit-base-patch32",
        SHOP_SIMULATE_CHANNEL_DOWN="0",
    )
    os.environ.setdefault("OMP_NUM_THREADS", "4")


def check():
    from fastapi.testclient import TestClient

    from api.main import app
    from commerce.seed import picture
    from multimodal.media import png

    with TestClient(app) as c:
        c.get("/health").raise_for_status()
        for name, envkey in [
            ("admin", "OMNIDESK_ADMIN_PASSWORD"),
            ("support", "SHOP_SUPPORT_PASSWORD"),
            ("review", "SHOP_REVIEW_PASSWORD"),
            ("buyer", "SHOP_DEMO_PASSWORD"),
        ]:
            login = c.post("/auth/login", json=dict(username=name, password=os.environ[envkey]))
            login.raise_for_status()
            headers = {"Authorization": "Bearer " + login.json()["access_token"]}
            try:
                if name != "buyer":
                    continue
                order = c.post("/chat", headers=headers, json={"message": "查 ORD10002 物流"})
                order.raise_for_status()
                assert order.json()["cards"]["tracking"]
                doc = c.post("/search", headers=headers, json={"query": "A100 蓝牙连接失败"})
                doc.raise_for_status()
                assert doc.json()["results"][0]["model"] == "A100"
                if os.environ["LOCAL_CHROMA"] == "1":
                    kb = app.state.kb
                    assert kb.dense is not None and kb.dense.count() >= 4
                    assert len(kb.encoder(["蓝牙耳机"])[0]) == 1024
                    p = c.post(
                        "/images", headers=headers, files={"file": ("sample.png", png(picture("K100")))}
                    )
                    p.raise_for_status()
                    key = p.json()["image_id"]
                    try:
                        result = c.post(
                            "/chat", headers=headers, json={"message": "这是什么商品", "image_id": key}
                        )
                        result.raise_for_status()
                        assert result.json()["cards"]["method"] == "clip"
                        assert result.json()["cards"]["candidates"][0]["model"] == "K100"
                    finally:
                        with app.state.directory.connect() as db:
                            db.exec_driver_sql("DELETE FROM evidence WHERE id=%s AND owner=%s", (key, name))
                    print("BGE-M3, CLIP, Chroma OK", kb.dense.count())
            finally:
                c.post("/auth/logout", headers=headers)
        with app.state.directory.connect() as db:
            print(
                "Local accounts and API OK. Orders:",
                db.exec_driver_sql("SELECT COUNT(*) FROM orders").scalar(),
            )
            print("Persistent history:", db.exec_driver_sql("SELECT COUNT(*) FROM service_turns").scalar())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--light", action="store_true")
    parser.add_argument("--llm", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check and args.llm:
        parser.error("Self-test is offline")
    prepare(args.light, args.llm)
    print("OmniDesk 正在启动本地数据库与服务…", flush=True)
    with database():
        if args.check:
            check()
        else:
            import uvicorn

            print(f"OmniDesk   http://127.0.0.1:{args.port}   使用 Ctrl+C 正常退出", flush=True)
            uvicorn.run("api.main:app", host="127.0.0.1", port=args.port, log_level="info")


if __name__ == "__main__":
    main()
