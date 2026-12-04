"""Fallback recogniser: 地名+N+村, named estates, named 大厦, 路+弄 / 路+号 pseudo keys."""

from __future__ import annotations

import unittest

from huchai.listings_crawl import (
    ListingRow,
    assign_community,
    build_signal,
    key_kind,
    resolve_plates,
)


class FallbackRecogniserTests(unittest.TestCase):
    def test_numbered_village_with_masked_suffix_and_road_after_it(self):
        self.assertEqual(assign_community("宜川六村"), "宜川六村")
        self.assertEqual(assign_community("宜川三村36号4层15、16***"), "宜川三村")
        self.assertEqual(assign_community("宜川三村-中山北路1297弄"), "宜川三村")
        self.assertEqual(assign_community("岚皋路石岚三村61***"), "石岚三村")
        self.assertEqual(assign_community("邮电三村"), "邮电三村")

    def test_named_estates_fold_phases_and_match_only_at_the_start(self):
        self.assertEqual(assign_community("中星海上名庭（一期）"), "中星海上名庭")
        self.assertEqual(assign_community("上海香溢花城二期"), "上海香溢花城")
        self.assertEqual(assign_community("阳光世家"), "阳光世家")
        self.assertIsNone(assign_community("某某上河湾外"))

    def test_named_big_building(self):
        self.assertEqual(assign_community("石泉大厦"), "石泉大厦")
        self.assertEqual(assign_community("中山北路华经大厦"), "华经大厦")

    def test_complete_lane_or_number_becomes_a_pseudo_key(self):
        self.assertEqual(assign_community("长寿路800弄"), "长寿路800弄")
        self.assertEqual(assign_community("石泉路18弄9号1701；14号地下1层车位（人防子母***"), "石泉路18弄")
        self.assertEqual(assign_community("澳门路88号"), "澳门路88号")
        self.assertEqual(assign_community("金沙江路2319-2379号"), "金沙江路2319-2379号")
        self.assertEqual(assign_community("太浜巷-岚皋路166弄"), "岚皋路166弄")

    def test_roads_masked_numbers_and_truncated_names_stay_unassigned(self):
        for text in ("梅川路", "江宁路111***", "万航渡后***", "信仪新", "石泉五", "路129弄6***", "太浜巷-赵家宅", "大华?荟"):
            self.assertIsNone(assign_community(text), text)

    def test_original_patterns_still_win(self):
        self.assertEqual(assign_community("曹杨五村1号"), "曹杨五村")
        self.assertEqual(assign_community("管弄新村12号"), "管弄新村")
        self.assertEqual(assign_community("长风新村3号"), "长风新村")

    def test_key_kind(self):
        self.assertEqual(key_kind("长寿路800弄"), "路弄")
        self.assertEqual(key_kind("澳门路88号"), "路号")
        self.assertEqual(key_kind("宜川三村"), "名称")


class PseudoKeySignalTests(unittest.TestCase):
    def test_hot_pseudo_key_is_a_candidate_with_its_kind_and_never_published(self):
        plate = resolve_plates("2c466ff1c1f4f80e")[0]
        last = [ListingRow("长寿路800弄", "一室", "南", "6", str(40 + i)) for i in range(5)]
        prev = [ListingRow("长寿路800弄", "一室", "南", "6", str(60 + i)) for i in range(2)]
        doc = build_signal(last, last + prev, query_date="2026-12-05", plate=plate, approved=())
        self.assertEqual(doc["小区"], [])
        self.assertEqual([(c["小区"], c["键类型"], c["状态"]) for c in doc["候选"]], [("长寿路800弄", "路弄", "待人工确认")])
        self.assertEqual(doc["未归入"]["近1个月"], 0)
        self.assertTrue(any("伪小区键" in text for text in doc["限制"]))

    def test_masked_road_rows_stay_in_unassigned(self):
        plate = resolve_plates("2c466ff1c1f4f80e")[0]
        last = [ListingRow("江宁路111***", "一室", "南", "6", str(40 + i)) for i in range(5)]
        prev = [ListingRow("江宁路111***", "一室", "南", "6", str(60 + i)) for i in range(2)]
        doc = build_signal(last, last + prev, query_date="2026-12-05", plate=plate, approved=())
        self.assertEqual(doc["候选"], [])
        self.assertEqual(doc["未归入"]["近1个月"], 5)


if __name__ == "__main__":
    unittest.main()
