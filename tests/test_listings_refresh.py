from __future__ import annotations

import inspect
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from unittest.mock import Mock, patch

from huchai.cli import main
from huchai.errors import SourceBlocked
from huchai.listings_crawl import (
    CAPTCHA_WAITING,
    ENTRY_URL,
    REFRESH_BACKOFFS,
    ChromeListingSource,
    WaitPolicy,
    _FORM_JS,
    interpret_form,
    run_listings,
    wait_until_ready,
    crawl_plates,
    fetch_clear,
    resolve_plates,
)

STALE = (400, "\r\n\r\n\r\n")
ENTRY_HTML = (
    "<html><head><title>网上房地产</title></head><body><h1>房源查询</h1>"
    "<label>验证码：</label><input name='check_input'/><img id='imgVerify'/></body></html>"
)
CHALLENGE_HTML = "<html><head><script>$_ts=window['$_ts'];</script></head><body></body></html>"


def listing_body(rows) -> str:
    cells = "".join(
        f"<tr><td>{a}</td><td>{b}</td><td>{c}</td><td>{d}</td><td>{e}</td></tr>" for a, b, c, d, e in rows
    )
    html = (
        "<table><tr><th>房屋坐落</th><th>房型</th><th>朝向</th><th>总楼层</th><th>面积</th></tr>"
        f"{cells}</table><p>共 {len(rows)} 条</p>"
    )
    return json.dumps({"htmlView": html}, ensure_ascii=False)


READY = (200, listing_body([("曹杨五村1号", "二室", "南", "6", "50")]))


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def policy(mode="wait", prompts=None, clock=None):
    c = clock or Clock()
    return WaitPolicy(
        mode=mode,
        timeout=10,
        poll=1,
        settle=0,
        settle_polls=0,
        sleep=c.sleep,
        clock=c,
        prompt=(prompts.append if prompts is not None else (lambda _m: None)),
    )


class RefreshSource:
    def __init__(self, responses, refresh_ok=True):
        self.responses = list(responses)
        self.refresh_ok = refresh_ok
        self.auto_refreshes = 0
        self.human_queries = 0
        self.events = []

    def fetch(self, _label, _page):
        item = self.responses.pop(0)
        self.events.append(("fetch", item[0]))
        return item

    def refresh_session(self, _policy):
        self.auto_refreshes += 1
        self.events.append("refresh")
        return self.refresh_ok

    def request_human_query(self, _label):
        self.human_queries += 1
        self.events.append("human")

    def wait_human_submitted(self, _policy):
        self.events.append("wait")

    def reconnect(self):
        return None

    def page_blocked(self):
        return False

    def screenshot(self):
        self.events.append("shot")
        return "/tmp/shot.png"


class FetchClearRefreshTests(unittest.TestCase):
    def test_stale_session_recovers_by_reopening_the_entry_page_without_a_person(self):
        source = RefreshSource([STALE, READY])
        prompts = []
        lines = []
        body = fetch_clear(source, "1个月", 3, policy(prompts=prompts), log=lines.append)
        self.assertIn("曹杨五村1号", body)
        self.assertEqual(source.events, [("fetch", 400), "refresh", ("fetch", 200)])
        self.assertEqual(source.human_queries, 0)
        self.assertNotIn(CAPTCHA_WAITING, prompts)
        self.assertTrue(any("HTTP 400" in line and "不需要验证码" in line for line in lines), lines)

    def test_412_and_backoff_grows_between_reopens(self):
        clock = Clock()
        source = RefreshSource([(412, "blocked"), STALE, READY])
        fetch_clear(source, "3个月", 1, policy(clock=clock), log=lambda _m: None)
        self.assertEqual(source.auto_refreshes, 2)
        self.assertEqual(clock.sleeps[:2], list(REFRESH_BACKOFFS[:2]))
        self.assertEqual(source.human_queries, 0)

    def test_person_only_after_every_reopen_is_still_rejected(self):
        responses = [STALE] * (1 + len(REFRESH_BACKOFFS)) + [READY]
        source = RefreshSource(responses)
        prompts = []
        body = fetch_clear(source, "1个月", 1, policy(prompts=prompts), log=lambda _m: None)
        self.assertIn("曹杨五村1号", body)
        self.assertEqual(source.auto_refreshes, len(REFRESH_BACKOFFS))
        self.assertEqual(source.human_queries, 1)
        self.assertIn(CAPTCHA_WAITING, prompts)
        first_human = source.events.index("human")
        self.assertEqual(source.events[first_human - 1], ("fetch", 400))

    def test_reopened_page_that_shows_a_challenge_goes_straight_to_the_person(self):
        source = RefreshSource([STALE, READY], refresh_ok=False)
        fetch_clear(source, "1个月", 1, policy(), log=lambda _m: None)
        self.assertEqual(source.auto_refreshes, 1)
        self.assertEqual(source.events[:3], [("fetch", 400), "refresh", "human"])

    def test_exit_defaults(self):
        self.assertEqual(WaitPolicy().mode, "exit")
        self.assertEqual(inspect.signature(run_listings).parameters["captcha"].default, "exit")
        with patch("huchai.listings_crawl.run_listings", return_value=0) as run:
            self.assertEqual(main(["listings", "--browser"]), 0)
            self.assertEqual(run.call_args.kwargs["captcha"], "exit")

    def test_exit_stops_during_settle_on_first_challenge(self):
        clock = Clock()
        classify = Mock(side_effect=["captcha", "ready"])
        fail = Mock(return_value="shot.png")
        with self.assertRaisesRegex(SourceBlocked, "shot.png"):
            wait_until_ready(classify, WaitPolicy(sleep=clock.sleep), self.fail, fail)
        classify.assert_called_once_with()
        fail.assert_called_once_with()
        self.assertEqual(clock.sleeps, [])

    def test_exit_mode_stops_without_reopening(self):
        for response in (STALE, (412, ""), (200, CHALLENGE_HTML), (200, "")):
            with self.subTest(response=response):
                source = RefreshSource([response, READY])
                clock = Clock()
                with self.assertRaisesRegex(SourceBlocked, "/tmp/shot.png"):
                    fetch_clear(source, "1个月", 1, policy(mode="exit", clock=clock))
                self.assertEqual(source.events, [("fetch", response[0]), "shot"])
                self.assertEqual(source.auto_refreshes, 0)
                self.assertEqual(clock.sleeps, [])

    def test_form_excludes_check_input_before_reading_values(self):
        self.assertLess(_FORM_JS.index("check_input"), _FORM_JS.index("el.value"))
        self.assertLess(_FORM_JS.index("queryNames.includes"), _FORM_JS.index("el.value"))
        field = {"tag": "input", "name": "CHECK_INPUT", "value": "1个月"}
        self.assertEqual(interpret_form([field]), interpret_form([]))

    def test_crawl_plates_reports_reopens_and_zero_codes(self):
        caoyang = resolve_plates("614bbaf257063723")[0]
        one = listing_body([("曹杨五村1号", "二室", "南", "6", "50")])
        three = listing_body([("曹杨五村1号", "二室", "南", "6", "50"), ("曹杨五村2号", "二室", "南", "6", "51")])
        source = RefreshSource([STALE, (200, one), STALE, (200, three)])
        source.set_plate = lambda _plate: None
        lines = []
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = crawl_plates(
                Path(tmp), source, [caoyang], policy=policy(), query_date="2026-12-12", dry_run=True, log=lines.append
            )
        self.assertEqual(code, 0)
        self.assertIn("本次自动重开查询页 2 次（不需要验证码）", lines)
        self.assertIn("本次人工验证码 0 次", lines)


class ScriptedConn:
    """Answers the document probe from a list of (url, html), then repeats the last."""

    def __init__(self, url, pages):
        self.url = url
        self.pages = list(pages)
        self.calls = []

    def call(self, method, params=None):
        self.calls.append((method, params or {}))
        if method == "Page.navigate":
            self.url = params["url"]
        return {}

    def evaluate(self, expr, await_promise=True):
        if "document.documentElement" in expr:
            html = self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
            return json.dumps({"url": self.url, "title": "", "html": html})
        return True


class ChromeRefreshTests(unittest.TestCase):
    def source(self, pages):
        src = ChromeListingSource(launch_browser=False)
        src.connection = ScriptedConn(ENTRY_URL, pages)
        return src

    def navigations(self, src):
        return [params["url"] for method, params in src.connection.calls if method == "Page.navigate"]

    def test_reloads_even_when_already_on_the_entry_page(self):
        src = self.source([ENTRY_HTML])
        clock = Clock()
        self.assertTrue(src.refresh_session(policy(clock=clock)))
        self.assertEqual(self.navigations(src), [ENTRY_URL])
        self.assertEqual(src.auto_refreshes, 1)

    def test_brief_ts_interstitial_is_not_a_person_challenge(self):
        src = self.source([CHALLENGE_HTML, CHALLENGE_HTML, ENTRY_HTML])
        self.assertTrue(src.refresh_session(policy()))

    def test_exit_skips_challenge_grace(self):
        src = self.source([CHALLENGE_HTML, ENTRY_HTML])
        clock = Clock()
        self.assertFalse(src.refresh_session(policy(mode="exit", clock=clock)))
        self.assertEqual(clock.sleeps, [1.0])  # Initial navigation poll only.

    def test_challenge_that_stays_is_handed_to_the_person(self):
        src = self.source([CHALLENGE_HTML])
        clock = Clock()
        self.assertFalse(src.refresh_session(policy(clock=clock)))
        self.assertLess(clock.now, 60)

    def test_page_that_never_loads_gives_up(self):
        src = self.source(["<html></html>"])
        src.connection.url = "about:blank"

        def nav(method, params=None):
            src.connection.calls.append((method, params or {}))
            return {}

        src.connection.call = nav
        clock = Clock()
        self.assertFalse(src.refresh_session(policy(clock=clock)))
        self.assertGreaterEqual(clock.now, 60)

    def test_refresh_never_touches_the_image_code(self):
        src = self.source([ENTRY_HTML])
        seen = []
        original = src.connection.evaluate

        def spy(expr, await_promise=True):
            seen.append(expr)
            return original(expr, await_promise)

        src.connection.evaluate = spy
        src.refresh_session(policy())
        joined = "\n".join(seen)
        self.assertNotIn("check_input", joined)
        self.assertNotIn("imgVerify", joined)
        self.assertNotIn("checkVerify", joined)


if __name__ == "__main__":
    unittest.main()
