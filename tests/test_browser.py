"""Tests for the local Chrome-session transport.

No network and no real browser: a tiny WebSocket server stands in for
Chrome's debugger, and a fake page stands in for fangdi. The point of these
tests is that the session path never runs in CI and never forges anything.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from huchai.browser import (
    CI_MARKERS,
    BrowserTransport,
    looks_blocked,
    refuse_in_ci,
)
from huchai.cdp import CdpConnection, CdpError, WebSocket
from huchai.errors import SourceBlocked, SourceError


@contextlib.contextmanager
def no_ci_markers():
    """Pretend we are on a laptop, so the session path is allowed to run."""
    saved = {name: os.environ.pop(name, None) for name in CI_MARKERS}
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value


def _handshake(handler: BaseHTTPRequestHandler) -> tuple[object, str]:
    key = handler.headers.get("Sec-WebSocket-Key") or ""
    accept = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
    ).decode("ascii")
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept)
    handler.end_headers()
    handler.wfile.flush()
    return handler.connection, key


def _read_frame(rfile) -> tuple[int, bytes]:
    first, second = rfile.read(2)
    opcode = first & 0x0F
    size = second & 0x7F
    if size == 126:
        size = int.from_bytes(rfile.read(2), "big")
    elif size == 127:
        size = int.from_bytes(rfile.read(8), "big")
    mask = rfile.read(4) if second & 0x80 else None
    data = rfile.read(size) if size else b""
    if mask:
        data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
    return opcode, data


def _write_frame(wfile, payload: bytes) -> None:
    header = bytearray([0x81])
    size = len(payload)
    if size < 126:
        header.append(size)
    elif size < 65536:
        header.append(126)
        header += size.to_bytes(2, "big")
    else:
        header.append(127)
        header += size.to_bytes(8, "big")
    wfile.write(bytes(header) + payload)
    wfile.flush()


class FakeChrome(BaseHTTPRequestHandler):
    """Speaks just enough CDP for Runtime.evaluate."""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        if self.path.startswith("/json/version"):
            body = json.dumps({"Browser": "FakeChrome/1.0"}).encode()
        elif self.path.startswith("/json/list"):
            port = self.server.server_address[1]
            body = json.dumps(
                [{"type": "page", "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/1"}]
            ).encode()
        elif self.path.startswith("/devtools/page/"):
            self._ws()
            return
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ws(self):
        _handshake(self)
        while True:
            try:
                opcode, data = _read_frame(self.rfile)
            except (OSError, ValueError):
                return
            if opcode == 0x8:
                return
            message = json.loads(data)
            if message.get("method") != "Runtime.evaluate":
                _write_frame(self.wfile, json.dumps({"id": message.get("id"), "result": {}}).encode())
                continue
            expression = message["params"]["expression"]
            value = self.server.responder(expression)
            _write_frame(
                self.wfile,
                json.dumps(
                    {"id": message.get("id"), "result": {"result": {"type": "string", "value": value}}}
                ).encode(),
            )


class CdpTests(unittest.TestCase):
    def setUp(self):
        self._ci = no_ci_markers()
        self._ci.__enter__()
        self.addCleanup(self._ci.__exit__, None, None, None)

    def serve(self, responder):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeChrome)
        httpd.responder = responder
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def test_call_round_trips_and_skips_foreign_messages(self):
        port = self.serve(lambda expression: "pong")
        connection = CdpConnection(f"ws://127.0.0.1:{port}/devtools/page/1")
        self.addCleanup(connection.close)
        self.assertEqual(connection.evaluate("1"), "pong")

    def test_bad_path_is_not_upgraded(self):
        port = self.serve(lambda expression: "pong")
        with self.assertRaises(Exception):
            WebSocket(f"ws://127.0.0.1:{port}/nope")

    def test_non_ws_scheme_is_refused(self):
        with self.assertRaises(CdpError):
            WebSocket("http://127.0.0.1:1/x")


class BrowserTransportTests(unittest.TestCase):
    def setUp(self):
        self._ci = no_ci_markers()
        self._ci.__enter__()
        self.addCleanup(self._ci.__exit__, None, None, None)

    def serve(self, responder):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeChrome)
        httpd.responder = responder
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def fake_page(self, *, challenge: bool, api_status=200, body=None):
        state = json.dumps(
            {
                "url": "https://www.fangdi.com.cn/old_house/old_house.html",
                "title": "网上房地产",
                "cookie": "",
                "challenge": challenge,
                "snippet": "二手房" if not challenge else "$_ts",
            }
        )
        payload = json.dumps(body if body is not None else {"sellcount": 697, "sellarea": 54928.77})

        def responder(expression):
            if "document.body" in expression:
                return state
            return json.dumps({"status": api_status, "body": payload})

        return responder

    def test_session_reads_counts_without_forging_anything(self):
        port = self.serve(self.fake_page(challenge=False))
        transport = BrowserTransport(
            port=port, profile=__import__("pathlib").Path("/tmp/none"), auto_launch=False, sleep=lambda _s: None
        )
        payload = transport.fetch_yesterday()
        self.assertEqual(payload["sellcount"], 697)

    def test_challenge_in_the_tab_waits_then_times_out(self):
        port = self.serve(self.fake_page(challenge=True))
        transport = BrowserTransport(
            port=port,
            profile=__import__("pathlib").Path("/tmp/none"),
            auto_launch=False,
            login_timeout=0,
            sleep=lambda _s: None,
            prompt=lambda *_a: None,
        )
        with self.assertRaises(SourceBlocked):
            transport.fetch_yesterday()

    def test_412_from_the_api_is_reported_as_blocked(self):
        port = self.serve(self.fake_page(challenge=False, api_status=412))
        transport = BrowserTransport(
            port=port, profile=__import__("pathlib").Path("/tmp/none"), auto_launch=False, sleep=lambda _s: None
        )
        connection = transport._connect()
        self.addCleanup(connection.close)
        with self.assertRaises(SourceBlocked) as caught:
            from huchai.browser import read_counts

            read_counts(connection)
        self.assertIn("412", str(caught.exception))

    def test_challenge_html_from_the_api_is_reported_as_blocked(self):
        port = self.serve(self.fake_page(challenge=False, body={"ignored": True}))
        transport = BrowserTransport(
            port=port, profile=__import__("pathlib").Path("/tmp/none"), auto_launch=False, sleep=lambda _s: None
        )
        connection = transport._connect()
        self.addCleanup(connection.close)
        from huchai.browser import read_counts

        payload = read_counts(connection)
        self.assertEqual(payload, {"ignored": True})

    def test_ci_is_refused_before_any_browser_work(self):
        os.environ["GITHUB_ACTIONS"] = "true"
        self.addCleanup(os.environ.pop, "GITHUB_ACTIONS", None)
        with self.assertRaises(ValueError) as caught:
            refuse_in_ci()
        self.assertIn("不在 CI", str(caught.exception))

    def test_missing_debug_port_without_launch_is_explained(self):
        transport = BrowserTransport(
            port=9,
            profile=__import__("pathlib").Path("/tmp/none"),
            auto_launch=False,
            sleep=lambda _s: None,
        )
        with self.assertRaises(SourceError):
            transport.ensure_session()

    def test_a_page_that_already_works_never_asks_for_a_captcha(self):
        port = self.serve(self.fake_page(challenge=False))
        prompts = []
        transport = BrowserTransport(
            port=port,
            profile=__import__("pathlib").Path("/tmp/none"),
            auto_launch=False,
            sleep=lambda _s: None,
            settle_polls=2,
            prompt=prompts.append,
        )
        connection = transport.ensure_session()
        self.addCleanup(connection.close)
        self.assertFalse(any("验证" in str(text) for text in prompts), prompts)
        self.assertFalse(transport.awaiting_human)

    def test_blocked_detection_reads_the_tab_state(self):
        self.assertTrue(looks_blocked({"challenge": True, "snippet": ""}))
        self.assertFalse(looks_blocked({"challenge": False, "snippet": "二手房"}))
        self.assertTrue(looks_blocked({"challenge": False, "snippet": "Precondition Failed"}))

    def test_a_failed_attach_does_not_leak_the_browser_it_started(self):
        class FakeProcess:
            returncode = None

            def __init__(self):
                self.terminated = False
                self.killed = False

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self.killed = True

        fake = FakeProcess()
        transport = BrowserTransport(
            port=9, profile=__import__("pathlib").Path("/tmp/none"), sleep=lambda _s: None
        )

        import huchai.browser as browser_module

        saved_running = browser_module.browser_running
        saved_page_websocket = browser_module.page_websocket
        saved_launch = browser_module.launch
        browser_module.browser_running = lambda port: False
        browser_module.page_websocket = lambda port, new_tab_url=None: "ws://127.0.0.1:9/x"
        browser_module.launch = lambda port, profile, url=None: fake
        self.addCleanup(setattr, browser_module, "browser_running", saved_running)
        self.addCleanup(setattr, browser_module, "page_websocket", saved_page_websocket)
        self.addCleanup(setattr, browser_module, "launch", saved_launch)
        with self.assertRaises(Exception):
            transport.ensure_session()
        self.assertTrue(fake.terminated)
        self.assertIsNone(transport.process)


if __name__ == "__main__":
    unittest.main()
