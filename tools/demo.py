"""Loopback-only disposable storefront. Does not read the project's .env."""

import os
import secrets

import uvicorn

from tests.mysql_fixture import isolated_mysql


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--models", action="store_true")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    with isolated_mysql():
        password = secrets.token_hex(7)
        os.environ.update(
            SHOP_DEMO_PASSWORD=password,
            OMNIDESK_ADMIN_PASSWORD=secrets.token_hex(16),
            ENABLE_LLM="0",
            REDIS_URL="",
            SHOP_URL="",
            CHROMA_HOST="",
            LOCAL_CHROMA="0",
            SHOP_REVIEW_PASSWORD=secrets.token_hex(8),
            SHOP_SUPPORT_PASSWORD=secrets.token_hex(8),
            SHOP_OTHER_PASSWORD=secrets.token_hex(8),
            VISION_URL="",
            SHOP_SCALE="large",
            SHOP_REDIS="",
            OMNIDESK_R2R_URL="",
        )
        if args.models:
            from tools.local_models import configure

            configure()
            os.environ.update(INDEX_PATH=":memory:", OMNIDESK_EMBED_URL="")
        else:
            os.environ["CLIP_PATH"] = ""
        print(f"临时商城 http://127.0.0.1:{args.port}  顾客 buyer / 客服 support / 审核 review")
        for name, key in [
            ("buyer", "SHOP_DEMO_PASSWORD"),
            ("support", "SHOP_SUPPORT_PASSWORD"),
            ("review", "SHOP_REVIEW_PASSWORD"),
            ("admin", "OMNIDESK_ADMIN_PASSWORD"),
        ]:
            print(name, os.environ[key], flush=True)
        uvicorn.run("api.main:app", host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
