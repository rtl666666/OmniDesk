"""Exercise the separate HTTP service and all large fixtures with an isolated process DB."""

import os
import secrets
import socket
import threading
import time
import unittest
from unittest.mock import patch

import uvicorn
from fastapi.testclient import TestClient

from api.main import app
from commerce.main import shop
from tests.mysql_fixture import isolated_mysql


class Scale(unittest.TestCase):
    def test_live_gateway(self):
        with isolated_mysql(), socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            with patch.dict(
                os.environ,
                SHOP_KEY=secrets.token_hex(32),
                SHOP_URL=url,
                SHOP_SCALE="large",
                SHOP_DEMO_PASSWORD="isolated-demo",
                OMNIDESK_ADMIN_PASSWORD="test-admin-123",
                ENABLE_LLM="0",
                REDIS_URL="",
                CHROMA_HOST="",
                LOCAL_CHROMA="0",
                CLIP_PATH="",
            ):
                server = uvicorn.Server(uvicorn.Config(shop, log_level="error"))
                thread = threading.Thread(target=server.run, kwargs=dict(sockets=[sock]), daemon=True)
                thread.start()
                try:
                    for _ in range(400):
                        if server.started or not thread.is_alive():
                            break
                        time.sleep(0.1)
                    self.assertTrue(server.started)
                    with shop.state.engine.connect() as db:
                        counts = [
                            db.exec_driver_sql(f"SELECT COUNT(*) FROM {t}").scalar()
                            for t in (
                                "buyers",
                                "products",
                                "variants",
                                "orders",
                                "items",
                                "tracking",
                                "cases",
                            )
                        ]
                        print("Large seed", counts)
                        self.assertEqual(counts[:5], [1000, 100, 300, 10000, 15000])
                        self.assertGreaterEqual(counts[5], 50000)
                        self.assertEqual(counts[6], 1500)
                    with TestClient(app) as c:
                        token = c.post(
                            "/auth/login", json=dict(username="buyer", password="isolated-demo")
                        ).json()["access_token"]
                        headers = {"Authorization": "Bearer " + token}
                        r = c.post("/chat", json=dict(message="查 ORD10001 订单"), headers=headers)
                        self.assertEqual(r.json()["cards"]["order"]["id"], "ORD10001")
                finally:
                    server.should_exit = True
                    thread.join(15)
