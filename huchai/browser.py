"""Read yesterday's total through a real Chrome window you control.

The anti-bot wall on fangdi.com.cn is a proper challenge. This module does
not solve it, does not execute the challenge script, and does not forge a
browser fingerprint. It drives a normal installed Chrome that you started
yourself: you clear the challenge once by hand in that window, the tab keeps
its session, and the counts are then read from inside that same tab.

That is why it must run on your own machine and never in CI. A fresh
datacenter browser is exactly the case the wall exists for, so automating
it there would just be evasion with extra steps.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from huchai.cdp import CdpConnection, CdpError, http_json, page_websocket
from huchai.errors import SourceBlocked, SourceError

PAGE_URL = "https://www.fangdi.com.cn/old_house/old_house.html"
API_URL = "https://www.fangdi.com.cn/oldhouse/getSHYesterdaySell.action"
DEFAULT_PORT = 9222
DEFAULT_PROFILE = Path.home() / ".huchai" / "chrome-profile"
CI_MARKERS = ("GITHUB_ACTIONS", "CI", "GITLAB_CI", "BUILDKITE", "TF_BUILD")
CHROME_CANDIDATES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)

_PAGE_STATE_JS = """(() => {
  const text = document.body ? document.body.innerText.slice(0, 500) : "";
  let cookie = "";
  try { cookie = document.cookie; } catch (error) { cookie = ""; }
  return JSON.stringify({
    url: location.href,
    title: document.title,
    cookie: cookie,
    challenge: document.documentElement ? document.documentElement.innerHTML.includes("$_ts") : false,
    snippet: text,
  });
})()"""

_FETCH_JS = """(async () => {
  const response = await fetch(%s, {
    method: "POST",
    credentials: "include",
    headers: {
      "Accept": "application/json, text/javascript, */*; q=0.01",
      "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
      "X-Requested-With": "XMLHttpRequest",
    },
  });
  const body = await response.text();
  return JSON.stringify({ status: response.status, body: body.slice(0, 200000) });
})()"""


def refuse_in_ci() -> None:
    found = [name for name in CI_MARKERS if os.environ.get(name)]
    if found:
        raise ValueError(
            "浏览器会话模式只在本机用，不在 CI 里跑（检测到 "
            + "、".join(found)
            + "）。CI 里请继续用 `python3 -m huchai import` 录入。"
        )


def find_chrome() -> str | None:
    for candidate in CHROME_CANDIDATES:
        if os.path.isabs(candidate) and os.path.exists(candidate):
            return candidate
        located = shutil.which(candidate)
        if located:
            return located
    return None


def browser_running(port: int) -> bool:
    try:
        version = http_json(port, "/json/version", timeout=2)
    except (OSError, ValueError):
        return False
    return isinstance(version, dict) and "Browser" in version


def _headless_flags() -> list[str]:
    """A machine with no display needs headless mode to start at all.

    This is not an anti-bot trick: the page is still driven by a real Chrome
    with its own profile, and the challenge is still solved by a person on
    the machines where one exists.
    """
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        return ["--headless=new"]
    return []


def chrome_args(
    binary: str,
    port: int,
    profile: Path,
    url: str,
    *,
    headless: bool | None = None,
) -> list[str]:
    """Build the Chrome command.

    `headless=None` keeps the net-sign default: headless only when the machine
    has no display at all. Callers that need a person to see a captcha pass
    `headless=False`. This does not add a fingerprint or a challenge bypass.
    """
    if headless is None:
        flags = _headless_flags()
    elif headless:
        flags = ["--headless=new"]
    else:
        flags = []
    return [
        binary,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        *flags,
        url,
    ]


def launch(
    port: int,
    profile: Path,
    *,
    url: str = PAGE_URL,
    headless: bool | None = None,
) -> subprocess.Popen:
    binary = find_chrome()
    if binary is None:
        raise SourceError(
            "没找到 Chrome/Chromium。装一个，或者自己用下面的参数启动，再重跑本命令：\n"
            f'  chrome --remote-debugging-port={port} --user-data-dir="{profile}" {url}'
        )
    profile.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    if sys.platform.startswith("linux"):
        from .desktop import clear_dead_lock, select_display

        if not headless and env.get("DISPLAY"):
            selected = select_display(env["DISPLAY"])
            if selected != env["DISPLAY"]:
                print(f"原 DISPLAY={env['DISPLAY']} 不可用，Chrome 改用 {selected}")
                env["DISPLAY"] = selected
        if clear_dead_lock(profile):
            print(f"已清理本机已退出进程的残留锁：{profile / 'SingletonLock'}")
    command = chrome_args(binary, port, profile, url, headless=headless)
    print("正在启动浏览器窗口：")
    print("  " + " ".join(command))
    log_path = chrome_log_path(profile)
    with open(log_path, "ab") as sink:
        sink.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(command)}\n".encode("utf-8"))
        sink.flush()
        offset = sink.tell()
        process = subprocess.Popen(
            command,
            env=env,
            stdout=sink,
            stderr=sink,
            start_new_session=True,
        )
    for _ in range(60):
        if browser_running(port):
            return process
        if process.poll() is not None:
            output = _tail(log_path, offset)
            parts = [f"浏览器启动后立刻退出（退出码 {process.returncode}）。"]
            if output:
                parts.append(f"Chrome 输出（完整日志 {log_path}）：\n{output}")
            else:
                parts.append(f"Chrome 没有输出，日志在 {log_path}。")
            lock_hint = stale_profile_lock(profile)
            if lock_hint:
                parts.append(lock_hint)
            raise SourceError("\n".join(parts))
        time.sleep(0.5)
    process.terminate()
    raise SourceError(f"浏览器起来了，但 {port} 端口没有调试接口。检查端口是否被占用。日志在 {log_path}。")


def chrome_log_path(profile: Path) -> Path:
    return profile.with_name(profile.name + "-chrome.log")


def _tail(path: Path, offset: int, limit: int = 2000) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(offset)
            data = handle.read()
    except OSError:
        return ""
    return data[-limit:].decode("utf-8", "replace").strip()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def stale_profile_lock(profile: Path) -> str | None:
    """Explain a lock still present after launch. This diagnostic is read-only.

    Linux launch may clear a verified dead local lock before starting Chrome.
    Remote locks and locks with uncertain ownership must be preserved.
    """
    if sys.platform.startswith("win"):
        return None
    lock = Path(profile) / "SingletonLock"
    try:
        target = os.readlink(lock)
    except OSError:
        return None
    host, _, pid_text = target.rpartition("-")
    if not host or not pid_text.isdigit():
        return None
    if host != socket.gethostname():
        return (f"profile 锁 {lock} 指向另一台机器 {host} 上的进程 {pid_text}。"
                "已保留异机锁，请先在该机器上确认 Chrome 是否仍在使用此配置。")
    if not _pid_alive(int(pid_text)):
        return (f"profile 锁 {lock} 指向的进程 {pid_text} 已经不存在。"
                "Linux 启动前仅在确认本机进程已退出且配置未被占用时自动清理。"
                "此锁仍存在，请检查配置占用和目录权限后重试。")
    return None


def on_site(state: dict, page_url: str) -> bool:
    """True when the tab is on the old-house page rather than about:blank."""
    from urllib.parse import urlparse

    want = urlparse(page_url)
    have = urlparse(state.get("url") or "")
    return bool(have.hostname) and have.hostname == want.hostname and have.path == want.path


def page_state(connection: CdpConnection) -> dict:
    raw = connection.evaluate(_PAGE_STATE_JS)
    if not isinstance(raw, str):
        raise SourceError("读不到页面的状态")
    return json.loads(raw)


def looks_blocked(state: dict) -> bool:
    if state.get("challenge"):
        return True
    snippet = state.get("snippet") or ""
    lowered = snippet.lower()
    return "precondition failed" in lowered or "access denied" in lowered


def read_counts(connection: CdpConnection, api_url: str | None = None) -> dict:
    """POST the yesterday endpoint from inside the tab, sharing its session."""
    raw = connection.evaluate(_FETCH_JS % json.dumps(api_url or API_URL))
    if not isinstance(raw, str):
        raise SourceError("页面里的请求没有返回内容")
    result = json.loads(raw)
    status = result.get("status")
    body = result.get("body") or ""
    if status in (401, 403, 412, 418, 429):
        raise SourceBlocked(f"会话里仍然被拦：HTTP {status}。先把浏览器窗口里的验证过掉。")
    if status != 200:
        raise SourceError(f"接口返回 HTTP {status}")
    stripped = body.lstrip()
    if not stripped.startswith(("{", "[")):
        if "$_ts" in body:
            raise SourceBlocked("会话里仍然被拦：响应是挑战页。先在浏览器窗口里过掉验证。")
        raise SourceError("接口没有返回 JSON")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SourceError("接口返回的 JSON 解析失败") from exc
    if not isinstance(payload, (dict, list)):
        raise SourceError("接口返回的不是对象")
    return payload


class BrowserTransport:
    """Drop-in replacement for UrllibTransport that reuses a live Chrome tab."""

    def __init__(
        self,
        *,
        port: int = DEFAULT_PORT,
        profile: Path = DEFAULT_PROFILE,
        login_timeout: float = 300,
        poll: float = 2.0,
        settle: float = 1.5,
        settle_polls: int = 6,
        sleep=time.sleep,
        prompt=print,
        auto_launch: bool = True,
        page_url: str | None = None,
        api_url: str | None = None,
    ) -> None:
        self.port = port
        self.profile = Path(profile)
        self.login_timeout = login_timeout
        self.poll = poll
        self.settle = settle
        self.settle_polls = settle_polls
        self.sleep = sleep
        self.prompt = prompt
        self.auto_launch = auto_launch
        self.page_url = page_url or PAGE_URL
        self.api_url = api_url or API_URL
        self.process: subprocess.Popen | None = None
        # Set while a person is expected to be working in the window. A
        # timeout then leaves the browser open for them instead of killing it.
        self.awaiting_human = False

    def _connect(self) -> CdpConnection:
        ws_url = page_websocket(self.port, new_tab_url=self.page_url)
        return CdpConnection(ws_url)

    def ensure_session(self) -> CdpConnection:
        """Attach to the tab and wait until the session can read the endpoint.

        A browser we started is stopped on any failure, except while a person
        is expected to be solving the challenge in it — closing the window
        under them would be worse than leaving it open.
        """
        try:
            return self._ensure_session()
        except BaseException:
            if not self.awaiting_human:
                self.close()
            raise

    def _ensure_session(self) -> CdpConnection:
        if not browser_running(self.port):
            if not self.auto_launch:
                raise SourceError(
                    f"{self.port} 端口上没有调试接口。先自己启动 Chrome，或去掉 --no-launch。"
                )
            self.process = launch(self.port, self.profile, url=self.page_url)

        connection = self._connect()
        state = page_state(connection)
        if not on_site(state, self.page_url):
            connection.call("Page.navigate", {"url": self.page_url})
            self.sleep(1.0)

        # A real browser often gets through the wall on its own: the challenge
        # runs, solves itself, and the page renders. Only ask a person to step
        # in when that actually failed, so a machine that needs nothing does
        # not tell you to go solve a captcha you cannot see.
        for _ in range(self.settle_polls):
            if self._ready(connection):
                return connection
            self.sleep(self.settle)

        self.awaiting_human = True
        self.prompt(
            "\n需要你在浏览器窗口里过一次验证：\n"
            f"  1. 切到那个 Chrome 窗口（端口 {self.port}）\n"
            "  2. 把页面上的验证码 / 滑块做完，直到能看到二手房成交页\n"
            f"  3. 做完就回来，这里会自动继续，最多等 {int(self.login_timeout)} 秒\n"
            "会话存在 profile 里，下次通常不用再过。\n"
        )

        deadline = time.monotonic() + self.login_timeout
        while True:
            try:
                if self._ready(connection):
                    self.awaiting_human = False
                    self.prompt("验证已通过，继续读取。\n")
                    return connection
            except (CdpError, SourceError):
                pass
            if time.monotonic() >= deadline:
                connection.close()
                raise SourceBlocked(
                    f"等了 {int(self.login_timeout)} 秒还没过验证。\n"
                    "浏览器窗口留着不关，过完验证重跑同一条命令即可；\n"
                    "或者用 `python3 -m huchai import --deals 套数 --date YYYY-MM-DD` 手录。"
                )
            self.sleep(self.poll)

    def _ready(self, connection: CdpConnection) -> bool:
        state = page_state(connection)
        if looks_blocked(state):
            return False
        if not on_site(state, self.page_url):
            return False
        try:
            read_counts(connection, self.api_url)
            return True
        except SourceBlocked:
            return False
        except SourceError:
            return False

    def fetch_yesterday(self) -> dict:
        refuse_in_ci()
        connection = self.ensure_session()
        try:
            return read_counts(connection, self.api_url)
        finally:
            connection.close()
            self.close()

    def close(self) -> None:
        """Stop the Chrome we started, if we started one. Leaves a manual one alone."""
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def login(port: int = DEFAULT_PORT, profile: Path = DEFAULT_PROFILE, timeout: float = 300) -> int:
    """Open the window, wait for you to clear the challenge, then keep the profile."""
    refuse_in_ci()
    transport = BrowserTransport(port=port, profile=profile, login_timeout=timeout)
    connection = transport.ensure_session()
    try:
        payload = read_counts(connection, transport.api_url)
    finally:
        connection.close()
    print(f"会话可用。刚才读到 {json.dumps(payload, ensure_ascii=False)[:200]}")
    print(f"profile 存在 {profile}，下次直接跑 `python3 -m huchai crawl --browser`。")
    return 0
