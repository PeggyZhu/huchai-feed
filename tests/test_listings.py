"""挂牌增速 signal: still-listed counts, kept apart from 成交.

The three 曹杨 estates below are locked to the figures in the frozen copy of
caoyang-2026-12-04.json under tests/fixtures/listings_frozen/. They are listing
counts, not sales. data/listings/ gains a snapshot every crawl, so tests that
read it check invariants only, never figures.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from huchai.build_site import build_site
from huchai.listings import (
    attach_listings,
    build_listings_document,
    listing_report,
    ratio_of,
    ratio_text,
)
from huchai.volume import build_document, dump_text, write_volume_artifacts

ROOT = Path(__file__).resolve().parents[1]
FROZEN_ROOT = ROOT / "tests" / "fixtures" / "listings_frozen"
LISTING_FILE = FROZEN_ROOT / "data" / "listings" / "caoyang-2026-12-04.json"

LOCKED = {
    "曹杨五村": {"近1个月": 18, "前2个月": 19, "倍数": "1.89", "未去重近1个月": 19, "未去重前2个月": 26},
    "曹杨九村": {"近1个月": 6, "前2个月": 7, "倍数": "1.71", "未去重近1个月": 12, "未去重前2个月": 9},
    "曹杨二村": {"近1个月": 5, "前2个月": 3, "倍数": "3.33", "未去重近1个月": 8, "未去重前2个月": 3},
}


class RatioTests(unittest.TestCase):
    def test_ratio_is_exact_and_display_is_two_decimals(self):
        self.assertEqual(ratio_of(18, 19), Fraction(36, 19))
        self.assertEqual(ratio_text(18, 19), "1.89")
        self.assertEqual(ratio_text(6, 7), "1.71")
        self.assertEqual(ratio_text(5, 3), "3.33")
        self.assertEqual(ratio_text(174, 221), "1.57")
        self.assertEqual(ratio_text(126, 171), "1.47")

    def test_zero_base_is_refused_instead_of_invented(self):
        with self.assertRaises(ValueError):
            ratio_of(5, 0)


def build_frozen_document() -> dict:
    """build_document over the real page inputs, but the frozen listing snapshots."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copytree(ROOT / "samples", root / "samples")
        shutil.copytree(ROOT / "data" / "prediction", root / "data" / "prediction")
        shutil.copytree(FROZEN_ROOT / "data" / "listings", root / "data" / "listings")
        return build_document(root)


def newest_listing_files(root: Path) -> dict[str, Path]:
    newest: dict[str, Path] = {}
    for path in sorted((root / "data" / "listings").glob("*-????-??-??.json")):
        if json.loads(path.read_bytes()).get("daily_trial"):
            continue
        newest[path.name[: -len("-YYYY-MM-DD.json")]] = path
    return newest


class ListingFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = json.loads(LISTING_FILE.read_text(encoding="utf-8"))
        cls.document = build_frozen_document()

    def test_only_the_three_approved_estates_are_written(self):
        names = [row["小区"] for row in self.raw["小区"]]
        self.assertEqual(names, ["曹杨五村", "曹杨九村", "曹杨二村"])
        for banned in ("曹杨四村", "桂巷新村", "曹杨三村"):
            self.assertNotIn(banned, names)

    def test_counts_match_the_verified_figures(self):
        by_name = {row["小区"]: row for row in self.document["挂牌信号"]["小区"]}
        self.assertEqual(set(by_name), set(LOCKED))
        for name, expected in LOCKED.items():
            row = by_name[name]
            for key, value in expected.items():
                self.assertEqual(row[key], value, f"{name} {key}")

    def test_ratio_is_recomputed_from_the_counts_not_copied(self):
        for row in self.raw["小区"]:
            self.assertNotIn("倍数", row, row["小区"])
            self.assertEqual(
                self.document_ratio(row["小区"]),
                ratio_text(row["近1个月"], row["前2个月"]),
                row["小区"],
            )

    def document_ratio(self, name):
        return next(row["倍数"] for row in self.document["挂牌信号"]["小区"] if row["小区"] == name)

    def test_board_level_numbers_are_kept(self):
        board = self.document["挂牌信号"]["板块层"]
        self.assertEqual(board["近1个月"], 174)
        self.assertEqual(board["前2个月"], 221)
        self.assertEqual(board["去重近1个月"], 126)
        self.assertEqual(board["去重前2个月"], 171)
        self.assertEqual(board["未去重倍数"], "1.57")
        self.assertEqual(board["去重倍数"], "1.47")

    def test_caveats_are_published_on_the_page_data(self):
        limits = "".join(self.document["挂牌信号"]["限制"])
        self.assertIn("不是成交", limits)
        self.assertIn("前两个月", limits)
        self.assertIn("56", limits)
        self.assertIn("2026-08-26", limits)
        self.assertIn("没有分小区成交", limits)
        self.assertIn("fangdi.json", limits)
        self.assertEqual(self.document["挂牌信号"]["口径"], "挂牌存量")
        self.assertEqual(self.document["挂牌信号"]["查询日"], "2026-12-04")
        self.assertIn("网上房地产", self.document["挂牌信号"]["来源"])

    def test_listing_counts_do_not_land_in_a_deal_field(self):
        for row in self.document["挂牌信号"]["小区"]:
            for key in row:
                self.assertNotIn(key, {"套数", "成交", "成交套数", "量价分", "档位"}, row["小区"])

    def test_inline_block_only_attaches_to_communities_already_on_the_page(self):
        cards = {row["小区"]: row for row in self.document["小区"]}
        # 曹杨二村 already has a 贴边 card, so it shows the 挂牌 block inline.
        self.assertIn("曹杨二村", cards)
        self.assertIn("挂牌信号", cards["曹杨二村"])
        self.assertEqual(cards["曹杨二村"]["档位"], "未分档")
        self.assertEqual(self.document["小区"], self.document["小区"])
        attached = [row["小区"] for row in self.document["小区"] if "挂牌信号" in row]
        self.assertEqual(attached, ["曹杨二村"])

    def test_estates_without_a_page_card_stay_in_the_listing_section_only(self):
        cards = {row["小区"] for row in self.document["小区"]}
        self.assertNotIn("曹杨五村", cards)
        self.assertNotIn("曹杨九村", cards)
        names = [row["小区"] for row in self.document["挂牌信号"]["小区"]]
        self.assertEqual(names, ["曹杨五村", "曹杨九村", "曹杨二村"])

    def test_no_estate_is_promoted_into_the_candidate_list(self):
        before = [row["小区"] for row in build_document(ROOT)["小区"]]
        self.assertEqual(len(before), 13)
        self.assertNotIn("曹杨四村", before)
        self.assertNotIn("桂巷新村", before)

    def test_promoting_an_unknown_estate_is_refused(self):
        listings = {
            "查询日": "2026-12-04",
            "口径": "挂牌存量",
            "小区": [{"小区": "不存在的村", "近1个月": 1, "前2个月": 1, "月均前2个月": 0.5,
                     "倍数": "2.00", "未去重近1个月": 1, "未去重前2个月": 1, "说明": ""}],
        }
        document = {"小区": [{"小区": "曹杨五村"}]}
        attach_listings(document, listings)
        self.assertNotIn("不存在的村", [row["小区"] for row in document["小区"]])

    def test_bad_ratio_in_the_file_is_rejected(self):
        listings = {
            "查询日": "2026-12-04",
            "口径": "挂牌存量",
            "板块层": {"近1个月": 1, "前2个月": 1, "去重近1个月": 1, "去重前2个月": 1},
            "小区": [{"小区": "曹杨五村", "近1个月": 18, "前2个月": 19, "倍数": "2.00",
                     "未去重近1个月": 19, "未去重前2个月": 26}],
        }
        with self.assertRaises(ValueError):
            build_listings_document_for(listings)


class LiveListingInvariantTests(unittest.TestCase):
    """The committed data/listings/ snapshots, checked without pinning any figure."""

    @classmethod
    def setUpClass(cls):
        cls.newest = newest_listing_files(ROOT)
        cls.raw = json.loads(cls.newest["caoyang"].read_text(encoding="utf-8"))
        cls.approved = json.loads((ROOT / "data" / "listings" / "approved.json").read_text(encoding="utf-8"))
        cls.document = build_document(ROOT)
        cls.signal = cls.document["挂牌信号"]

    def test_signal_comes_from_the_newest_caoyang_snapshot(self):
        self.assertEqual(self.signal["查询日"], self.raw["查询日"])
        self.assertEqual([row["小区"] for row in self.signal["小区"]], [row["小区"] for row in self.raw["小区"]])
        self.assertEqual(self.signal["限制"], self.raw["限制"])
        self.assertEqual(self.signal["口径"], "挂牌存量")
        self.assertIn("网上房地产", self.signal["来源"])

    def test_only_approved_caoyang_estates_are_published(self):
        names = [row["小区"] for row in self.signal["小区"]]
        self.assertTrue(names)
        self.assertEqual(len(names), len(set(names)))
        self.assertLessEqual(set(names), set(self.approved["已核小区"]["caoyang"]))

    def test_every_ratio_is_recomputed_from_its_counts(self):
        raw_rows = {row["小区"]: row for row in self.raw["小区"]}
        for row in self.signal["小区"]:
            source = raw_rows[row["小区"]]
            for key in ("近1个月", "前2个月", "未去重近1个月", "未去重前2个月"):
                self.assertEqual(row[key], source[key], f"{row['小区']} {key}")
            self.assertEqual(row["倍数"], ratio_text(row["近1个月"], row["前2个月"]), row["小区"])
            self.assertEqual(Fraction(row["月均前2个月"]), Fraction(row["前2个月"], 2), row["小区"])
        board = self.signal["板块层"]
        for key in ("近1个月", "前2个月", "去重近1个月", "去重前2个月"):
            self.assertEqual(board[key], self.raw["板块层"][key], key)
        self.assertEqual(board["未去重倍数"], ratio_text(board["近1个月"], board["前2个月"]))
        self.assertEqual(board["去重倍数"], ratio_text(board["去重近1个月"], board["去重前2个月"]))
        self.assertLessEqual(board["去重近1个月"], board["近1个月"])
        self.assertLessEqual(board["去重前2个月"], board["前2个月"])

    def test_caveats_state_the_unassigned_count_of_each_snapshot(self):
        limits = "".join(self.signal["限制"])
        for phrase in ("不是成交", "前两个月", "2026-08-26", "没有分小区成交", "fangdi.json"):
            self.assertIn(phrase, limits)
        for slug, path in self.newest.items():
            doc = json.loads(path.read_text(encoding="utf-8"))
            unassigned = doc.get("未归入")
            if not unassigned:
                continue
            total = unassigned["近1个月"] + unassigned["前2个月"]
            self.assertIn(f"{total} 条 3 个月窗口内", "".join(doc["限制"]), slug)


def build_listings_document_for(payload: dict) -> dict:
    """Fold a payload through the same shape checks, in a temp listings dir."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        directory = root / "data" / "listings"
        directory.mkdir(parents=True)
        (directory / "x.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        built = build_listings_document(root)
    built["板块层"].update({"未去重倍数": "1.00", "去重倍数": "1.00"})
    return built


class ListingArtifactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.document = build_document(ROOT)

    def test_committed_data_json_matches_the_generator(self):
        self.assertEqual(
            (ROOT / "site" / "tiers" / "data.json").read_text(encoding="utf-8"),
            dump_text(self.document),
        )

    def test_committed_listing_report_matches_the_generator(self):
        self.assertEqual(
            (ROOT / "samples" / "m2" / "listing_backtest.md").read_text(encoding="utf-8"),
            listing_report(self.document),
        )

    def test_generator_writes_the_report_and_leaves_fangdi_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / "data", root / "data")
            shutil.copytree(ROOT / "samples", root / "samples")
            (root / "site" / "tiers").mkdir(parents=True)
            fangdi = root / "fangdi.json"
            fangdi.write_text("{}\n", encoding="utf-8")
            write_volume_artifacts(root)
            self.assertEqual(fangdi.read_text(encoding="utf-8"), "{}\n")
            report = (root / "samples" / "m2" / "listing_backtest.md").read_text(encoding="utf-8")
            rows = self.document["挂牌信号"]["小区"]
            self.assertTrue(rows)
            for row in rows:
                self.assertIn(f"| {row['小区']} |", report)
                self.assertIn(f"{row['倍数']}×", report)

    def test_generator_report_carries_the_frozen_figures(self):
        report = listing_report(build_frozen_document())
        self.assertIn("查询日 2026-12-04", report)
        self.assertIn("| 曹杨二村 | 5 | 3 | 1.5 | 3.33× | 8 / 3 |", report)
        self.assertIn("近 1 个月 174 条、前 2 个月 221 条，倍数 1.57×", report)

    def test_build_publishes_the_listing_section(self):
        fangdi = (ROOT / "fangdi.json").read_bytes()
        out = Path(tempfile.mkdtemp(prefix="huchai-listings-"))
        self.addCleanup(lambda: shutil.rmtree(out, ignore_errors=True))
        build_site(ROOT, out)
        self.assertEqual((ROOT / "fangdi.json").read_bytes(), fangdi)
        data = json.loads((out / "tiers" / "data.json").read_text(encoding="utf-8"))
        self.assertTrue(data["挂牌信号"]["小区"])
        self.assertEqual(data["挂牌信号"]["小区"], self.document["挂牌信号"]["小区"])
        html = (out / "tiers" / "index.html").read_text(encoding="utf-8")
        self.assertIn("挂牌增速", html)
        self.assertIn('id="listings"', html)

    def test_other_plates_load_as_candidates_only_and_leave_approved_alone(self):
        data = json.loads((ROOT / "site" / "tiers" / "data.json").read_text(encoding="utf-8"))
        signal = data["挂牌信号"]
        plates = {item["slug"]: item for item in signal["其他板块"]}
        newest = newest_listing_files(ROOT)
        self.assertEqual(set(plates), set(newest) - {"caoyang"})
        approved_file = json.loads((ROOT / "data" / "listings" / "approved.json").read_text(encoding="utf-8"))
        approved_caoyang = {row["小区"] for row in signal["小区"]}
        for slug, plate in plates.items():
            self.assertEqual(plate["查询日"], newest[slug].stem[-len("YYYY-MM-DD"):], slug)
            candidates = {row["小区"] for row in plate["候选"]}
            own_approved = {row["小区"] for row in plate["小区"]}
            self.assertFalse(approved_caoyang & candidates, slug)
            self.assertFalse(own_approved & candidates, slug)
            self.assertLessEqual(own_approved, set(approved_file["已核小区"].get(slug, [])), slug)
            for row in plate["候选"]:
                self.assertIn(row["键类型"], {"名称", "路弄", "路号"}, f"{slug} {row['小区']}")
                self.assertEqual(row["状态"], "待人工确认", f"{slug} {row['小区']}")
                self.assertEqual(row["倍数"], ratio_text(row["近1个月"], row["前2个月"]), f"{slug} {row['小区']}")

    def test_frozen_other_plates_keep_their_candidates_and_key_types(self):
        signal = build_listings_document(FROZEN_ROOT)
        self.assertEqual(len(signal["小区"]), 3)
        plates = {item["slug"]: item for item in signal["其他板块"]}
        self.assertEqual(set(plates), {"changshou", "changzheng", "guangxin"})
        self.assertEqual([row["小区"] for row in plates["changzheng"]["候选"]], ["建德花园", "金沙江路2299弄"])
        self.assertEqual([row["键类型"] for row in plates["changzheng"]["候选"]], ["名称", "路弄"])
        self.assertEqual(plates["changshou"]["候选"], [])
        self.assertEqual([row["小区"] for row in plates["guangxin"]["小区"]], ["宜川一村", "宜川三村", "宜川四村"])
        approved = {row["小区"] for row in signal["小区"]}
        for plate in plates.values():
            self.assertFalse(approved & {row["小区"] for row in plate["候选"]})

    def test_other_plate_loader_takes_newest_file_and_skips_caoyang(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "data" / "listings"
            directory.mkdir(parents=True)
            board = {"近1个月": 6, "前2个月": 8, "去重近1个月": 5, "去重前2个月": 6}
            old = {"板块": "甲板块", "查询日": "2026-11-01", "板块层": board, "候选": []}
            new = {
                "板块": "甲板块",
                "查询日": "2026-12-05",
                "板块层": board,
                "候选": [{"小区": "甲苑", "近1个月": 5, "前2个月": 2, "未去重近1个月": 5, "未去重前2个月": 2, "倍数": "5.00"}],
                "未归入": {"近1个月": 1, "前2个月": 2},
            }
            (directory / "jia-2026-11-01.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
            (directory / "jia-2026-12-05.json").write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
            (directory / "caoyang-2026-12-04.json").write_text("{}", encoding="utf-8")
            from huchai.listings import load_other_plates

            plates = load_other_plates(Path(tmp))
            self.assertEqual([p["slug"] for p in plates], ["jia"])
            self.assertEqual(plates[0]["查询日"], "2026-12-05")
            self.assertEqual(plates[0]["候选"][0]["倍数"], "5.00")


if __name__ == "__main__":
    unittest.main()
