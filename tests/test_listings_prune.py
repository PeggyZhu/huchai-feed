"""已核小区预警消退：宽限期、降温观察、两条移除路径、保护与中性抓取。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from huchai.build_site import build_site
from huchai.listings_crawl import ListingRow, crawl_plates, resolve_plates
from huchai.listings_prune import apply_review, crawl_incomplete, review_approved
from test_listings_plates import FakeSource, listing_html, policy

ROOT = Path(__file__).resolve().parents[1]
CHANGFENG = "0abba635c472ca8c"


def item(name, last, previous, kind="名称"):
    return {
        "小区": name,
        "近1个月": last,
        "前2个月": previous,
        "未去重近1个月": last,
        "未去重前2个月": previous,
        "键类型": kind,
        "状态": "未达热度",
    }


def plate_doc(date, rows, d1=100, d2=200, **extra):
    return {
        "板块": "普陀区 测试板块",
        "查询日": date,
        "板块层": {"近1个月": d1, "前2个月": d2, "去重近1个月": d1, "去重前2个月": d2},
        "小区": extra.pop("小区", []),
        "候选": [],
        "其他小区": rows,
        "未归入": {"近1个月": 0, "前2个月": 0},
        **extra,
    }


def write_root(approval: dict, plates: dict[str, list[dict]]) -> Path:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    directory = root / "data" / "listings"
    directory.mkdir(parents=True)
    (directory / "approved.json").write_text(json.dumps(approval, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for slug, docs in plates.items():
        for doc in docs:
            (directory / f"{slug}-{doc['查询日']}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    write_root._tmp = getattr(write_root, "_tmp", [])
    write_root._tmp.append(tmp)
    return root


def approval_for(slug: str, names: list[str], join: str, **extra) -> dict:
    reviews = [
        {"板块": slug, "小区": name, "状态": extra.pop("状态", "保留"), "公告类型": None, "公告日": None, "来源URL": None}
        for name in names
    ]
    payload = {
        "核验日": join,
        "已核小区": {slug: names},
        "加入日": {slug: {name: join for name in names}},
        "已公告移除": extra.pop("已公告移除", []),
        "核验": extra.pop("核验", reviews),
        "自动移除": extra.pop("自动移除", []),
    }
    payload.update(extra)
    return payload


def row_for(plan: dict, name: str) -> dict:
    return next(item for item in plan["小区"] if item["小区"] == name)


class PruneRuleTests(unittest.TestCase):
    def tearDown(self):
        for tmp in getattr(write_root, "_tmp", []):
            tmp.cleanup()
        write_root._tmp = []

    def test_grace_protects_the_first_two_crawls_after_join(self):
        root = write_root(
            approval_for("guangxin", ["测试苑"], "2026-12-01"),
            {
                "guangxin": [
                    plate_doc("2026-12-01", [item("测试苑", 8, 2)]),
                    plate_doc("2026-12-08", [item("测试苑", 1, 8)]),
                    plate_doc("2026-12-15", [item("测试苑", 1, 8)]),
                ]
            },
        )
        plan = review_approved(root)
        row = row_for(plan, "测试苑")
        self.assertTrue(row["宽限期"])
        self.assertFalse(row["移除"])
        self.assertTrue(row["降温观察"])
        apply_review(root, dry_run=False, log=lambda _msg: None)
        saved = json.loads((root / "data" / "listings" / "approved.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["已核小区"]["guangxin"], ["测试苑"])

    def test_weak_or_missing_alert_marks_observation_without_removal(self):
        root = write_root(
            approval_for("guangxin", ["弱苑", "冷苑"], "2026-11-01"),
            {
                "guangxin": [
                    plate_doc("2026-11-01", [item("弱苑", 12, 3), item("冷苑", 12, 3)]),
                    plate_doc("2026-11-08", [item("弱苑", 12, 3), item("冷苑", 12, 3)]),
                    plate_doc("2026-11-15", [item("弱苑", 1, 8), item("冷苑", 12, 3)]),
                    plate_doc("2026-11-22", [item("弱苑", 5, 4), item("冷苑", 1, 8)]),
                ]
            },
        )
        plan = review_approved(root)
        cold = row_for(plan, "冷苑")
        self.assertFalse(cold["宽限期"])
        self.assertIsNone(cold["最近级别"])
        self.assertTrue(cold["降温观察"])
        self.assertFalse(cold["移除"])
        weak = row_for(plan, "弱苑")
        self.assertEqual(weak["最近级别"], "弱")
        self.assertTrue(weak["降温观察"])
        self.assertFalse(weak["移除"])

    def test_two_consecutive_no_alert_crawls_remove(self):
        root = write_root(
            approval_for("taopu", ["消退苑"], "2026-11-01"),
            {
                "taopu": [
                    plate_doc("2026-11-01", [item("消退苑", 12, 3)]),
                    plate_doc("2026-11-08", [item("消退苑", 12, 3)]),
                    plate_doc("2026-11-15", [item("消退苑", 12, 3)]),
                    plate_doc("2026-11-22", [item("消退苑", 1, 8)]),
                    plate_doc("2026-11-29", [item("消退苑", 1, 8)]),
                ]
            },
        )
        plan = review_approved(root)
        row = row_for(plan, "消退苑")
        self.assertFalse(row["宽限期"])
        self.assertTrue(row["移除"])
        self.assertEqual(row["原因"], "预警消退")
        apply_review(root, dry_run=False, log=lambda _msg: None)
        saved = json.loads((root / "data" / "listings" / "approved.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["已核小区"]["taopu"], [])
        self.assertEqual(saved["自动移除"][0]["小区"], "消退苑")
        self.assertEqual(saved["自动移除"][0]["原因"], "预警消退")
        self.assertTrue(saved["自动移除"][0]["级别序列"])

    def test_three_consecutive_without_strong_remove(self):
        # After grace, three weak crawls and never two empty alerts.
        docs = [
            plate_doc("2026-11-01", [item("弱连苑", 12, 3)]),
            plate_doc("2026-11-08", [item("弱连苑", 12, 3)]),
            plate_doc("2026-11-15", [item("弱连苑", 12, 3)]),
        ]
        # 弱 / 无 / 弱：连续 3 期没有强，但没有连续 2 期完全无预警。
        docs.extend(
            [
                plate_doc("2026-11-22", [item("弱连苑", 1, 8)]),
                plate_doc("2026-11-29", [item("弱连苑", 5, 4)]),
                plate_doc("2026-12-06", [item("弱连苑", 1, 8)]),
            ]
        )
        root = write_root(approval_for("zhenru", ["弱连苑"], "2026-11-01"), {"zhenru": docs})
        plan = review_approved(root)
        row = row_for(plan, "弱连苑")
        self.assertFalse(row["宽限期"])
        self.assertIsNone(row["最近级别"])
        self.assertEqual(row["连续无预警"], 1)
        self.assertGreaterEqual(row["连续无强"], 3)
        self.assertTrue(row["移除"])

    def test_strong_alert_resets_counters_and_clears_observation(self):
        root = write_root(
            approval_for("guangxin", ["回暖苑"], "2026-11-01"),
            {
                "guangxin": [
                    plate_doc("2026-11-01", [item("回暖苑", 12, 3)]),
                    plate_doc("2026-11-08", [item("回暖苑", 12, 3)]),
                    plate_doc("2026-11-15", [item("回暖苑", 1, 8)]),
                    plate_doc("2026-11-22", [item("回暖苑", 12, 3)]),
                ]
            },
        )
        plan = review_approved(root)
        row = row_for(plan, "回暖苑")
        self.assertEqual(row["最近级别"], "强")
        self.assertFalse(row["降温观察"])
        self.assertFalse(row["移除"])
        self.assertEqual(row["连续无预警"], 0)
        self.assertEqual(row["连续无强"], 0)

    def test_announced_community_is_never_auto_removed(self):
        raw = approval_for("caoyang", ["公告苑"], "2026-11-01")
        raw["核验"] = [
            {
                "板块": "caoyang",
                "小区": "公告苑",
                "状态": "已公告",
                "公告类型": "房屋征收决定",
                "公告日": "2026-01-01",
                "来源URL": "https://example.test/notice",
            }
        ]
        root = write_root(
            raw,
            {
                "caoyang": [
                    plate_doc("2026-11-01", [item("公告苑", 12, 3)]),
                    plate_doc("2026-11-08", [item("公告苑", 12, 3)]),
                    plate_doc("2026-11-15", [item("公告苑", 12, 3)]),
                    plate_doc("2026-11-22", [item("公告苑", 1, 8)]),
                    plate_doc("2026-11-29", [item("公告苑", 1, 8)]),
                ]
            },
        )
        plan = review_approved(root)
        row = row_for(plan, "公告苑")
        self.assertTrue(row["保护"])
        self.assertFalse(row["移除"])
        apply_review(root, dry_run=False, log=lambda _msg: None)
        saved = json.loads((root / "data" / "listings" / "approved.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["已核小区"]["caoyang"], ["公告苑"])

        raw2 = approval_for("caoyang", ["移除苑"], "2026-11-01")
        raw2["已公告移除"] = [{"板块": "caoyang", "小区": "移除苑", "公告日": "2026-01-01", "来源URL": "https://example.test/x"}]
        # Still listed as approved in this fixture to prove protection even if both lists mention it.
        root2 = write_root(
            raw2,
            {
                "caoyang": [
                    plate_doc("2026-11-08", [item("移除苑", 12, 3)]),
                    plate_doc("2026-11-15", [item("移除苑", 12, 3)]),
                    plate_doc("2026-11-22", [item("移除苑", 1, 8)]),
                    plate_doc("2026-11-29", [item("移除苑", 1, 8)]),
                    plate_doc("2026-12-06", [item("移除苑", 1, 8)]),
                ]
            },
        )
        plan2 = review_approved(root2)
        self.assertFalse(row_for(plan2, "移除苑")["移除"])

    def test_missing_row_and_failed_crawl_are_neutral(self):
        root = write_root(
            approval_for("zhenru", ["南大街14弄"], "2026-11-01"),
            {
                "zhenru": [
                    plate_doc("2026-11-08", [item("南大街14弄", 8, 2)]),
                    plate_doc("2026-11-15", [item("南大街14弄", 8, 2)]),
                    plate_doc("2026-11-22", [item("南大街14弄", 8, 2)]),
                    # Old-format crawl: 前2个月为 0 and no 冷启动 row.
                    plate_doc("2026-11-29", [item("其他小区", 1, 4)]),
                    plate_doc("2026-12-06", [item("南大街14弄", 1, 8)]),
                    plate_doc("2026-12-13", [item("南大街14弄", 1, 8)], **{"板块层": {}}),
                ],
            },
        )
        plan = review_approved(root)
        row = row_for(plan, "南大街14弄")
        self.assertIn("2026-11-29:缺行", row["级别序列"])
        self.assertIn("2026-12-13:不完整", row["级别序列"])
        # Only one countable no-alert crawl (12-06); neutrals neither count nor reset.
        self.assertFalse(row["移除"])
        self.assertEqual(row["连续无预警"], 1)

        incomplete = plate_doc("2026-12-20", [item("南大街14弄", 1, 8)])
        incomplete["板块层"] = {}
        self.assertTrue(crawl_incomplete(incomplete))

    def test_removed_community_is_not_readded_when_strong_again(self):
        raw = approval_for("taopu", [], "2026-11-01")
        raw["已核小区"] = {"taopu": []}
        raw["核验"] = []
        raw["自动移除"] = [
            {
                "小区": "回潮苑",
                "板块": "taopu",
                "移除日": "2026-11-29",
                "原因": "预警消退",
                "级别序列": ["2026-11-22:无", "2026-11-29:无"],
            }
        ]
        root = write_root(
            raw,
            {"taopu": [plate_doc("2026-12-06", [item("回潮苑", 12, 3)])]},
        )
        apply_review(root, dry_run=False, log=lambda _msg: None)
        saved = json.loads((root / "data" / "listings" / "approved.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["已核小区"].get("taopu"), [])
        self.assertEqual(saved["自动移除"][0]["小区"], "回潮苑")

    def test_weak_alert_is_never_added_to_approved(self):
        raw = approval_for("guangxin", ["已核苑"], "2026-11-01")
        root = write_root(
            raw,
            {
                "guangxin": [
                    plate_doc("2026-11-08", [item("已核苑", 12, 3), item("新弱苑", 5, 4)]),
                    plate_doc("2026-11-15", [item("已核苑", 12, 3), item("新弱苑", 5, 4)]),
                ]
            },
        )
        apply_review(root, dry_run=False, log=lambda _msg: None)
        saved = json.loads((root / "data" / "listings" / "approved.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["已核小区"]["guangxin"], ["已核苑"])
        self.assertNotIn("新弱苑", saved["已核小区"]["guangxin"])

    def test_dry_run_writes_nothing(self):
        root = write_root(
            approval_for("guangxin", ["测试苑"], "2026-12-01"),
            {"guangxin": [plate_doc("2026-12-08", [item("测试苑", 1, 8)])]},
        )
        before = (root / "data" / "listings" / "approved.json").read_text(encoding="utf-8")
        apply_review(root, dry_run=True, log=lambda _msg: None)
        after = (root / "data" / "listings" / "approved.json").read_text(encoding="utf-8")
        self.assertEqual(before, after)


class ChangfengWriteTests(unittest.TestCase):
    def test_changfeng_writes_when_approved_community_has_no_computable_row(self):
        plate = resolve_plates(CHANGFENG)[0]
        # Only last-month listings: 前 2 个月为 0, so the approved 倍数 row is missing.
        last = [
            ("长风二村长风馨苑1号", "一室", "南", "6", "41"),
            ("长风二村长风馨苑2号", "一室", "南", "6", "42"),
            ("长风新村1号", "一室", "南", "6", "51"),
        ]
        prev = [("长风新村2号", "一室", "南", "6", "52")]
        payloads = {
            ("changfeng", "1个月", 1): (200, json.dumps({"htmlView": listing_html(last, total=3)})),
            ("changfeng", "3个月", 1): (200, json.dumps({"htmlView": listing_html(last + prev, total=4)})),
        }
        source = FakeSource(payloads)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "data" / "listings"
            directory.mkdir(parents=True)
            (directory / "approved.json").write_text(
                json.dumps(
                    {
                        "已核小区": {"changfeng": ["长风二村长风馨苑"]},
                        "核验": [{"板块": "changfeng", "小区": "长风二村长风馨苑", "状态": "保留"}],
                        "已公告移除": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            code, wrote = crawl_plates(
                root,
                source,
                [plate],
                policy=policy([]),
                query_date="2026-12-23",
                dry_run=False,
                log=lambda _msg: None,
            )
            self.assertEqual(code, 0)
            self.assertTrue(wrote)
            path = directory / "changfeng-2026-12-23.json"
            self.assertTrue(path.is_file())
            doc = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(doc["小区"], [])
            self.assertTrue(path.is_file())


class SiteAndRepoTests(unittest.TestCase):
    def test_page_shows_observation_and_auto_removal_history(self):
        out = Path(tempfile.mkdtemp(prefix="huchai-prune-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(out, ignore_errors=True))
        build_site(ROOT, out)
        html = (out / "tiers" / "index.html").read_text(encoding="utf-8")
        self.assertIn("降温观察", html)
        self.assertIn("自动移除", html)
        self.assertIn('id="approved-review"', html)
        data = json.loads((out / "tiers" / "data.json").read_text(encoding="utf-8"))
        self.assertIn("已核小区复核", data)
        self.assertIn("降温观察", data["已核小区复核"])
        self.assertIn("自动移除", data["已核小区复核"])

    def test_review_of_saved_files_does_not_require_live_counts(self):
        plan = review_approved(ROOT)
        self.assertTrue(plan["小区"])
        for row in plan["小区"]:
            self.assertIn("加入日", row)
            self.assertIn("动作", row)
            self.assertIsInstance(row["级别序列"], list)


if __name__ == "__main__":
    unittest.main()
