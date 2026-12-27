"""Regression tests for the 2026-12-13 普陀 crawl failures (handoff E1, E2, E3, E5, E6).

Everything here is offline: fake sources, fake CDP connections, a fake Chrome
binary. Nothing talks to fangdi.com.cn.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from huchai import browser as browser_module
from huchai import cdp
from huchai.cdp import CdpConnection, CdpError, CdpTimeout
from huchai.errors import SourceError
from huchai.listings_crawl import (
    ENTRY_URL,
    FETCH_TIMEOUT,
    MAX_RELAUNCHES,
    SHANGHAI,
    BrowserLost,
    Checkpoint,
    ChromeListingSource,
    CrawlInterrupted,
    ListingRow,
    PageFetchTimeout,
    Plate,
    WaitPolicy,
    _post_expression,
    collect_query,
    crawl_plates,
    fetch_with_retry,
    parse_listing_document,
    timestamped,
    total_drift_ok,
)

PLATE = Plate("614bbaf257063723", "曹杨板块", "caoyang")
ENTRY_HTML = (
    "<html><head><title>网上房地产</title></head><body><h1>房源查询</h1>"
    "<label>验证码：</label><input name='check_input'/><img id='imgVerify'/></body></html>"
)


def site_html(rows, total=None) -> str:
    """The list fragment as the site writes it, total inside <i>."""
    cells = "".join(
        f"<tr><td>{a}</td><td>{b}</td><td>{c}</td><td>{d}</td><td>{e}</td></tr>" for a, b, c, d, e in rows
    )
    html = (
        "<table><tr><th>房屋坐落</th><th>房型</th><th>朝向</th><th>总楼层</th><th>面积</th></tr>"
        f"{cells}</table>"
    )
    if total is not None:
        html += f'<span class="page_total_counts">显示记录共<i>{total}</i>条</span>'
    return html


def page_rows(page: int, count: int = 10, prefix: str = "") -> list[tuple]:
    return [(f"{prefix}路{page}弄{i}号", "二室", "南", "6", f"{50 + i}") for i in range(count)]


def page_body(page: int, total=None, count: int = 10, prefix: str = "") -> str:
    return json.dumps({"htmlView": site_html(page_rows(page, count, prefix), total)}, ensure_ascii=False)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def policy() -> WaitPolicy:
    clock = Clock()
    return WaitPolicy(
        mode="exit",
        timeout=5,
        poll=0.01,
        settle=0,
        settle_polls=0,
        sleep=clock.sleep,
        clock=clock,
        prompt=lambda _m: None,
    )


class PagedSource:
    """Serves page bodies by number; past the last page it repeats ``clamp_to``."""

    def __init__(self, pages: dict, clamp_to: int | None = None):
        self.pages = dict(pages)
        self.clamp_to = clamp_to
        self.calls: list[tuple[str, int]] = []
        self.reconnects = 0
        self.plate = None

    def set_plate(self, plate):
        self.plate = plate

    def fetch(self, label, page):
        self.calls.append((label, page))
        if page in self.pages:
            return 200, self.pages[page]
        if self.clamp_to is not None:
            return 200, self.pages[self.clamp_to]
        return 200, json.dumps({"htmlView": site_html([])})

    def reconnect(self):
        self.reconnects += 1

    def page_blocked(self):
        return False

    def screenshot(self):
        return "/tmp/x.png"


class TotalParsingTests(unittest.TestCase):
    def test_total_inside_i_tag_is_read(self):
        rows, total = parse_listing_document(page_body(1, total=260))
        self.assertEqual(len(rows), 10)
        self.assertEqual(total, 260)

    def test_plain_and_spaced_totals_still_parse(self):
        self.assertEqual(parse_listing_document("<table></table><p>共 5 条</p>")[1], 5)
        self.assertEqual(parse_listing_document("<p>显示记录共 <i> 42 </i> 条</p>")[1], 42)
        self.assertEqual(parse_listing_document("<p>共<b><i>7</i></b>条</p>")[1], 7)

    def test_floor_text_is_not_a_total(self):
        self.assertIsNone(parse_listing_document("<p>共6层</p>")[1])


class LastPageTests(unittest.TestCase):
    def test_stated_total_ends_on_page_26_without_asking_for_page_27(self):
        pages = {page: page_body(page, total=260) for page in range(1, 27)}
        source = PagedSource(pages, clamp_to=26)
        rows = collect_query(source, "1个月", policy(), log=lambda _m: None)
        self.assertEqual(len(rows), 260)
        self.assertEqual([page for _label, page in source.calls], list(range(1, 27)))

    def test_no_total_and_page_27_repeats_page_26_ends_with_260_rows(self):
        pages = {page: page_body(page) for page in range(1, 27)}
        source = PagedSource(pages, clamp_to=26)
        lines: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            cp = Checkpoint(Path(tmp), query_date="2026-12-13", plate=PLATE, time_label="1个月")
            rows = collect_query(source, "1个月", policy(), log=lines.append, plate_name="长征板块", checkpoint=cp)
            state = cp.load()
        self.assertEqual(len(rows), 260)
        self.assertEqual(len(set(row.identity() for row in rows)), 260)
        self.assertEqual([page for _label, page in source.calls], list(range(1, 29)))
        self.assertTrue(any("第 27、28 页都与第 26 页相同" in line and "末页正好 10 行" in line for line in lines), lines)
        self.assertTrue(state["complete"])
        self.assertEqual(len(state["rows"]), 260)

    def test_mid_run_repeat_still_fails(self):
        pages = {page: page_body(page) for page in range(1, 11)}
        pages[5] = pages[4]
        source = PagedSource(pages)
        lines: list[str] = []
        with self.assertRaises(SourceError) as caught:
            collect_query(source, "3个月", policy(), log=lines.append)
        self.assertIn("第 5 页与上一页相同", str(caught.exception))
        self.assertTrue(any("第 6 页又不同" in line for line in lines), lines)

    def test_repeat_with_a_stated_total_still_fails(self):
        pages = {page: page_body(page, total=50) for page in range(1, 6)}
        pages[3] = pages[2]
        with self.assertRaises(SourceError):
            collect_query(PagedSource(pages), "1个月", policy(), log=lambda _m: None)

    def test_second_page_repeating_the_first_is_not_taken_as_the_end(self):
        # One page seen proves nothing about the pager: a page parameter that the
        # site ignores looks exactly like this.
        source = PagedSource({1: page_body(1)}, clamp_to=1)
        with self.assertRaises(SourceError):
            collect_query(source, "1个月", policy(), log=lambda _m: None)

    def test_resumed_first_page_is_compared_with_the_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            cp = Checkpoint(Path(tmp), query_date="2026-12-13", plate=PLATE, time_label="3个月")
            saved = [ListingRow(*row) for page in (1, 2) for row in page_rows(page)]
            cp.save(saved, total=40, next_page=3, complete=False)
            source = PagedSource({3: page_body(2, total=40)})
            with self.assertRaises(SourceError) as caught:
                collect_query(source, "3个月", policy(), log=lambda _m: None, checkpoint=cp)
        self.assertIn("第 3 页与上一页相同", str(caught.exception))
        self.assertEqual(source.calls, [("3个月", 3)])

    def test_resume_at_the_end_without_total_finishes_from_the_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            cp = Checkpoint(Path(tmp), query_date="2026-12-13", plate=PLATE, time_label="3个月")
            saved = [ListingRow(*row) for page in range(1, 41) for row in page_rows(page)]
            cp.save(saved, total=None, next_page=41, complete=False)
            source = PagedSource({40: page_body(40)}, clamp_to=40)
            rows = collect_query(source, "3个月", policy(), log=lambda _m: None, checkpoint=cp)
            self.assertTrue(cp.load()["complete"])
        self.assertEqual(len(rows), 400)
        self.assertEqual([page for _label, page in source.calls], [41, 42])


def drift_pages(counts_and_totals) -> dict:
    """{page: body} from [(row_count, stated_total), ...] starting at page 1."""
    return {
        page: page_body(page, total=total, count=count)
        for page, (count, total) in enumerate(counts_and_totals, start=1)
    }


class TotalDriftTests(unittest.TestCase):
    def test_tolerance_is_five_percent_inclusive(self):
        cases = [
            (200, 210, True),
            (200, 190, True),
            (200, 211, False),
            (200, 189, False),
            (20, 21, True),
            (19, 20, False),
            (0, 0, True),
            (0, 1, False),
        ]
        for initial, current, expected in cases:
            with self.subTest(initial=initial, current=current):
                self.assertIs(total_drift_ok(initial, current), expected)

    def test_small_growth_continues_and_ends_on_the_latest_total(self):
        # 100 listed at page 1; 4 new ones appear from page 3 on (4%).
        pages = drift_pages([(10, 100), (10, 100)] + [(10, 104)] * 8 + [(4, 104)])
        source = PagedSource(pages)
        lines: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            cp = Checkpoint(Path(tmp), query_date="2026-12-13", plate=PLATE, time_label="3个月")
            rows = collect_query(source, "3个月", policy(), log=lines.append, plate_name="曹杨板块", checkpoint=cp)
            saved = json.loads(cp.path.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 104)
        self.assertEqual([page for _label, page in source.calls], list(range(1, 12)))
        self.assertTrue(
            any("第 3 页总条数从 100 变成 104" in line and "+4.00%" in line and "继续翻页" in line for line in lines),
            lines,
        )
        self.assertTrue(any("第 11/11 页 4 行（累计 104/104）" in line for line in lines), lines)
        self.assertTrue(any("抓取中总条数变过（100 → 104）" in line for line in lines), lines)
        self.assertEqual((saved["complete"], saved["total"], saved["initial_total"]), (True, 104, 100))

    def test_exactly_five_percent_still_continues(self):
        pages = drift_pages([(10, 200)] + [(10, 210)] * 20)
        rows = collect_query(PagedSource(pages), "1个月", policy(), log=lambda _m: None)
        self.assertEqual(len(rows), 210)

    def test_shrink_with_a_skipped_row_ends_within_tolerance(self):
        # Two listings withdrawn after page 2: the stated total drops to 98 and one
        # row slides past the pager, so 97 rows are read. 3% off the first total.
        pages = drift_pages([(10, 100), (10, 100)] + [(10, 98)] * 7 + [(7, 98)])
        lines: list[str] = []
        rows = collect_query(PagedSource(pages), "1个月", policy(), log=lines.append)
        self.assertEqual(len(rows), 97)
        self.assertTrue(any("实际收集 97 条" in line and "-3.00%" in line for line in lines), lines)

    def test_more_than_five_percent_stops_the_window_and_keeps_progress(self):
        pages = drift_pages([(10, 200), (10, 200), (10, 211)])
        source = PagedSource(pages)
        with tempfile.TemporaryDirectory() as tmp:
            cp = Checkpoint(Path(tmp), query_date="2026-12-13", plate=PLATE, time_label="3个月")
            with self.assertRaises(SourceError) as caught:
                collect_query(source, "3个月", policy(), log=lambda _m: None, checkpoint=cp)
            state = cp.load()
        message = str(caught.exception)
        self.assertIn("第 3 页总条数从 200 变成 211", message)
        self.assertIn("+5.50%", message)
        self.assertIn("超过 5%", message)
        self.assertIn("不写文件", message)
        self.assertEqual([page for _label, page in source.calls], [1, 2, 3])
        self.assertEqual((state["next_page"], len(state["rows"]), state["complete"]), (3, 20, False))

    def test_drift_is_measured_from_the_first_total_not_the_last(self):
        # 100 → 104 is fine, 104 → 106 is under 2% on its own but 6% from 100.
        pages = drift_pages([(10, 100), (10, 104), (10, 106)])
        with self.assertRaises(SourceError) as caught:
            collect_query(PagedSource(pages), "1个月", policy(), log=lambda _m: None)
        self.assertIn("总条数从 100 变成 106", str(caught.exception))

    def test_row_count_too_far_from_the_first_total_still_fails(self):
        # Total 100 → 96 is tolerated, but only 94 rows arrive: 6% short of 100.
        pages = drift_pages([(10, 100)] + [(10, 96)] * 8 + [(4, 96)])
        with self.assertRaises(SourceError) as caught:
            collect_query(PagedSource(pages), "1个月", policy(), log=lambda _m: None)
        self.assertIn("实际收集 94 条", str(caught.exception))

    def test_resume_keeps_the_first_total_as_the_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            cp = Checkpoint(Path(tmp), query_date="2026-12-13", plate=PLATE, time_label="3个月")
            saved = [ListingRow(*row) for page in (1, 2) for row in page_rows(page)]
            cp.save(saved, total=104, next_page=3, complete=False, initial_total=100)
            pages = {3: page_body(3, total=104), 4: page_body(4, total=106)}
            with self.assertRaises(SourceError) as caught:
                collect_query(PagedSource(pages), "3个月", policy(), log=lambda _m: None, checkpoint=cp)
        self.assertIn("总条数从 100 变成 106", str(caught.exception))

    def test_large_drift_fails_only_that_plate(self):
        plates = [PLATE, Plate("0abba635c472ca8c", "长风板块", "changfeng")]

        class PerPlate(PagedSource):
            def fetch(self, label, page):
                self.calls.append((self.plate.slug, label, page))
                if self.plate.slug == "caoyang":
                    return 200, drift_pages([(10, 200), (10, 230)])[page]
                rows = [("长风新村1号", "一室", "南", "6", "41")]
                if label == "3个月":
                    rows.append(("长风新村2号", "一室", "南", "6", "42"))
                return 200, json.dumps({"htmlView": site_html(rows, total=len(rows))}, ensure_ascii=False)

        source = PerPlate({})
        lines: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            code, _ = crawl_plates(
                Path(tmp), source, plates, policy=policy(), query_date="2026-12-13",
                dry_run=True, log=lines.append,
            )
        self.assertEqual(code, 1)
        self.assertTrue(any(line.startswith("曹杨板块:") and "超过 5%" in line for line in lines), lines)
        self.assertIn(("changfeng", "3个月", 1), source.calls)


class FlakyBrowserSource(PagedSource):
    """Page ``die_on`` fails once with a dead socket; reconnect is scripted."""

    def __init__(self, pages, die_on, reconnect_error=None):
        super().__init__(pages)
        self.die_on = die_on
        self.died = False
        self.reconnect_error = reconnect_error

    def fetch(self, label, page):
        if page == self.die_on and not self.died:
            self.calls.append((label, page))
            self.died = True
            raise CdpError("CDP socket closed")
        return super().fetch(label, page)

    def reconnect(self):
        self.reconnects += 1
        if self.reconnect_error is not None:
            raise self.reconnect_error

    def browser_alive(self):
        return False


class BrowserLossTests(unittest.TestCase):
    def test_failed_reconnect_stops_with_browser_lost(self):
        source = FlakyBrowserSource({}, die_on=1, reconnect_error=ConnectionRefusedError(111, "Connection refused"))
        lines: list[str] = []
        with self.assertRaises(BrowserLost) as caught:
            fetch_with_retry(source, "3个月", 1, policy(), log=lines.append)
        self.assertIsInstance(caught.exception, CrawlInterrupted)
        self.assertEqual(source.calls, [("3个月", 1)])
        self.assertTrue(any("浏览器进程已退出" in line for line in lines), lines)
        self.assertTrue(any(line.startswith("重连失败") for line in lines), lines)

    def test_later_plates_are_not_marked_failed_one_by_one(self):
        pages = {1: page_body(1, total=25), 2: page_body(2, total=25), 3: page_body(3, total=25, count=5)}
        source = FlakyBrowserSource(pages, die_on=2, reconnect_error=OSError("[Errno 111] Connection refused"))
        plates = [
            Plate("bd50662b596ab9da", "万里板块", "wanli"),
            Plate("befbb7889ebdfaf6", "武宁板块", "wuning"),
            Plate("b9eed58a8a04bbbb", "桃浦板块", "taopu"),
        ]
        lines: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            cpdir = Path(tmp) / "cp"
            with self.assertRaises(BrowserLost):
                crawl_plates(
                    Path(tmp), source, plates, policy=policy(), query_date="2026-12-13",
                    checkpoint_dir=cpdir, log=lines.append,
                )
            saved = json.loads((cpdir / "2026-12-13-wanli-1个月.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["next_page"], 2)
        self.assertEqual(len(saved["rows"]), 10)
        self.assertEqual(source.plate.slug, "wanli")
        self.assertFalse(any(line.startswith(("武宁板块:", "桃浦板块:")) for line in lines), lines)
        self.assertTrue(any("后面 2 个板块没有开始：武宁板块、桃浦板块" in line for line in lines), lines)

    def test_working_reconnect_resumes_the_same_page(self):
        pages = {1: page_body(1, total=25), 2: page_body(2, total=25), 3: page_body(3, total=25, count=5)}
        source = FlakyBrowserSource(pages, die_on=2)
        rows = collect_query(source, "1个月", policy(), log=lambda _m: None)
        self.assertEqual(len(rows), 25)
        self.assertEqual([page for _label, page in source.calls], [1, 2, 2, 3])
        self.assertEqual(source.reconnects, 1)


class FakeBrowser:
    """A Chrome that can die. Connections made while it is down fail like a refused port."""

    def __init__(self, pages):
        self.alive = True
        self.pages = pages
        self.launches: list[tuple] = []
        self.kill_on_page: int | None = None
        self.launch_error: Exception | None = None

    def running(self, _port):
        return self.alive

    def launch(self, port, profile, url=None, headless=None):
        self.launches.append((port, Path(profile), url, headless))
        if self.launch_error is not None:
            raise self.launch_error
        self.alive = True
        return mock.Mock(poll=mock.Mock(return_value=None))

    def websocket(self, _port, **_kwargs):
        if not self.alive:
            raise OSError("<urlopen error [Errno 111] Connection refused>")
        return "ws://fake"

    def connection(self, _url, timeout=None):
        return FakeTab(self)


class FakeTab:
    def __init__(self, browser: FakeBrowser):
        self.browser = browser
        self.url = ENTRY_URL

    def call(self, method, params=None):
        if not self.browser.alive:
            raise CdpError("CDP socket closed")
        if method == "Page.navigate":
            self.url = params["url"]
        return {}

    def evaluate(self, expression, await_promise=True):
        if not self.browser.alive:
            raise CdpError("CDP socket closed")
        if "selectOldHouse" in expression:
            page = int(json.loads(expression.split("const form = ", 1)[1].split(";\n", 1)[0])["currentPage"])
            if self.browser.kill_on_page == page:
                self.browser.kill_on_page = None
                self.browser.alive = False
                raise CdpError("CDP socket closed")
            return json.dumps({"status": 200, "truncated": False, "body": self.browser.pages[page]})
        if "document.documentElement" in expression:
            return json.dumps({"url": self.url, "title": "网上房地产", "html": ENTRY_HTML})
        if "querySelectorAll(\"select, input\")" in expression:
            return "[]"
        return True

    def close(self):
        return None


class RelaunchTests(unittest.TestCase):
    def setUp(self):
        pages = {1: page_body(1, total=25), 2: page_body(2, total=25), 3: page_body(3, total=25, count=5)}
        self.browser = FakeBrowser(pages)
        for name, value in (
            ("browser_running", self.browser.running),
            ("launch", self.browser.launch),
            ("page_websocket", self.browser.websocket),
            ("CdpConnection", self.browser.connection),
        ):
            patcher = mock.patch(f"huchai.listings_crawl.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.profile = Path(tempfile.mkdtemp()) / "chrome-profile"

    def source(self, **kwargs) -> ChromeListingSource:
        src = ChromeListingSource(profile=self.profile, **kwargs)
        src.log = self.lines.append
        src.start(policy())
        return src

    lines: list[str]

    def test_dead_browser_is_restarted_with_the_same_profile_and_the_page_retried(self):
        self.lines = []
        src = self.source()
        self.browser.kill_on_page = 2
        rows = collect_query(src, "1个月", policy(), log=self.lines.append)
        self.assertEqual(len(rows), 25)
        self.assertEqual(src.relaunches, 1)
        self.assertEqual(len(self.browser.launches), 1)
        port, profile, url, headless = self.browser.launches[0]
        self.assertEqual((port, profile, url, headless), (9222, self.profile, ENTRY_URL, False))
        self.assertTrue(any("浏览器进程已退出" in line and "重启（1/2）" in line for line in self.lines), self.lines)

    def test_restart_failure_raises_browser_lost(self):
        self.lines = []
        src = self.source()
        self.browser.kill_on_page = 1
        self.browser.launch_error = SourceError("浏览器启动后立刻退出（退出码 1）。")
        with self.assertRaises(BrowserLost) as caught:
            collect_query(src, "1个月", policy(), log=self.lines.append)
        self.assertIn("浏览器重启失败", str(caught.exception))
        self.assertIn("退出码 1", str(caught.exception))

    def test_no_launch_never_restarts(self):
        self.lines = []
        src = self.source(launch_browser=False)
        self.browser.kill_on_page = 1
        with self.assertRaises(BrowserLost) as caught:
            collect_query(src, "1个月", policy(), log=self.lines.append)
        self.assertIn("--no-launch", str(caught.exception))
        self.assertEqual(self.browser.launches, [])

    def test_restarts_are_capped_per_run(self):
        self.lines = []
        src = self.source()
        src.relaunches = MAX_RELAUNCHES
        self.browser.kill_on_page = 1
        with self.assertRaises(BrowserLost) as caught:
            collect_query(src, "1个月", policy(), log=self.lines.append)
        self.assertIn("不再重启", str(caught.exception))
        self.assertEqual(self.browser.launches, [])

    def test_evaluate_without_connection_stops_the_run(self):
        src = ChromeListingSource(profile=self.profile)
        with self.assertRaises(BrowserLost):
            src.fetch("1个月", 1)


def _write_checkpoint(directory: Path, plate: Plate, label: str, rows, *, saved_at, started_at=None) -> None:
    payload = {
        "version": 1,
        "query_date": "2026-12-13",
        "plate_id": plate.id,
        "time_label": label,
        "total": len(rows),
        "next_page": len(rows) // 10 + 2,
        "complete": True,
        "saved_at": saved_at.isoformat(),
        "rows": [dict(zip(("address", "layout", "orientation", "floors", "area"), row)) for row in rows],
    }
    if started_at is not None:
        payload["started_at"] = started_at.isoformat()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"2026-12-13-{plate.slug}-{label}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class WindowSpanTests(unittest.TestCase):
    WANLI = Plate("bd50662b596ab9da", "万里板块", "wanli")

    def run_pair(self, one_month_rows, three_month_rows, *, age: dt.timedelta, started=True):
        now = dt.datetime.now(SHANGHAI)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        cpdir = tmp / "cp"
        _write_checkpoint(
            cpdir, self.WANLI, "1个月", one_month_rows,
            saved_at=now - age, started_at=(now - age - dt.timedelta(minutes=20)) if started else None,
        )
        body = json.dumps({"htmlView": site_html(three_month_rows, total=len(three_month_rows))}, ensure_ascii=False)
        source = PagedSource({1: body})
        lines: list[str] = []
        code, _ = crawl_plates(
            tmp, source, [self.WANLI], policy=policy(), query_date="2026-12-13",
            checkpoint_dir=cpdir, log=lines.append,
        )
        return code, lines, tmp, cpdir

    def test_windows_hours_apart_are_refused_with_both_times(self):
        one = [("中环家园", "", "南", "8", "145.3000")]
        three = one + [("新村路1717弄38***", "复式", "南", "6", "241.0500")]
        code, lines, root, cpdir = self.run_pair(one, three, age=dt.timedelta(hours=10))
        self.assertEqual(code, 1)
        message = next(line for line in lines if line.startswith("万里板块:"))
        self.assertIn("不是同一段时间抓的", message)
        self.assertIn("需要两个窗口一起重抓", message)
        self.assertIn("--no-resume --plates bd50662b596ab9da", message)
        self.assertIn("1个月 开始", message)
        self.assertIn("3个月 开始", message)
        self.assertFalse((root / "data" / "listings").exists())
        self.assertTrue((cpdir / "2026-12-13-wanli-1个月.json").is_file())
        self.assertTrue((cpdir / "2026-12-13-wanli-3个月.json").is_file())

    def test_old_checkpoint_without_started_at_uses_saved_at(self):
        one = [("中环家园", "", "南", "8", "145.3000")]
        code, lines, _root, _cpdir = self.run_pair(one, one + one, age=dt.timedelta(hours=11), started=False)
        self.assertEqual(code, 1)
        message = next(line for line in lines if line.startswith("万里板块:"))
        self.assertIn("1个月 开始 未知", message)
        self.assertIn("前后跨 11.0 小时", message)

    def test_prefix_failure_message_carries_both_windows_times(self):
        one = [("中环家园", "", "南", "8", "145.3000")]
        three = [("新村路1717弄38***", "复式", "南", "6", "241.0500"), ("中环家园", "", "南", "8", "145.3000")]
        code, lines, root, _cpdir = self.run_pair(one, three, age=dt.timedelta(minutes=30))
        self.assertEqual(code, 1)
        message = next(line for line in lines if line.startswith("万里板块:"))
        self.assertIn("停在第 1 行", message)
        self.assertIn("1个月 开始", message)
        self.assertIn("保存", message)
        self.assertFalse((root / "data" / "listings").exists())

    def test_expired_checkpoint_is_reported_before_refetching(self):
        with tempfile.TemporaryDirectory() as tmp:
            then = dt.datetime(2026, 12, 13, 14, 25, 22, tzinfo=SHANGHAI)
            Checkpoint(Path(tmp), query_date="2026-12-13", plate=PLATE, time_label="1个月", now=lambda: then).save(
                [ListingRow(*row) for row in page_rows(1)], total=None, next_page=2, complete=False
            )
            later = Checkpoint(
                Path(tmp), query_date="2026-12-13", plate=PLATE, time_label="1个月",
                now=lambda: then + dt.timedelta(hours=13),
            )
            lines: list[str] = []
            source = PagedSource({1: page_body(1, total=3, count=3)})
            rows = collect_query(source, "1个月", policy(), log=lines.append, checkpoint=later)
        self.assertEqual(len(rows), 3)
        self.assertEqual(source.calls, [("1个月", 1)])
        self.assertTrue(any("2026-12-13T14:25:22+08:00" in line and "已过期" in line for line in lines), lines)


class DiagnosticsTests(unittest.TestCase):
    def test_heartbeat_while_a_page_is_pending(self):
        class Slow(PagedSource):
            def fetch(self, label, page):
                time.sleep(0.3)
                return super().fetch(label, page)

        lines: list[str] = []
        fetch_with_retry(Slow({1: page_body(1)}), "3个月", 7, policy(), log=lines.append, heartbeat=0.05)
        self.assertTrue(any(line.startswith("仍在等待 3个月 第 7 页，已等") for line in lines), lines)

    def test_each_failed_attempt_names_its_cause(self):
        class Script(PagedSource):
            def __init__(self, errors):
                super().__init__({1: page_body(1)})
                self.errors = list(errors)

            def fetch(self, label, page):
                if self.errors:
                    raise self.errors.pop(0)
                return super().fetch(label, page)

            def browser_alive(self):
                return True

        lines: list[str] = []
        source = Script([PageFetchTimeout("slow"), CdpTimeout("Runtime.evaluate 超时")])
        fetch_with_retry(source, "1个月", 3, policy(), log=lines.append)
        self.assertIn("1个月 第 3 页第 1/3 次请求失败（页面内请求超时）：slow", lines)
        self.assertTrue(any("第 2/3 次请求失败（CDP 调用超时）" in line for line in lines), lines)

    def test_page_fetch_has_its_own_abort_timer(self):
        expression = _post_expression({"currentPage": "1"})
        self.assertIn("AbortController", expression)
        self.assertIn(str(int(FETCH_TIMEOUT * 1000)), expression)

        src = ChromeListingSource(launch_browser=False)
        src.connection = mock.Mock(evaluate=mock.Mock(return_value=json.dumps({"timeout": True})))
        with self.assertRaises(PageFetchTimeout) as caught:
            src.fetch("1个月", 1)
        self.assertIn("selectOldHouse", str(caught.exception))

    def test_log_lines_carry_beijing_time(self):
        lines: list[str] = []
        stamp = dt.datetime(2026, 12, 13, 11, 4, 21, tzinfo=dt.timezone.utc)
        timestamped(lines.append, now=lambda: stamp)("长征板块 1个月 第 1 页")
        self.assertEqual(lines, ["[2026-12-13 19:04:21] 长征板块 1个月 第 1 页"])

    def test_cdp_call_has_a_total_deadline(self):
        class ChattyWs:
            def __init__(self):
                self.sock = mock.Mock()

            def send(self, _text):
                return None

            def recv(self):
                return json.dumps({"method": "Page.frameNavigated", "params": {}})

        ticks = iter(range(0, 1000, 10))
        connection = CdpConnection.__new__(CdpConnection)
        connection.ws = ChattyWs()
        connection.timeout = 60
        connection.next_id = 0
        connection.broken = False
        with mock.patch.object(cdp.time, "monotonic", lambda: next(ticks)):
            with self.assertRaises(CdpTimeout) as caught:
                connection.call("Runtime.evaluate")
        self.assertTrue(connection.broken)
        self.assertIn("60", str(caught.exception))


class LaunchDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.profile = self.tmp / "chrome-profile"
        self.profile.mkdir()
        chrome = self.tmp / "fake-chrome"
        chrome.write_text(
            "#!/bin/sh\necho 'The profile appears to be in use by another Chromium process' >&2\nexit 1\n",
            encoding="utf-8",
        )
        chrome.chmod(chrome.stat().st_mode | stat.S_IEXEC)
        for name, value in (("find_chrome", lambda: str(chrome)), ("browser_running", lambda _port: False)):
            patcher = mock.patch.object(browser_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_immediate_exit_reports_chrome_output(self):
        with self.assertRaises(SourceError) as caught:
            browser_module.launch(9, self.profile, url="about:blank", headless=True)
        message = str(caught.exception)
        self.assertIn("退出码 1", message)
        self.assertIn("in use by another Chromium process", message)
        self.assertIn(str(browser_module.chrome_log_path(self.profile)), message)

    def test_lock_from_another_machine_is_pointed_out_but_kept(self):
        lock = self.profile / "SingletonLock"
        remote = "other-" + socket.gethostname()
        os.symlink(f"{remote}-151345", lock)
        with self.assertRaises(SourceError) as caught:
            browser_module.launch(9, self.profile, url="about:blank", headless=True)
        message = str(caught.exception)
        self.assertIn(f"另一台机器 {remote}", message)
        self.assertIn("已保留异机锁", message)
        self.assertEqual(os.readlink(lock), f"{remote}-151345")

    def test_lock_held_by_a_dead_local_pid_is_called_stale(self):
        lock = self.profile / "SingletonLock"
        dead = 151345
        os.symlink(f"{socket.gethostname()}-{dead}", lock)
        with mock.patch.object(browser_module, "_pid_alive", return_value=False):
            hint = browser_module.stale_profile_lock(self.profile)
        self.assertIn(f"进程 {dead} 已经不存在", hint)
        self.assertIn("自动清理", hint)
        self.assertTrue(lock.is_symlink())

    def test_live_lock_is_not_reported(self):
        os.symlink(f"{socket.gethostname()}-{os.getpid()}", self.profile / "SingletonLock")
        self.assertIsNone(browser_module.stale_profile_lock(self.profile))


if __name__ == "__main__":
    unittest.main()
