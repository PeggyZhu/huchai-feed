"""挂牌增速 crawl: parse, prefix, dedup, ratio, and candidate gating. No network."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from huchai.browser import chrome_args
from huchai.errors import SourceBlocked, SourceError
from huchai.listings import build_listings_document, ratio_text
from huchai.listings_crawl import (
    APPROVED,
    CAPTCHA_WAITING,
    DISTRICT_PUTUO,
    REGION_CAOYANG_PLATE,
    ListingRow,
    QueryShape,
    WaitPolicy,
    assign_community,
    build_signal,
    classify_document,
    collect_query,
    dedup_key,
    fetch_clear,
    interpret_form,
    is_hot,
    is_listing_blocked,
    list_page_url,
    load_rows,
    normalize_area,
    normalize_floors,
    parse_listing_document,
    query_params,
    require_visible_desktop,
    split_by_prefix,
)
from huchai.cli import main

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "listings"
FROZEN_ROOT = ROOT / "tests" / "fixtures" / "listings_frozen"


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


def row(address, layout="二室一厅", orientation="南", floors="6", area="50") -> ListingRow:
    return ListingRow(address, layout, orientation, floors, area)


class Scripted:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.reveals = []
        self.shots = 0

    def fetch(self, time_label, page):
        self.calls.append((time_label, page))
        if not self.responses:
            raise AssertionError(f"没有准备第 {len(self.calls)} 次响应")
        return self.responses.pop(0)

    def reveal(self, time_label, page):
        self.reveals.append((time_label, page))

    def reconnect(self):
        return None

    def page_blocked(self):
        return False

    def screenshot(self):
        self.shots += 1
        return "/tmp/huchai-captcha-test.png"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def policy(mode="wait", timeout=10, prompts=None, clock=None) -> WaitPolicy:
    clock = clock or Clock()
    return WaitPolicy(
        mode=mode,
        timeout=timeout,
        poll=10,
        settle=0,
        settle_polls=0,
        sleep=clock.sleep,
        clock=clock,
        prompt=(prompts.append if prompts is not None else (lambda _message: None)),
    )


class ParseTests(unittest.TestCase):
    def test_html_table_reads_fields_and_ignores_a_captcha_word_in_the_footer(self):
        text = (FIXTURES / "page.html").read_text(encoding="utf-8")
        rows, total = parse_listing_document(text)
        self.assertEqual(total, 5)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0].address, "曹杨五村120号")
        self.assertEqual(rows[0].layout, "二室一厅")
        self.assertEqual(rows[0].orientation, "南")
        self.assertEqual(rows[0].floors, "6")
        self.assertEqual(rows[0].area, "52.30")
        self.assertEqual(assign_community(rows[0].address), "曹杨五村")
        # 路+弄 now becomes a pseudo-小区 key; a bare road stays unassigned.
        self.assertEqual(assign_community(rows[2].address), "兰溪路241弄")
        self.assertEqual(assign_community(rows[3].address), "曹杨路2170弄")
        self.assertEqual(assign_community("曹杨新村3号"), "曹杨新村")
        self.assertFalse(is_listing_blocked(200, text))
        self.assertEqual(normalize_area(rows[0].area), "52.3")
        self.assertEqual(normalize_area(rows[2].area), "40")
        self.assertEqual(normalize_floors(rows[2].floors), "6")
        self.assertEqual(dedup_key(rows[0]), dedup_key(rows[1]))
        self.assertEqual(len({dedup_key(row) for row in rows}), 4)

    def test_tsv_fixture_matches_html_shape(self):
        rows = load_rows(FIXTURES / "one_month.tsv")
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0].community, "曹杨五村")
        self.assertEqual(rows[-1].community, "兰溪路1弄")

    def test_json_html_view_and_disagreement_on_the_total(self):
        html = listing_html([("曹杨九村1号", "一室", "南", "6", "40")])
        rows, total = parse_listing_document(json.dumps({"total": 1, "htmlView": html}))
        self.assertEqual(total, 1)
        self.assertEqual(rows[0].community, "曹杨九村")
        mismatched = json.dumps({"total": 1, "htmlView": html + "<p>共 2 条</p>"})
        with self.assertRaises(SourceError):
            parse_listing_document(mismatched)

    def test_captcha_markers_and_412_are_blocks_even_when_the_word_table_is_present(self):
        captcha = (FIXTURES / "captcha.html").read_text(encoding="utf-8")
        self.assertTrue(is_listing_blocked(200, captcha))
        self.assertEqual(
            classify_document("https://www.fangdi.com.cn/old_house/old_house.html", captcha),
            "captcha",
        )
        listed = (FIXTURES / "page.html").read_text(encoding="utf-8")
        self.assertTrue(is_listing_blocked(412, listed))
        self.assertEqual(
            classify_document(
                "https://www.fangdi.com.cn/old_house/old_house.html",
                "<html><body>二手房 房源查询</body></html>",
            ),
            "ready",
        )
        self.assertEqual(classify_document("about:blank", ""), "pending")

    def test_roads_stay_unassigned_and_village_names_do_not(self):
        self.assertEqual(assign_community("上海市普陀区曹杨五村120号201室"), "曹杨五村")
        self.assertEqual(assign_community("桂巷新村5号"), "桂巷新村")
        self.assertEqual(assign_community("香山苑"), "香山苑")
        self.assertEqual(assign_community("兰溪路241弄"), "兰溪路241弄")
        self.assertIsNone(assign_community("枫桥路"))
        self.assertEqual(assign_community("曹杨路2170弄"), "曹杨路2170弄")
        self.assertIsNone(assign_community("曹杨板块"))
        self.assertIsNone(assign_community("普陀区曹杨"))


class QueryTests(unittest.TestCase):
    def test_query_uses_the_plate_id_and_never_the_community_name(self):
        params = query_params("1个月", 2)
        self.assertEqual(params["district"], DISTRICT_PUTUO)
        self.assertEqual(params["region"], REGION_CAOYANG_PLATE)
        self.assertEqual(params["time"], "4d29bb4241910ce3")
        self.assertEqual(params["currentPage"], "2")
        self.assertNotIn("blockName", params)
        self.assertNotIn("曹杨新村", params.values())
        url = list_page_url("3个月", 1)
        self.assertIn("old_house_list.html", url)
        self.assertIn(REGION_CAOYANG_PLATE, url)
        self.assertNotIn("曹杨新村", url)

    def test_form_reader_takes_option_values_and_refuses_a_mislabeled_plate(self):
        fields = [
            {
                "tag": "select",
                "name": "district",
                "options": [{"value": DISTRICT_PUTUO, "text": "普陀区"}],
            },
            {
                "tag": "select",
                "name": "region",
                "options": [
                    {"value": REGION_CAOYANG_PLATE, "text": "曹杨板块"},
                    {"value": "not-the-plate", "text": "曹杨新村"},
                ],
            },
            {
                "tag": "select",
                "name": "listTime",
                "options": [
                    {"value": "m1", "text": "1个月"},
                    {"value": "m3", "text": "3个月"},
                ],
            },
            {"tag": "input", "name": "currentPage", "type": "hidden", "value": "1"},
            {"tag": "input", "name": "blockName", "type": "text", "value": "曹杨新村"},
        ]
        shape = interpret_form(fields)
        params = query_params("1个月", 1, shape)
        self.assertEqual(params["listTime"], "m1")
        self.assertEqual(params["region"], REGION_CAOYANG_PLATE)
        self.assertNotIn("blockName", params)
        self.assertNotIn("曹杨新村", params.values())
        self.assertEqual(interpret_form([]), QueryShape())
        mislabeled = [
            {
                "tag": "select",
                "name": "region",
                "options": [{"value": REGION_CAOYANG_PLATE, "text": "曹杨新村"}],
            }
        ]
        with self.assertRaises(ValueError):
            interpret_form(mislabeled)
        only_six = [
            {"tag": "select", "name": "time", "options": [{"value": "m6", "text": "6个月"}]}
        ]
        with self.assertRaises(ValueError) as caught:
            interpret_form(only_six)
        self.assertIn("不改用别的区间", str(caught.exception))

    def test_headed_chrome_is_explicit_and_the_net_sign_default_stays(self):
        headed = chrome_args(
            "chrome",
            9222,
            Path("/home/box/.huchai/chrome-profile"),
            "https://www.fangdi.com.cn/old_house/old_house.html",
            headless=False,
        )
        self.assertIn("--user-data-dir=/home/box/.huchai/chrome-profile", headed)
        self.assertNotIn("--headless=new", headed)
        saved = os.environ.pop("DISPLAY", None)
        try:
            if sys.platform.startswith("linux"):
                default = chrome_args("chrome", 1, Path("/tmp/p"), "about:blank")
                self.assertIn("--headless=new", default)
        finally:
            if saved is not None:
                os.environ["DISPLAY"] = saved


class SignalTests(unittest.TestCase):
    def test_prefix_must_match_in_order(self):
        one = [row("曹杨五村1号", area="1"), row("兰溪路1弄", area="2")]
        three = list(one) + [row("曹杨五村2号", area="3")]
        last, prev = split_by_prefix(one, three)
        self.assertEqual(last, one)
        self.assertEqual([item.address for item in prev], ["曹杨五村2号"])
        swapped = [three[1], three[0], three[2]]
        with self.assertRaises(ValueError) as caught:
            split_by_prefix(one, swapped)
        self.assertIn("不一致", str(caught.exception))
        self.assertIn("不写文件", str(caught.exception))

    def test_dedup_key_collapses_same_home_and_keeps_different_roads(self):
        same = row("曹杨五村1号", area="52.30")
        again = row("曹杨五村8号", area="52.3", floors="共6层")
        self.assertEqual(dedup_key(same), dedup_key(again))
        other_orientation = row("曹杨五村8号", area="52.3", orientation="北")
        self.assertNotEqual(dedup_key(same), dedup_key(other_orientation))
        road_a = row("兰溪路1弄", area="40")
        road_b = row("枫桥路2弄", area="40")
        road_a_again = row("兰溪路1弄", area="40")
        self.assertNotEqual(dedup_key(road_a), dedup_key(road_b))
        self.assertEqual(dedup_key(road_a), dedup_key(road_a_again))

    def test_hot_uses_the_exact_ratio_not_the_rounded_text(self):
        self.assertTrue(is_hot(18, 19))
        self.assertTrue(is_hot(6, 7))
        self.assertTrue(is_hot(5, 3))
        self.assertTrue(is_hot(9, 12))
        self.assertEqual(ratio_text(9, 12), "1.50")
        self.assertFalse(is_hot(5, 7))
        self.assertFalse(is_hot(4, 2))
        self.assertFalse(is_hot(5, 0))
        self.assertFalse(is_hot(8, 11))
        self.assertEqual(ratio_text(8, 11), "1.45")
        self.assertFalse(is_hot(1495, 2000))
        self.assertEqual(ratio_text(1495, 2000), "1.50")
        self.assertGreaterEqual(Fraction(2 * 9, 12), Fraction(3, 2))

    def test_new_hot_village_is_a_candidate_and_approved_ones_update(self):
        one = load_rows(FIXTURES / "one_month.tsv")
        three = load_rows(FIXTURES / "three_months.tsv")
        document = build_signal(one, three, query_date="2026-12-05", approved=APPROVED)
        self.assertEqual(
            [row["小区"] for row in document["小区"]],
            ["曹杨五村", "曹杨九村", "曹杨二村"],
        )
        self.assertEqual(document["小区"][0]["近1个月"], 1)
        self.assertEqual(document["小区"][0]["前2个月"], 1)
        self.assertNotIn("倍数", document["小区"][0])
        self.assertEqual([row["小区"] for row in document["候选"]], ["曹杨八村"])
        self.assertEqual(document["候选"][0]["近1个月"], 5)
        self.assertEqual(document["候选"][0]["前2个月"], 2)
        self.assertEqual(document["候选"][0]["倍数"], "5.00")
        self.assertEqual(document["候选"][0]["状态"], "待人工确认")
        self.assertEqual([row["小区"] for row in document["其他小区"]], ["曹杨四村", "枫桥路8弄"])
        self.assertEqual(document["其他小区"][1]["键类型"], "路弄")
        self.assertEqual(document["其他小区"][0]["状态"], "未达热度")
        self.assertEqual(document["板块层"]["近1个月"], 10)
        self.assertEqual(document["板块层"]["前2个月"], 8)
        self.assertEqual(document["未归入"]["近1个月"], 0)
        self.assertEqual(document["未归入"]["坐落"], [])
        self.assertIn("不是把曹杨新村当作小区名称", "".join(document["限制"]))

    def test_approved_village_with_no_older_listings_is_left_out(self):
        one = [row("曹杨五村1号", area="1"), row("曹杨九村1号", area="2")]
        three = one + [row("曹杨九村2号", area="3")]
        document = build_signal(one, three, query_date="2026-12-05", approved=APPROVED)
        self.assertEqual([item["小区"] for item in document["小区"]], ["曹杨九村"])
        self.assertIn("曹杨五村", document["限制"][-1])
        self.assertIn("曹杨二村", document["限制"][-1])

    def test_saved_tsv_prefix_holds_and_a_swap_does_not_write(self):
        one = load_rows(FIXTURES / "one_month.tsv")
        three = load_rows(FIXTURES / "three_months.tsv")
        self.assertEqual([item.identity() for item in one], [item.identity() for item in three[: len(one)]])
        bad = FIXTURES / "three_months.tsv"
        text = bad.read_text(encoding="utf-8").splitlines()
        text[1], text[2] = text[2], text[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "listings").mkdir(parents=True)
            broken = root / "bad.tsv"
            broken.write_text("\n".join(text) + "\n", encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = main(
                    [
                        "listings",
                        "--root",
                        str(root),
                        "--fixture-1m",
                        str(FIXTURES / "one_month.tsv"),
                        "--fixture-3m",
                        str(broken),
                        "--now",
                        "2026-12-05",
                    ]
                )
            self.assertIn("不一致", stderr.getvalue())
            self.assertEqual(code, 1)
            self.assertFalse((root / "data" / "listings" / "caoyang-2026-12-05.json").exists())


def _expand(unique: int, raw: int, make):
    extras = raw - unique
    rows = []
    for index in range(unique):
        item = make(index)
        copies = 2 if index < extras else 1
        rows.extend([item] * copies)
    return rows


class PublishedReferenceTests(unittest.TestCase):
    def test_reconstructed_counts_match_the_2026_12_04_reference(self):
        """Row-level inputs are reconstructed so the published aggregates fall out.

        This is not a claim about which physical homes were listed that day.
        """

        def village(name, start):
            return lambda index: row(f"{name}{index}号", area=str(start + index))

        def road(start):
            return lambda index: row(f"兰溪路{start + index}弄", area=str(start + index), layout="一室")

        one = []
        one += _expand(18, 19, village("曹杨五村", 1000))
        one += _expand(6, 12, village("曹杨九村", 2000))
        one += _expand(5, 8, village("曹杨二村", 3000))
        one += _expand(97, 135, road(10000))
        prev = []
        prev += _expand(19, 26, village("曹杨五村", 4000))
        prev += _expand(7, 9, village("曹杨九村", 5000))
        prev += _expand(3, 3, village("曹杨二村", 6000))
        prev += _expand(142, 183, road(20000))
        document = build_signal(one, one + prev, query_date="2026-12-04", approved=APPROVED)
        board = document["板块层"]
        self.assertEqual(
            (board["近1个月"], board["前2个月"], board["去重近1个月"], board["去重前2个月"]),
            (174, 221, 126, 171),
        )
        by_name = {item["小区"]: item for item in document["小区"]}
        self.assertEqual(
            (by_name["曹杨五村"]["近1个月"], by_name["曹杨五村"]["前2个月"]),
            (18, 19),
        )
        self.assertEqual(
            (by_name["曹杨五村"]["未去重近1个月"], by_name["曹杨五村"]["未去重前2个月"]),
            (19, 26),
        )
        self.assertEqual(
            (by_name["曹杨九村"]["近1个月"], by_name["曹杨九村"]["前2个月"],
             by_name["曹杨九村"]["未去重近1个月"], by_name["曹杨九村"]["未去重前2个月"]),
            (6, 7, 12, 9),
        )
        self.assertEqual(
            (by_name["曹杨二村"]["近1个月"], by_name["曹杨二村"]["前2个月"],
             by_name["曹杨二村"]["未去重近1个月"], by_name["曹杨二村"]["未去重前2个月"]),
            (5, 3, 8, 3),
        )
        self.assertEqual(document["候选"], [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "data" / "listings"
            directory.mkdir(parents=True)
            (directory / "caoyang-2026-12-04.json").write_text(
                json.dumps(document, ensure_ascii=False),
                encoding="utf-8",
            )
            built = build_listings_document(root)
        self.assertEqual([item["小区"] for item in built["小区"]], ["曹杨五村", "曹杨九村", "曹杨二村"])
        self.assertEqual(built["小区"][0]["倍数"], "1.89")
        self.assertEqual(built["小区"][1]["倍数"], "1.71")
        self.assertEqual(built["小区"][2]["倍数"], "3.33")
        self.assertEqual(built["板块层"]["未去重倍数"], "1.57")
        self.assertEqual(built["板块层"]["去重倍数"], "1.47")
        self.assertNotIn("候选", built)


class CaptchaTests(unittest.TestCase):
    def setUp(self):
        self.captcha = (FIXTURES / "captcha.html").read_text(encoding="utf-8")
        self.ok = listing_html([("曹杨五村1号", "一室", "南", "6", "50")], total=1)

    def test_waiting_line_is_the_wrapper_marker(self):
        self.assertEqual(CAPTCHA_WAITING, "CAPTCHA: waiting for human in Chrome window")

    def test_wait_then_continue_after_a_human_clears_the_page(self):
        source = Scripted([(200, self.captcha), (200, self.ok)])
        prompts = []
        body = fetch_clear(source, "1个月", 1, policy(prompts=prompts))
        self.assertIn("曹杨五村1号", body)
        self.assertEqual(prompts[0], CAPTCHA_WAITING)
        self.assertEqual(source.reveals, [("1个月", 1)])
        self.assertEqual(source.shots, 0)
        self.assertEqual(len(source.calls), 2)

    def test_timeout_stops_with_a_screenshot_path(self):
        source = Scripted([(200, self.captcha), (412, "blocked")])
        prompts = []
        with self.assertRaises(SourceBlocked) as caught:
            fetch_clear(source, "3个月", 2, policy(prompts=prompts, timeout=10))
        message = str(caught.exception)
        self.assertIn("截图：/tmp/huchai-captcha-test.png", message)
        self.assertIn("不会识别", message)
        self.assertEqual(prompts[0], CAPTCHA_WAITING)
        self.assertEqual(source.shots, 1)
        self.assertEqual(source.reveals, [("3个月", 2)])

    def test_exit_flag_does_not_wait(self):
        source = Scripted([(200, self.captcha), (200, self.ok)])
        prompts = []
        with self.assertRaises(SourceBlocked) as caught:
            fetch_clear(source, "1个月", 1, policy(mode="exit", timeout=600, prompts=prompts))
        self.assertIn("/tmp/huchai-captcha-test.png", str(caught.exception))
        self.assertEqual(prompts, [])
        self.assertEqual(len(source.calls), 1)
        self.assertEqual(source.shots, 1)

    def test_pagination_reads_every_page_and_stops_on_a_repeated_page(self):
        batch = [(f"曹杨五村{index}号", "一室", "南", "6", str(index)) for index in range(12)]
        source = Scripted(
            [
                (200, listing_html(batch[:10], total=12)),
                (200, listing_html(batch[10:], total=12)),
            ]
        )
        rows = collect_query(source, "1个月", policy(), page_interval=0, log=lambda _message: None)
        self.assertEqual(len(rows), 12)
        self.assertEqual(source.calls, [("1个月", 1), ("1个月", 2)])
        repeated = listing_html(batch[:10])
        source = Scripted([(200, repeated), (200, repeated)])
        with self.assertRaises(SourceError) as caught:
            collect_query(source, "1个月", policy(), page_interval=0, log=lambda _message: None)
        self.assertIn("没有前进", str(caught.exception))


class CommandTests(unittest.TestCase):
    def test_browser_mode_is_refused_in_ci_and_without_a_display(self):
        os.environ["GITHUB_ACTIONS"] = "true"
        self.addCleanup(os.environ.pop, "GITHUB_ACTIONS", None)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["listings", "--browser", "--port", "9", "--no-launch"])
        self.assertEqual(code, 1)
        self.assertIn("不在 CI", stderr.getvalue())
        saved = {name: os.environ.pop(name, None) for name in ("DISPLAY", "WAYLAND_DISPLAY")}
        try:
            with patch.object(sys, "platform", "linux"), self.assertRaises(ValueError) as caught:
                require_visible_desktop()
        finally:
            for name, value in saved.items():
                if value is not None:
                    os.environ[name] = value
        self.assertIn("可见", str(caught.exception))

    def test_fixture_replay_runs_under_ci_and_does_not_publish_a_new_village(self):
        os.environ["CI"] = "true"
        self.addCleanup(os.environ.pop, "CI", None)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / "data" / "prediction", root / "data" / "prediction")
            shutil.copytree(FROZEN_ROOT / "data" / "listings", root / "data" / "listings")
            shutil.copytree(ROOT / "samples", root / "samples")
            fangdi = root / "fangdi.json"
            fangdi.write_text('{"untouched":true}\n', encoding="utf-8")
            previous = (root / "data" / "listings" / "caoyang-2026-12-04.json").read_bytes()
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main(
                    [
                        "listings",
                        "--root",
                        str(root),
                        "--fixture-1m",
                        str(FIXTURES / "one_month.tsv"),
                        "--fixture-3m",
                        str(FIXTURES / "three_months.tsv"),
                        "--now",
                        "2026-12-05",
                    ]
                )
            self.assertEqual(code, 0, stdout.getvalue())
            self.assertIn("候选 曹杨八村", stdout.getvalue())
            self.assertNotIn("CAPTCHA:", stdout.getvalue())
            self.assertEqual(fangdi.read_text(encoding="utf-8"), '{"untouched":true}\n')
            self.assertEqual(
                (root / "data" / "listings" / "caoyang-2026-12-04.json").read_bytes(),
                previous,
            )
            written = json.loads(
                (root / "data" / "listings" / "caoyang-2026-12-05.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                [item["小区"] for item in written["小区"]],
                ["曹杨五村", "曹杨九村", "曹杨二村"],
            )
            self.assertEqual(written["候选"][0]["小区"], "曹杨八村")
            data = json.loads((root / "site" / "tiers" / "data.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [item["小区"] for item in data["挂牌信号"]["小区"]],
                ["曹杨五村", "曹杨九村", "曹杨二村"],
            )
            self.assertNotIn("曹杨八村", json.dumps(data["挂牌信号"], ensure_ascii=False))
            report = (root / "samples" / "m2" / "listing_backtest.md").read_text(encoding="utf-8")
            self.assertIn("曹杨二村", report)
            self.assertNotIn("曹杨八村", report)
            self.assertIn("2.00×", report)

    def test_dry_run_prints_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "listings").mkdir(parents=True)
            shutil.copy(
                ROOT / "data" / "listings" / "caoyang-2026-12-04.json",
                root / "data" / "listings" / "caoyang-2026-12-04.json",
            )
            before = (root / "data" / "listings" / "caoyang-2026-12-04.json").read_bytes()
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main(
                    [
                        "listings",
                        "--root",
                        str(root),
                        "--fixture-1m",
                        str(FIXTURES / "one_month.tsv"),
                        "--fixture-3m",
                        str(FIXTURES / "three_months.tsv"),
                        "--now",
                        "2026-12-05",
                        "--dry-run",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertIn("dry-run: no files written", stdout.getvalue())
            self.assertIn("候选 曹杨八村", stdout.getvalue())
            self.assertEqual(list((root / "data" / "listings").glob("*.json")), [
                root / "data" / "listings" / "caoyang-2026-12-04.json"
            ])
            self.assertEqual((root / "data" / "listings" / "caoyang-2026-12-04.json").read_bytes(), before)

    def test_module_does_not_carry_a_captcha_solver(self):
        text = (ROOT / "huchai" / "listings_crawl.py").read_text(encoding="utf-8").lower()
        for banned in ("iv8", "ddddocr", "补环境", "pytesseract"):
            self.assertNotIn(banned, text)


if __name__ == "__main__":
    unittest.main()
