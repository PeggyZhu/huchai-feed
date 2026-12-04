"""Plate-level listings crawl tests: classification, plate resolution, multi-plate writing."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from huchai.listings_crawl import (
    APPROVED,
    CAPTCHA_WAITING,
    DISTRICT_PUTUO,
    ENTRY_URL,
    Plate,
    PrefixError,
    QueryShape,
    WaitPolicy,
    build_signal,
    classify_document,
    classify_response,
    crawl_plates,
    fetch_clear,
    is_listing_blocked,
    query_params,
    resolve_plates,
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


def row(address, layout="二室一厅", orientation="南", floors="6", area="50"):
    from huchai.listings_crawl import ListingRow

    return ListingRow(address, layout, orientation, floors, area)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def policy(prompts=None):
    clock = Clock()
    return WaitPolicy(
        mode="wait",
        timeout=10,
        poll=10,
        settle=0,
        settle_polls=0,
        sleep=clock.sleep,
        clock=clock,
        prompt=(prompts.append if prompts is not None else (lambda _message: None)),
    )


class GateSource:
    def __init__(self, responses):
        self.responses = list(responses)
        self.human = 0
        self.waits = 0
        self.reveals = 0
        self.shots = 0

    def fetch(self, _time_label, _page):
        return self.responses.pop(0)

    def request_human_query(self, _time_label):
        self.human += 1

    def wait_human_submitted(self, _policy):
        self.waits += 1

    def reveal(self, _time_label, _page):
        self.reveals += 1

    def reconnect(self):
        return None

    def page_blocked(self):
        return False

    def screenshot(self):
        self.shots += 1
        return "/tmp/shot.png"


class FakeSource:
    def __init__(self, payloads: dict[tuple[str, str, int], tuple[int, str]]):
        self.payloads = payloads
        self.plate = ""
        self.human_queries = 0
        self.leave_open = False
        self.events = []
        self.reject_first = False

    def start(self, _policy):
        return None

    def close(self):
        return None

    def set_plate(self, plate):
        self.plate = plate.slug

    def request_human_query(self, _time_label):
        self.human_queries += 1
        self.events.append("human")

    def wait_human_submitted(self, _policy):
        self.events.append("wait")

    def fetch(self, time_label, page):
        if self.reject_first:
            self.reject_first = False
            self.events.append("fetch400")
            return 400, "\r\n\r\n"
        key = (self.plate, time_label, page)
        if key not in self.payloads:
            raise AssertionError(f"missing payload for {key}")
        self.events.append(("fetch", self.plate, time_label, page))
        return self.payloads[key]

    def reveal(self, _time_label, _page):
        return None

    def reconnect(self):
        return None

    def page_blocked(self):
        return False

    def screenshot(self):
        return "/tmp/shot.png"


class PlateTests(unittest.TestCase):
    def test_entry_form_with_captcha_label_is_ready_not_blocked(self):
        html = """
        <html><body>
          <h1>房源查询</h1>
          <label>验证码：</label>
          <input name="check_input" />
          <img id="imgVerify" />
        </body></html>
        """
        self.assertFalse(is_listing_blocked(200, html))
        self.assertEqual(classify_document(ENTRY_URL, html), "ready")

    def test_412_ts_and_fixture_captcha_are_blocked(self):
        self.assertTrue(is_listing_blocked(412, "<html>ok</html>"))
        self.assertTrue(is_listing_blocked(200, "<script>window.$_ts={}</script>"))
        fixture = (
            Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "listings" / "captcha.html"
        ).read_text(encoding="utf-8")
        self.assertTrue(is_listing_blocked(200, fixture))

    def test_classify_response_ready_verify_and_captcha(self):
        html = listing_html([("曹杨五村1号", "一室", "南", "6", "50")], total=1)
        ready_json = json.dumps({"htmlView": html})
        self.assertEqual(classify_response(200, ready_json), "ready")
        self.assertEqual(classify_response(200, "{}"), "verify")
        self.assertEqual(classify_response(200, "<html>没有表格</html>"), "verify")
        self.assertEqual(classify_response(412, "blocked"), "captcha")

    def test_fetch_clear_verify_calls_request_human_query(self):
        html = listing_html([("曹杨五村1号", "一室", "南", "6", "50")], total=1)
        source = GateSource([(200, "{}"), (200, json.dumps({"htmlView": html}, ensure_ascii=False))])
        prompts = []
        body = fetch_clear(source, "1个月", 1, policy(prompts))
        self.assertIn("曹杨五村1号", body)
        self.assertEqual(source.human, 1)
        self.assertEqual(source.waits, 1)
        self.assertEqual(source.reveals, 0)
        self.assertIn(CAPTCHA_WAITING, prompts)

    def test_resolve_plates_and_district_region_empty(self):
        all_plates = resolve_plates("all")
        self.assertEqual(len(all_plates), 9)
        self.assertEqual(all_plates[7].slug, "caoyang")
        with self.assertRaises(ValueError):
            resolve_plates("bad-id")
        district = resolve_plates("district")[0]
        params = query_params("1个月", 1, QueryShape(), district)
        self.assertEqual(params["district"], DISTRICT_PUTUO)
        self.assertEqual(params["region"], "")

    def test_multi_plate_output_and_non_inherited_approved(self):
        caoyang = resolve_plates("614bbaf257063723")[0]
        changfeng = resolve_plates("0abba635c472ca8c")[0]

        caoyang_1m = listing_html([("曹杨五村1号", "二室", "南", "6", "50")], total=1)
        caoyang_3m = listing_html(
            [("曹杨五村1号", "二室", "南", "6", "50"), ("曹杨五村2号", "二室", "南", "6", "51")], total=2
        )
        cf_1_rows = [(f"长风新村{idx}号", "一室", "南", "6", str(40 + idx)) for idx in range(5)]
        cf_prev_rows = [(f"长风新村老{idx}号", "一室", "南", "6", str(60 + idx)) for idx in range(2)]
        changfeng_1m = listing_html(cf_1_rows, total=5)
        changfeng_3m = listing_html(cf_1_rows + cf_prev_rows, total=7)

        payloads = {
            ("caoyang", "1个月", 1): (200, json.dumps({"htmlView": caoyang_1m})),
            ("caoyang", "3个月", 1): (200, json.dumps({"htmlView": caoyang_3m})),
            ("changfeng", "1个月", 1): (200, json.dumps({"htmlView": changfeng_1m})),
            ("changfeng", "3个月", 1): (200, json.dumps({"htmlView": changfeng_3m})),
        }
        source = FakeSource(payloads)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "listings").mkdir(parents=True)
            code, _wrote_caoyang = crawl_plates(
                root,
                source,
                [caoyang, changfeng],
                policy=policy([]),
                query_date="2026-12-04",
                dry_run=False,
                log=lambda _msg: None,
            )
            self.assertEqual(code, 0)
            c_file = root / "data" / "listings" / "caoyang-2026-12-04.json"
            f_file = root / "data" / "listings" / "changfeng-2026-12-04.json"
            self.assertTrue(c_file.exists())
            self.assertTrue(f_file.exists())
            changfeng_doc = json.loads(f_file.read_text(encoding="utf-8"))
            self.assertEqual(changfeng_doc["小区"], [])
            self.assertEqual([item["小区"] for item in changfeng_doc["候选"]], ["长风新村"])

    def test_crawl_plates_session_valid_needs_no_code_and_a_400_opens_the_gate(self):
        caoyang = resolve_plates("614bbaf257063723")[0]
        changfeng = resolve_plates("0abba635c472ca8c")[0]
        payloads = {
            ("caoyang", "1个月", 1): (200, json.dumps({"htmlView": listing_html([("曹杨五村1号", "二室", "南", "6", "50")], total=1)})),
            ("caoyang", "3个月", 1): (200, json.dumps({"htmlView": listing_html([("曹杨五村1号", "二室", "南", "6", "50"), ("曹杨五村2号", "二室", "南", "6", "51")], total=2)})),
            ("changfeng", "1个月", 1): (200, json.dumps({"htmlView": listing_html([("长风新村1号", "一室", "南", "6", "41")], total=1)})),
            ("changfeng", "3个月", 1): (200, json.dumps({"htmlView": listing_html([("长风新村1号", "一室", "南", "6", "41"), ("长风新村2号", "一室", "南", "6", "42")], total=2)})),
        }
        source = FakeSource(payloads)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "listings").mkdir(parents=True)
            code, _wrote_caoyang = crawl_plates(
                root,
                source,
                [caoyang, changfeng],
                policy=policy([]),
                query_date="2026-12-04",
                dry_run=False,
                log=lambda _msg: None,
            )
            self.assertEqual(code, 0)
            self.assertEqual(source.human_queries, 0)
            self.assertEqual(source.events[0][0], "fetch")

        source2 = FakeSource(payloads)
        source2.reject_first = True
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "listings").mkdir(parents=True)
            code, _ = crawl_plates(
                root,
                source2,
                [caoyang, changfeng],
                policy=policy([]),
                query_date="2026-12-04",
                dry_run=False,
                log=lambda _msg: None,
            )
            self.assertEqual(code, 0)
            self.assertEqual(source2.events[:3], ["fetch400", "human", "wait"])
            self.assertEqual(source2.events[3][0], "fetch")
            self.assertEqual(source2.human_queries, 1)

    def test_prefix_error_on_one_plate_keeps_other_plate_and_returns_1(self):
        caoyang = resolve_plates("614bbaf257063723")[0]
        changfeng = resolve_plates("0abba635c472ca8c")[0]

        caoyang_1m_rows = [("曹杨五村1号", "二室", "南", "6", "50")]
        caoyang_prev_rows = [("曹杨五村2号", "二室", "南", "6", "51")]
        caoyang_1m = listing_html(caoyang_1m_rows, total=1)
        caoyang_3m = listing_html(caoyang_1m_rows + caoyang_prev_rows, total=2)

        cf_1 = [("长风新村1号", "一室", "南", "6", "41")]
        cf_3_bad = [("长风二村9号", "一室", "南", "6", "99"), ("长风新村1号", "一室", "南", "6", "41")]
        payloads = {
            ("caoyang", "1个月", 1): (200, json.dumps({"htmlView": listing_html(caoyang_1m_rows, total=1)})),
            ("caoyang", "3个月", 1): (200, json.dumps({"htmlView": caoyang_3m})),
            ("changfeng", "1个月", 1): (200, json.dumps({"htmlView": listing_html(cf_1, total=1)})),
            ("changfeng", "3个月", 1): (200, json.dumps({"htmlView": listing_html(cf_3_bad, total=2)})),
        }
        source = FakeSource(payloads)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "listings").mkdir(parents=True)
            code, _wrote_caoyang = crawl_plates(
                root,
                source,
                [caoyang, changfeng],
                policy=policy([]),
                query_date="2026-12-04",
                dry_run=False,
                log=lambda _msg: None,
            )
            self.assertEqual(code, 1)
            self.assertTrue((root / "data" / "listings" / "caoyang-2026-12-04.json").exists())
            self.assertFalse((root / "data" / "listings" / "changfeng-2026-12-04.json").exists())

    def test_2026_12_04_reference_counts_still_match(self):
        def _expand(unique: int, raw: int, make):
            extras = raw - unique
            rows = []
            for index in range(unique):
                item = make(index)
                copies = 2 if index < extras else 1
                rows.extend([item] * copies)
            return rows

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
        self.assertEqual((by_name["曹杨五村"]["近1个月"], by_name["曹杨五村"]["前2个月"]), (18, 19))
        self.assertEqual((by_name["曹杨九村"]["近1个月"], by_name["曹杨九村"]["前2个月"]), (6, 7))
        self.assertEqual((by_name["曹杨二村"]["近1个月"], by_name["曹杨二村"]["前2个月"]), (5, 3))


if __name__ == "__main__":
    unittest.main()
