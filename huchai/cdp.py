"""Minimal Chrome DevTools Protocol client, standard library only.

Only what `huchai.browser` needs: one text frame in, one result out. No
event subscriptions, no fragmenting on send, no binary frames.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import time
import urllib.request
from urllib.parse import urlparse


class CdpError(RuntimeError):
    pass


class CdpTimeout(CdpError):
    pass


class _Reader:
    """Buffered reader that never reads past what the caller asked for."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = b""

    def exact(self, count: int) -> bytes:
        while len(self.buf) < count:
            chunk = self.sock.recv(max(4096, count - len(self.buf)))
            if not chunk:
                raise CdpError("CDP socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:count], self.buf[count:]
        return out

    def until(self, marker: bytes) -> bytes:
        while marker not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError("CDP socket closed during handshake")
            self.buf += chunk
        end = self.buf.index(marker) + len(marker)
        out, self.buf = self.buf[:end], self.buf[end:]
        return out


class WebSocket:
    """Just enough RFC 6455 to talk to Chrome's debugger."""

    def __init__(self, url: str, *, timeout: float = 30) -> None:
        parsed = urlparse(url)
        if parsed.scheme != "ws":
            raise CdpError(f"只支持 ws:// 调试地址，收到 {parsed.scheme}://")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.reader = _Reader(self.sock)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        head = self.reader.until(b"\r\n\r\n").decode("iso-8859-1")
        status_line = head.split("\r\n", 1)[0]
        if " 101 " not in status_line:
            self.sock.close()
            raise CdpError(f"WebSocket 握手失败：{status_line}")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected.lower() not in head.lower():
            self.sock.close()
            raise CdpError("WebSocket 握手回执的 Sec-WebSocket-Accept 不对")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        size = len(payload)
        if size < 126:
            header.append(0x80 | size)
        elif size < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", size)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", size)
        mask = os.urandom(4)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _read_frame(self) -> tuple[bool, int, bytes]:
        first, second = self.reader.exact(2)
        final = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        size = second & 0x7F
        if size == 126:
            size = struct.unpack("!H", self.reader.exact(2))[0]
        elif size == 127:
            size = struct.unpack("!Q", self.reader.exact(8))[0]
        mask = self.reader.exact(4) if masked else None
        data = self.reader.exact(size) if size else b""
        if mask:
            data = bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))
        return final, opcode, data

    def recv(self) -> str:
        chunks: list[bytes] = []
        while True:
            final, opcode, data = self._read_frame()
            if opcode == 0x8:
                raise CdpError("CDP 连接被对端关闭")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            chunks.append(data)
            if final:
                return b"".join(chunks).decode("utf-8")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        finally:
            self.sock.close()


class CdpConnection:
    """One page target, request/response only."""

    def __init__(self, ws_url: str, *, timeout: float = 30) -> None:
        self.ws = WebSocket(ws_url, timeout=timeout)
        self.timeout = timeout
        self.next_id = 0
        self.broken = False

    def call(self, method: str, params: dict | None = None) -> dict:
        """Send one command and wait for its reply, at most ``timeout`` seconds in total.

        The socket timeout alone restarts on every frame, so a tab that keeps sending
        events could otherwise hold a call open forever.
        """
        self.next_id += 1
        message_id = self.next_id
        deadline = time.monotonic() + self.timeout
        try:
            self.ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout()
                self.ws.sock.settimeout(remaining)
                message = json.loads(self.ws.recv())
                if message.get("id") != message_id:
                    continue
                if "error" in message:
                    raise CdpError(f"{method} 失败：{message['error']}")
                return message.get("result") or {}
        except (socket.timeout, TimeoutError) as exc:
            self.broken = True
            raise CdpTimeout(f"{method} 超过 {self.timeout:g} 秒没有返回（CDP 调用超时）") from exc
        except CdpError as exc:
            text = str(exc)
            if "socket closed" in text.lower() or "连接被对端关闭" in text:
                self.broken = True
            raise
        except OSError:
            self.broken = True
            raise

    def evaluate(self, expression: str, *, await_promise: bool = True) -> object:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": True,
                "userGesture": False,
            },
        )
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"]
            text = (detail.get("exception") or {}).get("description") or detail.get("text") or "未知错误"
            raise CdpError(f"页面里执行脚本出错：{text}")
        return (result.get("result") or {}).get("value")

    def close(self) -> None:
        self.ws.close()


def http_json(port: int, path: str, *, method: str = "GET", timeout: float = 5) -> object:
    """Small helper for Chrome's HTTP endpoints (/json/list, /json/new)."""
    url = f"http://127.0.0.1:{port}{path}"
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read(2_000_000).decode("utf-8", "replace")
    stripped = body.strip()
    if not stripped:
        return None
    return json.loads(stripped)


def page_target(targets: object, *, prefer_host: str | None = None) -> dict | None:
    if not isinstance(targets, list):
        return None
    pages = [
        item
        for item in targets
        if isinstance(item, dict) and item.get("type") == "page" and item.get("webSocketDebuggerUrl")
    ]
    if not pages:
        return None
    if prefer_host:
        for item in pages:
            url = str(item.get("url") or "")
            if prefer_host in url:
                return item
    for item in pages:
        url = str(item.get("url") or "")
        if url == "about:blank" or url.startswith("chrome://newtab"):
            return item
    return pages[0]


def page_websocket(port: int, *, new_tab_url: str | None = None, prefer_host: str | None = None) -> str:
    """Return the debugger URL for a page target, opening a tab if needed."""
    targets = http_json(port, "/json/list")
    target = page_target(targets, prefer_host=prefer_host)
    if target is not None:
        return target["webSocketDebuggerUrl"]
    if new_tab_url is None:
        raise CdpError("浏览器里没有可用的标签页")
    # Newer Chrome only accepts PUT on /json/new.
    created = http_json(port, f"/json/new?{new_tab_url}", method="PUT")
    if isinstance(created, dict) and created.get("webSocketDebuggerUrl"):
        return created["webSocketDebuggerUrl"]
    raise CdpError("没能打开新标签页")
