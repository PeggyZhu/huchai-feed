"""data/listings/approved.json: per-plate 已核小区, 核验 records, 已公告移除."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from huchai.listings import build_listings_document, listing_report, load_approval_review
from huchai.listings_crawl import (
    ListingRow,
    announced_names,
    approved_names,
    build_signal,
    resolve_plates,
)

ROOT = Path(__file__).resolve().parents[1]
CUTOFF = dt.date(2026, 9, 5)


def _rows(name: str, last: int, prev: int):
    one = [ListingRow(name, "一室", "南", "6", str(40 + i)) for i in range(last)]
    two = [ListingRow(name, "一室", "南", "6", str(80 + i)) for i in range(prev)]
    return one, two


class ApprovedFileTests(unittest.TestCase):
    def _root(self, approval: dict | None) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "data" / "listings").mkdir(parents=True)
        if approval is not None:
            (root / "data" / "listings" / "approved.json").write_text(
                json.dumps(approval, ensure_ascii=False), encoding="utf-8"
            )
        return root

    def test_approved_file_wins_and_missing_file_keeps_old_rule(self):
        self.assertEqual(approved_names(self._root(None), "caoyang"), ("曹杨五村", "曹杨九村", "曹杨二村"))
        self.assertEqual(approved_names(self._root(None), "guangxin"), ())
        root = self._root({"已核小区": {"guangxin": ["宜川三村", " "]}})
        self.assertEqual(approved_names(root, "guangxin"), ("宜川三村",))
        # A plate that is not in the file still falls back.
        self.assertEqual(approved_names(root, "caoyang"), ("曹杨五村", "曹杨九村", "曹杨二村"))

    def test_announced_is_never_a_candidate_even_when_hot(self):
        plate = resolve_plates("2c466ff1c1f4f80e")[0]
        last, prev = _rows("宜川三村", 8, 2)
        doc = build_signal(last, last + prev, query_date="2026-12-05", plate=plate, approved=(), announced=("宜川三村",))
        self.assertEqual(doc["候选"], [])
        self.assertEqual([(r["小区"], r["状态"]) for r in doc["其他小区"]], [("宜川三村", "已公告拆迁")])
        doc = build_signal(last, last + prev, query_date="2026-12-05", plate=plate, approved=())
        self.assertEqual([r["小区"] for r in doc["候选"]], ["宜川三村"])

    def test_announced_names_reads_removed_list_per_plate(self):
        root = self._root({"已公告移除": [{"板块": "guangxin", "小区": "宜川三村"}, {"板块": "caoyang", "小区": "曹杨二村"}]})
        self.assertEqual(announced_names(root, "guangxin"), ("宜川三村",))
        self.assertEqual(announced_names(self._root(None), "guangxin"), ())

    def test_review_needs_a_record_for_every_approved_name(self):
        root = self._root({"已核小区": {"guangxin": ["宜川三村"]}, "核验": []})
        with self.assertRaises(ValueError):
            load_approval_review(root)
        root = self._root({"已核小区": {}, "核验": [], "已公告移除": [{"小区": "x", "公告日": "2026-01-01"}]})
        with self.assertRaises(ValueError):
            load_approval_review(root)


class RepoApprovalTests(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads((ROOT / "data/listings/approved.json").read_text(encoding="utf-8"))

    def test_guangxin_has_the_three_yichuan_villages_approved_not_candidates(self):
        guangxin = self.raw["已核小区"]["guangxin"]
        self.assertEqual(guangxin[:3], ["宜川一村", "宜川三村", "宜川四村"])
        self.assertEqual(len(guangxin), len(set(guangxin)))
        doc = json.loads((ROOT / "data/listings/guangxin-2026-12-05.json").read_text(encoding="utf-8"))
        self.assertEqual([r["小区"] for r in doc["小区"]], ["宜川一村", "宜川三村", "宜川四村"])
        self.assertFalse({"宜川一村", "宜川三村", "宜川四村"} & {r["小区"] for r in doc["候选"]})

    def test_every_approved_name_has_a_review_and_removed_ones_are_old_enough(self):
        reviewed = {(r["板块"], r["小区"]) for r in self.raw["核验"]}
        for slug, names in self.raw["已核小区"].items():
            for name in names:
                self.assertIn((slug, name), reviewed)
        for item in self.raw["已公告移除"]:
            self.assertLess(dt.date.fromisoformat(item["公告日"]), CUTOFF)
            self.assertTrue(item["来源URL"].startswith("https://"))
            self.assertNotIn(item["小区"], self.raw["已核小区"].get(item["板块"], []))
        for item in self.raw["核验"]:
            if item["状态"].startswith("保留") and item.get("公告日"):
                self.assertTrue(item["来源URL"].startswith("https://"))

    def test_document_and_report_carry_approved_rows_and_review(self):
        doc = build_listings_document(ROOT)
        plates = {p["slug"]: p for p in doc["其他板块"]}
        approved = self.raw["已核小区"]
        guangxin_rows = [r["小区"] for r in plates["guangxin"]["小区"]]
        self.assertEqual(guangxin_rows[:3], ["宜川一村", "宜川三村", "宜川四村"])
        self.assertLessEqual(set(guangxin_rows), set(approved["guangxin"]))
        self.assertEqual(plates["changzheng"]["小区"], [])
        # Every approved community carries a 核验 record; reviews may also cover
        # checked communities that were kept as candidates.
        self.assertGreaterEqual(len(doc["小区核验"]["核验"]), sum(len(v) for v in approved.values()))
        text = listing_report({"挂牌信号": doc})
        self.assertIn("已核小区的公告核验", text)
        self.assertIn("| 已核小区 |", text)


if __name__ == "__main__":
    unittest.main()
