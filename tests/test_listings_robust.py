from __future__ import annotations

import datetime as dt
import json
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path

from huchai import cdp
from huchai.errors import SourceError
from huchai.listings_crawl import (
    Checkpoint,
    ChromeListingSource,
    CrawlInterrupted,
    ListingRow,
    Plate,
    WaitPolicy,
    collect_query,
    crawl_plates,
    fetch_clear,
    fetch_with_retry,
    parse_listing_document,
)


def listing_html(rows, total=None) -> str:
    parts = [
        "<html><body><table><tr>",
        "<th>房屋坐落</th><th>房型</th><th>朝向</th><th>总楼层</th><th>面积</th>",
        "</tr>",
    ]
    for address, layout, orientation, floors, area in rows:
        parts.append(
            f"<tr><td>{address}</td><td>{layout}</td><td>{orientation}</td>"
            f"<td>{floors}</td><td>{area}</td></tr>"
        )
    parts.append("</table>")
    if total is not None:
        parts.append(f"<p>共 {total} 条</p>")
    parts.append("</body></html>")
    return "".join(parts)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def policy(clock: Clock | None = None):
    c = clock or Clock()
    return WaitPolicy(
        mode="wait",
        timeout=5,
        poll=0.01,
        settle=0,
        settle_polls=0,
        sleep=c.sleep,
        clock=c,
        prompt=lambda _m: None,
    )


class RetrySource:
    def __init__(self, script):
        self.script = list(script)
        self.reconnects = 0

    def fetch(self, _t, _p):
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def reconnect(self):
        self.reconnects += 1


class GateFetchSource:
    def __init__(self, blocked):
        self.blocked = blocked
        self.human = 0
        self.waits = 0

    def fetch(self, _t, _p):
        raise TimeoutError("timed out")

    def reconnect(self):
        return None

    def page_blocked(self):
        return self.blocked

    def request_human_query(self, _label):
        self.human += 1

    def wait_human_submitted(self, _policy):
        self.waits += 1

    def screenshot(self):
        return "/tmp/x.png"


class SeqSource:
    def __init__(self, pages, fail_page=None):
        self.pages = dict(pages)
        self.fail_page = fail_page
        self.calls = []
        self.reconnects = 0

    def fetch(self, _label, page):
        self.calls.append(page)
        if self.fail_page == page:
            raise TimeoutError("timed out")
        return 200, self.pages[page]

    def reconnect(self):
        self.reconnects += 1

    def page_blocked(self):
        return False

    def screenshot(self):
        return "/tmp/x.png"


class FakeConn:
    def __init__(self, url):
        self.url = url
        self.calls = []
        self.evals = []

    def call(self, method, params=None):
        self.calls.append((method, params or {}))
        if method == "Page.navigate":
            self.url = params["url"]
        return {}

    def evaluate(self, expr, await_promise=True):
        self.evals.append((expr, await_promise))
        if "document.documentElement" in expr:
            return json.dumps({"url": self.url, "title": "标题", "html": "<html></html>"})
        if "querySelector('#district')" in expr:
            return True
        if "return JSON.stringify({" in expr:
            return json.dumps({"district": True, "region": True, "time": True})
        return True


class RobustTests(unittest.TestCase):
    def test_fetch_with_retry_and_not_retry_source_error(self):
        clock = Clock()
        p = policy(clock)
        src = RetrySource([TimeoutError("x"), (200, "ok")])
        status, body = fetch_with_retry(src, "1个月", 1, p, log=lambda _m: None)
        self.assertEqual((status, body), (200, "ok"))
        self.assertEqual(clock.sleeps, [2.0])
        self.assertEqual(src.reconnects, 1)

        src2 = RetrySource([TimeoutError("x"), TimeoutError("y"), TimeoutError("z")])
        with self.assertRaises(Exception):
            fetch_with_retry(src2, "1个月", 1, p, log=lambda _m: None)
        self.assertEqual(src2.reconnects, 2)

        src3 = RetrySource([SourceError("bad")])
        with self.assertRaises(SourceError):
            fetch_with_retry(src3, "1个月", 1, p, log=lambda _m: None)
        self.assertEqual(src3.reconnects, 0)

    def test_fetch_clear_interrupted_or_gate(self):
        p = policy(Clock())
        src = GateFetchSource(blocked=False)
        with self.assertRaises(CrawlInterrupted):
            fetch_clear(src, "1个月", 3, p, log=lambda _m: None)

        class GateThenReady(GateFetchSource):
            def __init__(self):
                super().__init__(blocked=True)
                self._fails = 0

            def fetch(self, _t, _p):
                if self._fails < 3:
                    self._fails += 1
                    raise TimeoutError("x")
                return 200, json.dumps({"htmlView": listing_html([("甲1", "一室", "南", "6", "50")], total=1)}, ensure_ascii=False)

        src2 = GateThenReady()
        body = fetch_clear(src2, "1个月", 1, replace(p, timeout=600), log=lambda _m: None)
        self.assertIn("甲1", body)
        self.assertEqual(src2.human, 1)
        self.assertEqual(src2.waits, 1)

    def test_checkpoint_roundtrip_and_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            plate = Plate("p1", "板块", "slug")
            now = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
            cp = Checkpoint(Path(tmp), query_date="2026-12-04", plate=plate, time_label="1个月", now=lambda: now)
            rows = [ListingRow("A", "一室", "南", "6", "50")]
            cp.save(rows, total=1, next_page=2, complete=False)
            loaded = cp.load()
            self.assertIsNotNone(loaded)
            self.assertEqual(len(loaded["rows"]), 1)

            stale = Checkpoint(
                Path(tmp),
                query_date="2026-12-04",
                plate=plate,
                time_label="1个月",
                now=lambda: now + dt.timedelta(hours=13),
            )
            self.assertIsNone(stale.load())

            other = Checkpoint(Path(tmp), query_date="2026-12-05", plate=plate, time_label="1个月", now=lambda: now)
            self.assertIsNone(other.load())

            bad = cp.path
            bad.write_text("{bad json", encoding="utf-8")
            self.assertIsNone(cp.load())

    def test_collect_query_resume_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            plate = Plate("p1", "板块", "slug")
            now = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
            cp = Checkpoint(Path(tmp), query_date="2026-12-04", plate=plate, time_label="1个月", now=lambda: now)

            page1 = json.dumps({"htmlView": listing_html([(f"A{i}", "一室", "南", "6", "50") for i in range(1, 11)], total=25)})
            page2 = json.dumps({"htmlView": listing_html([(f"B{i}", "一室", "南", "6", "50") for i in range(1, 11)], total=25)})
            page3 = json.dumps({"htmlView": listing_html([(f"C{i}", "一室", "南", "6", "50") for i in range(1, 6)], total=25)})
            src1 = SeqSource({1: page1, 2: page2, 3: page3}, fail_page=3)
            with self.assertRaises(CrawlInterrupted):
                collect_query(src1, "1个月", policy(Clock()), plate_name=plate.name, checkpoint=cp, log=lambda _m: None)
            state = cp.load()
            self.assertEqual(state["next_page"], 3)
            self.assertEqual(len(state["rows"]), 20)

            src2 = SeqSource({3: page3})
            rows = collect_query(src2, "1个月", policy(Clock()), plate_name=plate.name, checkpoint=cp, log=lambda _m: None)
            self.assertEqual(len(rows), 25)
            self.assertEqual(src2.calls, [3])

            cp.save(rows, total=25, next_page=4, complete=True)
            src3 = SeqSource({1: page1})
            rows2 = collect_query(src3, "1个月", policy(Clock()), plate_name=plate.name, checkpoint=cp, log=lambda _m: None)
            self.assertEqual(len(rows2), 25)
            self.assertEqual(src3.calls, [])

    def test_crawl_plates_checkpoint_keep_or_discard(self):
        class S:
            def __init__(self):
                self.plate = "slug"
                self.human_queries = 0

            def start(self, _p):
                return None

            def close(self):
                return None

            def set_plate(self, plate):
                self.plate = plate

            def fetch(self, t, p):
                html = listing_html([("曹杨五村1号", "二室", "南", "6", "50")], total=1)
                if t == "3个月":
                    html = listing_html(
                        [("曹杨五村1号", "二室", "南", "6", "50"), ("曹杨五村2号", "二室", "南", "6", "51")], total=2
                    )
                return 200, json.dumps({"htmlView": html})

            def request_human_query(self, _t):
                self.human_queries += 1

            def wait_human_submitted(self, _p):
                return None

            def reconnect(self):
                return None

            def page_blocked(self):
                return False

            def screenshot(self):
                return "/tmp/x.png"

        plate = Plate("614bbaf257063723", "曹杨板块", "caoyang")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cpdir = root / "cp"
            src = S()
            crawl_plates(root, src, [plate], policy=policy(Clock()), query_date="2026-12-04", dry_run=True, checkpoint_dir=cpdir, log=lambda _m: None)
            self.assertTrue(any(cpdir.glob("*.json")))
            self.assertFalse((root / "data" / "listings").exists())

            src2 = S()
            crawl_plates(root, src2, [plate], policy=policy(Clock()), query_date="2026-12-04", dry_run=False, checkpoint_dir=cpdir, log=lambda _m: None)
            self.assertFalse(any(cpdir.glob("*.json")))

    def test_page_websocket_prefer(self):
        old = cdp.http_json
        calls = []

        def fake(port, path, method="GET", timeout=5):
            calls.append((path, method))
            if path == "/json/list":
                return [
                    {"type": "page", "url": "https://x.example", "webSocketDebuggerUrl": "ws://x"},
                    {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://blank"},
                    {"type": "page", "url": "https://www.fangdi.com.cn/old_house/old_house.html", "webSocketDebuggerUrl": "ws://fangdi"},
                ]
            raise AssertionError(path)

        try:
            cdp.http_json = fake
            self.assertEqual(
                cdp.page_websocket(9222, new_tab_url="https://n", prefer_host="fangdi.com.cn"),
                "ws://fangdi",
            )
            self.assertEqual(cdp.page_websocket(9222, new_tab_url="https://n"), "ws://blank")
        finally:
            cdp.http_json = old

    def test_chrome_source_request_human_query_navigation_and_js(self):
        src = ChromeListingSource(launch_browser=False)
        src.connection = FakeConn("https://www.fangdi.com.cn/old_house/old_house.html")
        src.request_human_query("1个月")
        self.assertEqual(src.connection.evals, [])
        self.assertEqual(src.human_queries, 0)
        src.wait_policy = WaitPolicy(mode="wait")
        src.request_human_query("1个月")
        nav_calls = [m for m in src.connection.calls if m[0] == "Page.navigate"]
        self.assertEqual(len(nav_calls), 0)

        src2 = ChromeListingSource(launch_browser=False)
        src2.connection = FakeConn("https://www.fangdi.com.cn/old_house/old_house_list.html")
        src2.wait_policy = WaitPolicy(mode="wait")
        src2.request_human_query("1个月")
        nav_calls2 = [m for m in src2.connection.calls if m[0] == "Page.navigate"]
        self.assertEqual(len(nav_calls2), 1)
        exprs = [e[0] for e in src2.connection.evals]
        prefill = [e for e in exprs if "lay-value" in e][-1]
        self.assertIn("lay-value", prefill)
        self.assertNotIn("check_input", prefill)
        self.assertNotIn("imgVerify", prefill)
        self.assertTrue(any("【爬虫窗口】" in e for e in exprs))

    def test_log_lines_carry_plate_and_page_totals(self):
        lines = []
        page1 = json.dumps({"htmlView": listing_html([(f"A{i}", "一室", "南", "6", "50") for i in range(1, 11)], total=14)}, ensure_ascii=False)
        page2 = json.dumps({"htmlView": listing_html([(f"B{i}", "一室", "南", "6", "50") for i in range(1, 5)], total=14)}, ensure_ascii=False)
        rows = collect_query(SeqSource({1: page1, 2: page2}), "3个月", policy(Clock()), plate_name="长征板块", log=lines.append)
        self.assertEqual(len(rows), 14)
        self.assertTrue(any("[长征板块] 3个月 第 1/2 页" in line and "累计 10/14" in line for line in lines), lines)
        self.assertTrue(any("[长征板块] 3个月 共 14 条" in line for line in lines), lines)

    def test_resume_with_changed_total_restarts_from_page_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            plate = Plate("p1", "板块", "slug")
            now = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
            cp = Checkpoint(Path(tmp), query_date="2026-12-04", plate=plate, time_label="1个月", now=lambda: now)
            old_rows = [ListingRow(f"X{i}", "一室", "南", "6", "50") for i in range(10)]
            cp.save(old_rows, total=15, next_page=2, complete=False)
            page1 = json.dumps({"htmlView": listing_html([(f"A{i}", "一室", "南", "6", "50") for i in range(1, 11)], total=16)}, ensure_ascii=False)
            page2 = json.dumps({"htmlView": listing_html([(f"B{i}", "一室", "南", "6", "50") for i in range(1, 7)], total=16)}, ensure_ascii=False)
            src = SeqSource({1: page1, 2: page2})
            rows = collect_query(src, "1个月", policy(Clock()), plate_name="板块", checkpoint=cp, log=lambda _m: None)
            self.assertEqual(len(rows), 16)
            self.assertEqual(src.calls, [2, 1, 2])
            self.assertTrue(all(not row.address.startswith("X") for row in rows))

    def test_crawl_plates_propagates_interruption_and_keeps_checkpoint(self):
        class Dead:
            human_queries = 0

            def set_plate(self, _plate):
                return None

            def fetch(self, _t, _p):
                raise TimeoutError("timed out")

            def reconnect(self):
                return None

            def page_blocked(self):
                return False

            def screenshot(self):
                return "/tmp/x.png"

        plate = Plate("614bbaf257063723", "曹杨板块", "caoyang")
        with tempfile.TemporaryDirectory() as tmp:
            cpdir = Path(tmp) / "cp"
            lines = []
            with self.assertRaises(CrawlInterrupted):
                crawl_plates(Path(tmp), Dead(), [plate], policy=policy(Clock()), query_date="2026-12-04", dry_run=True, checkpoint_dir=cpdir, log=lines.append)
            self.assertTrue(any(str(cpdir) in line for line in lines))
            self.assertFalse((Path(tmp) / "data").exists())


if __name__ == "__main__":
    unittest.main()
