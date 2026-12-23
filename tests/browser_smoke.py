"""Optional Playwright check of buyer, operator and catalogue pages on disposable MySQL."""

import json
import os
import socket
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from tests.mysql_fixture import isolated_mysql


def run():
    with isolated_mysql(), sync_playwright() as pw, socket.socket() as sock:
        os.environ.update(
            OMNIDESK_ADMIN_PASSWORD="local-browser-test",
            SHOP_DEMO_PASSWORD="local-browser-test",
            SHOP_REVIEW_PASSWORD="local-browser-test",
            SHOP_SUPPORT_PASSWORD="local-browser-test",
            SHOP_URL="",
            REDIS_URL="",
            CHROMA_HOST="",
            ENABLE_LLM="0",
            SHOP_SCALE="small",
            SHOP_REDIS="",
            LOCAL_CHROMA="0",
            CLIP_PATH="",
            VISION_URL="",
        )
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config("api.main:app", log_level="error"))
        thread = threading.Thread(target=server.run, kwargs=dict(sockets=[sock]), daemon=True)
        thread.start()
        try:
            for _ in range(180):
                if server.started:
                    break
                time.sleep(0.2)
            assert server.started
            browser = pw.chromium.launch(channel=os.getenv("BROWSER_CHANNEL") or None, headless=True)
            errors = []

            def login(user):
                page = browser.new_page(viewport={"width": 1280, "height": 840})
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.set_default_timeout(8000)
                page.goto(f"http://127.0.0.1:{sock.getsockname()[1]}")
                page.fill("#username", user)
                page.fill("#password", "local-browser-test")
                page.click("#login button")
                page.wait_for_selector("#desk")
                return page

            page = login("buyer")
            assert page.title().startswith("OmniDesk")
            assert "OmniDesk" in page.locator(".brand").inner_text()
            page.get_by_text("ORD10001 申请换货", exact=True).click()
            page.get_by_text("确认换货", exact=True).click()
            page.get_by_text("查看进度", exact=True).wait_for()
            out = Path("data/screens")
            out.mkdir(exist_ok=True, parents=True)
            page.screenshot(path=str(out / "buyer.png"))
            page.get_by_text("有帮助", exact=True).click()
            page.get_by_text("谢谢反馈", exact=True).wait_for()
            staff = login("support")
            staff.get_by_text("查看详情 →").first.click()
            staff.get_by_text("接单", exact=True).click()
            staff.get_by_text("同意寄回", exact=True).wait_for()
            staff.screenshot(path=str(out / "staff.png"))
            admin = login("admin")
            admin.get_by_text("分块预览").first.click()
            admin.wait_for_selector(".tile img")
            admin.screenshot(path=str(out / "catalogue.png"))
            admin.get_by_text("检索与客服评测", exact=True).click()
            admin.get_by_text("local-models · ", exact=False).wait_for()
            page.get_by_text("新对话", exact=True).click()
            page.fill("#message", "K100 有货吗")
            page.click("#composer .primary")
            page.get_by_text("未解决", exact=True).last.click()
            page.get_by_text("谢谢反馈", exact=False).first.wait_for()
            admin.get_by_text("异常样本审核", exact=True).click()
            admin.get_by_text("查看调用链", exact=True).first.click()
            admin.locator("pre", has_text="check_inventory").first.wait_for()
            admin.get_by_text("标注复现步骤与预期结果", exact=True).first.click()
            sample = next(
                x
                for x in json.loads(Path("examples/shop_cases.json").read_text(encoding="utf8"))
                if x["question"] == "K100 有货吗"
            )
            admin.get_by_label("脱敏回归样本 JSON").first.fill(json.dumps(sample, ensure_ascii=False))
            admin.get_by_text("审核通过并加入回归集", exact=True).first.click()
            admin.get_by_text("当前没有样本。", exact=True).wait_for()
            admin.get_by_text("已通过", exact=True).click()
            admin.locator("pre", has_text="K100 有货吗").first.wait_for()
            with admin.expect_download() as download:
                admin.get_by_text("导出已通过的回归集", exact=True).click()
            downloaded = json.loads(download.value.path().read_text(encoding="utf8"))
            assert downloaded["cases"][0]["question"] == sample["question"]
            admin.get_by_text("工具与追踪", exact=True).click()
            admin.get_by_text("create_exchange_request", exact=True).wait_for()
            admin.screenshot(path=str(out / "metrics.png"))
            admin.get_by_text("分派与异常恢复", exact=True).click()
            admin.get_by_text("暂无待核对退款", exact=True).wait_for()
            admin.screenshot(path=str(out / "queues.png"))
            page.get_by_text("新对话", exact=True).click()
            page.fill("#message", "查 ORD10002 物流，同时对比 A100 和 A200")
            page.click("#composer .primary")
            page.locator(".bubble", has_text="LDAC").wait_for()
            assert "运输中" in page.locator(".bubble", has_text="LDAC").inner_text()
            page.screenshot(path=str(out / "combined.png"))
            page.fill("#message", "ORD10006 A200-0 申请退货1件")
            page.click("#composer .primary")
            page.get_by_text("确认退货", exact=True).wait_for()
            page.screenshot(path=str(out / "partial.png"))
            admin.goto(f"http://127.0.0.1:{sock.getsockname()[1]}/quality/console")
            admin.fill("#user", "admin")
            admin.fill("#pass", "local-browser-test")
            admin.click("#login")
            admin.click("#sample")
            admin.wait_for_selector("#editForm input")
            admin.screenshot(path=str(out / "quality.png"))
            admin.click("#draft")
            admin.wait_for_selector("#report", timeout=18000)
            first = admin.evaluate("selected")
            api = admin.request
            base = f"http://127.0.0.1:{sock.getsockname()[1]}"
            reviewer = api.post(
                base + "/auth/login", data={"username": "review", "password": "local-browser-test"}
            ).json()
            res = api.post(
                base + f"/quality/versions/{first}/publish",
                headers={"Authorization": "Bearer " + reviewer["access_token"]},
                data={"generation": 0, "reason": "复核模拟商城基线"},
            )
            assert res.ok, res.text()
            admin.click("#sample")
            admin.locator("#sample:enabled").wait_for()
            assert admin.evaluate("generation") == 1
            admin.evaluate("""() => {
                const edit = document.getElementById('body')
                const data=JSON.parse(edit.value)
                data.chunks[1].days=20
                data.chunks[1].content="耳机退货期限为签收后20天。"
                data.cases[1].expected_days=20
                edit.value=JSON.stringify(data)
            }""")
            admin.click("#draft")
            admin.wait_for_selector("#ackbox", timeout=18000)
            admin.locator("#changes details").last.locator("summary").click()
            admin.locator("#diff").screenshot(path=str(out / "comparison.png"))
            page.set_viewport_size({"width": 390, "height": 820})
            assert page.evaluate("document.body.scrollWidth<=innerWidth")
            page.screenshot(path=str(out / "mobile.png"))
            page.get_by_text("转人工客服", exact=True).click()
            page.get_by_text("查看人工工单", exact=True).wait_for()
            page.get_by_text("查看人工工单", exact=True).click()
            page.get_by_text("人工工单 · 待接单", exact=True).wait_for()
            page.screenshot(path=str(out / "handoff.png"))
            browser.close()
            assert not errors, errors
            print("Browser checkout, staff claim, document preview, mobile width OK")
        finally:
            server.should_exit = True
            thread.join(10)


if __name__ == "__main__":
    run()
