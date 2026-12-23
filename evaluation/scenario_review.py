"""Inspect offline business decisions on disposable data. No external inference or writes to a live shop."""

import json
import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

from api.main import app
from multimodal.media import png
from tests.mysql_fixture import isolated_mysql

CASES = [
    ("handoff", "人工"),
    ("decline_handoff", "不用转人工，帮我看一下 ORD10002 的物流"),
    ("protocol", "C100 支持 PD 3.0 协议吗？"),
    ("receipt", "ORD10001 的退款已收到，谢谢"),
    ("clarification", "订单 ORD10001 是不是买的 K100？想换货"),
    ("policy", "退款标准"),
    ("color", "A100 是什么颜色？"),
    ("followup", "A100 连不上蓝牙"),
    ("followup", "还是不行"),
    ("followup", "依然不行"),
    ("followup", "还是没解决"),
    ("multi_issue", "查 ORD10002 物流，同时对比 A100 和 A200"),
    ("after_sale", "帮我查 ORD10001 的售后进度"),
]


def run():
    rows = []
    with (
        isolated_mysql(),
        patch.dict(
            os.environ,
            OMNIDESK_ADMIN_PASSWORD="isolated-review-only",
            SHOP_DEMO_PASSWORD="offline-review-only",
            SHOP_URL="",
            SHOP_REDIS="",
            REDIS_URL="",
            SHOP_SCALE="small",
            LOCAL_CHROMA="0",
            CHROMA_HOST="",
            CLIP_PATH="",
            VISION_URL="",
            ENABLE_LLM="0",
            OMNIDESK_R2R_URL="",
        ),
        TestClient(app) as client,
    ):
        login = client.post("/auth/login", json={"username": "buyer", "password": "offline-review-only"})
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}
        for group, question in CASES:
            res = client.post("/chat", headers=headers, json={"message": question, "conv_id": group})
            res.raise_for_status()
            data = res.json()
            rows.append(
                dict(
                    group=group,
                    question=question,
                    intent=data["intent"],
                    tools=data["tools"],
                    outcome=data["outcome"],
                    answer=data["response"],
                    card_types=sorted(data["cards"]),
                )
            )
        blank = png(Image.new("RGB", (256, 256), "white"))
        photo = client.post("/images", headers=headers, files={"file": ("blank.png", blank)})
        photo.raise_for_status()
        r = client.post(
            "/chat", headers=headers, json={"message": "请识别商品", "image_id": photo.json()["image_id"]}
        )
        r.raise_for_status()
        data = r.json()
        rows.append(
            dict(
                group="blank_image",
                question="纯白测试图",
                answer=data["response"],
                candidates=data["cards"].get("candidates", []),
            )
        )
    return rows


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    data = json.dumps(run(), ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(exist_ok=True, parents=True)
        args.output.write_text(data + "\n", encoding="utf8")
    else:
        print(data)
