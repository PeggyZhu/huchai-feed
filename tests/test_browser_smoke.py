"""End-to-end smoke test: real Chrome, real CDP, real fetch inside the tab.

This does not touch fangdi.com.cn. It serves a local page that mimics the
shape of the challenge and the JSON endpoint, so the whole chain — launch,
attach, evaluate in-page fetch, parse — is exercised against a browser
rather than a mock socket.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CHROME = shutil.which("google-chrome") or shutil.which("google-chrome-stable") or shutil.which("chromium")
IN_CI = any(os.environ.get(name) for name in ("GITHUB_ACTIONS", "CI", "GITLAB_CI", "BUILDKITE", "TF_BUILD"))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class PageServer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        body = (
            "<!doctype html><html><head><title>网上房地产</title></head>"
            "<body>二手房 成交套数 697</body></html>"
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.dumps({"sellcount": 697, "sellarea": 54928.77}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@unittest.skipIf(CHROME is None, "本机没有 Chrome，跳过真实浏览器测试")
@unittest.skipIf(
    IN_CI,
    "真实浏览器测试只在本机跑；CI 里浏览器会话模式本来就被拒绝",
)
class RealChromeTests(unittest.TestCase):
    def setUp(self):
        for name in ("GITHUB_ACTIONS", "CI", "GITLAB_CI", "BUILDKITE", "TF_BUILD"):
            os.environ.pop(name, None)

        self.page = ThreadingHTTPServer(("127.0.0.1", 0), PageServer)
        self.page.daemon_threads = True
        threading.Thread(target=self.page.serve_forever, daemon=True).start()
        self.addCleanup(self.page.server_close)
        self.addCleanup(self.page.shutdown)
        self.base = f"http://127.0.0.1:{self.page.server_address[1]}"

        self.profile = Path(tempfile.mkdtemp(prefix="huchai-chrome-"))
        self.addCleanup(lambda: shutil.rmtree(self.profile, ignore_errors=True))

    def test_attach_launch_and_read_from_a_real_tab(self):
        from huchai.browser import BrowserTransport, browser_running
        from huchai import browser as browser_module

        port = free_port()
        # Point the module's site URLs at the local page for this test.
        saved_page = browser_module.PAGE_URL
        saved_api = browser_module.API_URL
        browser_module.PAGE_URL = f"{self.base}/old_house/old_house.html"
        browser_module.API_URL = f"{self.base}/oldhouse/getSHYesterdaySell.action"
        self.addCleanup(setattr, browser_module, "PAGE_URL", saved_page)
        self.addCleanup(setattr, browser_module, "API_URL", saved_api)

        self.assertFalse(browser_running(port), f"端口 {port} 意外被占用")

        transport = BrowserTransport(
            port=port,
            profile=self.profile,
            login_timeout=20,
            poll=0.5,
            auto_launch=True,
            prompt=lambda *_a: None,
            page_url=browser_module.PAGE_URL,
        )
        self.addCleanup(transport.close)

        payload = transport.fetch_yesterday()
        self.assertEqual(payload["sellcount"], 697)
        self.assertAlmostEqual(payload["sellarea"], 54928.77)
        # fetch_yesterday shuts down a browser it started itself.
        self.assertFalse(browser_running(port))
        self.assertIsNone(transport.process)


if __name__ == "__main__":
    unittest.main(verbosity=2)
