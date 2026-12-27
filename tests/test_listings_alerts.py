"""挂牌异动预警: exact binomial test, 冷启动, levels, 画像, 片区, local archive, cross-snapshot, page."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from fractions import Fraction
from math import comb
from pathlib import Path

from huchai.build_site import build_site
from huchai.listings_alerts import (
    archive_records,
    base_level,
    binomial_tail,
    build_alert_document,
    chance,
    demote,
    diff_archives,
    evaluate_snapshot,
    guard_rows_dir,
    judge_profile,
    plate_p0,
    previous_archive,
    read_row_archive,
    road_of_address,
    series_area,
    track,
    write_row_archive,
)
from huchai.listings_crawl import ListingRow, build_signal, crawl_plates, resolve_plates, run_listings
from test_listings_plates import FakeSource, listing_html, policy

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "listings"
FROZEN_ROOT = ROOT / "tests" / "fixtures" / "listings_frozen"
CHANGFENG = "0abba635c472ca8c"
WANLI = "bd50662b596ab9da"  # 万里: no approved 小区, so the fixture replay can write it


def listing(address, area="50", floors="6", layout="二室一厅", orientation="南"):
    return ListingRow(address, layout, orientation, floors, area)


def item(name, last, previous, kind="名称", raw_last=None, raw_prev=None, status="未达热度"):
    return {
        "小区": name,
        "近1个月": last,
        "前2个月": previous,
        "未去重近1个月": last if raw_last is None else raw_last,
        "未去重前2个月": previous if raw_prev is None else raw_prev,
        "键类型": kind,
        "状态": status,
    }


def plate_doc(date, rows, d1=100, d2=200, **extra):
    """p0 = 100 / 300 = 1/3 unless d1/d2 are given."""
    return {
        "板块": "普陀区 测试板块",
        "查询日": date,
        "板块层": {"近1个月": d1, "前2个月": d2, "去重近1个月": d1, "去重前2个月": d2},
        "小区": [],
        "候选": [],
        "其他小区": rows,
        "未归入": {"近1个月": 0, "前2个月": 0},
        **extra,
    }


def write_docs(root: Path, slug: str, docs: list[dict]) -> None:
    directory = root / "data" / "listings"
    directory.mkdir(parents=True, exist_ok=True)
    for doc in docs:
        (directory / f"{slug}-{doc['查询日']}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


class BinomialTests(unittest.TestCase):
    def test_tail_is_exact(self):
        p = Fraction(2, 5)
        expected = sum(comb(7, i) * p**i * (1 - p) ** (7 - i) for i in range(5, 8))
        self.assertEqual(binomial_tail(7, 5, p), expected)
        self.assertIsInstance(binomial_tail(7, 5, p), Fraction)
        self.assertEqual(binomial_tail(5, 0, p), 1)
        self.assertEqual(binomial_tail(3, 4, p), 0)

    def test_p0_is_r0_over_r0_plus_2(self):
        r0 = Fraction(2 * 649, 961)
        self.assertEqual(plate_p0(649, 961), r0 / (r0 + 2))
        self.assertIsNone(plate_p0(5, 0))

    def test_cold_start_chance_is_p0_to_the_l(self):
        p0 = plate_p0(649, 961)
        self.assertEqual(chance(4, 0, p0), p0**4)
        self.assertEqual(chance(3, 0, p0), p0**3)

    def test_real_guangxin_candidate(self):
        # 金原新苑 5/2 in 光新 (649/961): about 9.9%.
        q = chance(5, 2, plate_p0(649, 961))
        self.assertTrue(Fraction(98, 1000) < q < Fraction(100, 1000))
        self.assertEqual(base_level(5, 2, q), "弱")


class LevelTests(unittest.TestCase):
    def test_cold_start_boundaries(self):
        self.assertIsNone(base_level(2, 0, Fraction(1, 100)))
        self.assertEqual(base_level(3, 0, Fraction(9, 10)), "弱")
        self.assertEqual(base_level(4, 0, Fraction(9, 10)), "强")

    def test_equal_sign_boundaries(self):
        five, fifteen = Fraction(5, 100), Fraction(15, 100)
        tiny = Fraction(1, 10**9)
        self.assertEqual(base_level(4, 1, five), "强")
        self.assertEqual(base_level(4, 1, five + tiny), "弱")
        self.assertEqual(base_level(3, 1, five), "弱")
        self.assertEqual(base_level(3, 1, fifteen), "弱")
        self.assertIsNone(base_level(3, 1, fifteen + tiny))
        self.assertIsNone(base_level(2, 1, Fraction(0)))

    def test_demote(self):
        self.assertEqual(demote("强", 1), "弱")
        self.assertIsNone(demote("强", 2))
        self.assertIsNone(demote("弱", 1))
        self.assertEqual(demote("强", 0), "强")

    def test_profile_judgement(self):
        self.assertEqual(judge_profile({"总楼层中位数": 6, "面积中位数": "52.5"}), "老公房")
        self.assertEqual(judge_profile({"总楼层中位数": 7, "面积中位数": "70"}), "老公房")
        self.assertEqual(judge_profile({"总楼层中位数": 8, "面积中位数": "50"}), "非老公房")
        self.assertEqual(judge_profile({"总楼层中位数": 6, "面积中位数": "70.1"}), "非老公房")
        self.assertEqual(judge_profile({"总楼层中位数": None, "面积中位数": "50"}), "未知")
        self.assertEqual(judge_profile(None), "未知")


class EvaluateTests(unittest.TestCase):
    def test_levels_tags_and_demotions(self):
        # p0 = 1/3. 4/1 -> q = 11/243 (强); 3/1 -> q = 1/9 (弱).
        doc = plate_doc(
            "2026-12-05",
            [
                item("老苑", 4, 1),
                item("高楼苑", 4, 1),
                item("某路8号", 4, 1, kind="路号"),
                item("塔楼路9号", 4, 1, kind="路号"),
                item("某路1弄", 3, 1, kind="路弄"),
                item("热苑", 6, 2, raw_last=13, raw_prev=5),
                item("冷苑", 3, 0),
                item("公告苑", 4, 0, status="已公告拆迁"),
                item("移除苑", 4, 0),
            ],
            画像={
                "老苑": {"总楼层中位数": 6, "面积中位数": "50", "套数": 5},
                "高楼苑": {"总楼层中位数": 18, "面积中位数": "90", "套数": 5},
                "塔楼路9号": {"总楼层中位数": 25, "面积中位数": "88", "套数": 5},
            },
        )
        result = evaluate_snapshot(doc, approved=set(), announced={"移除苑"})
        self.assertEqual(result["老苑"]["级别"], "强")
        self.assertEqual(result["老苑"]["画像"]["判定"], "老公房")
        self.assertEqual(result["高楼苑"]["原始级别"], "强")
        self.assertEqual(result["高楼苑"]["级别"], "弱")
        self.assertEqual(result["高楼苑"]["降级原因"], ["非老公房画像"])
        self.assertEqual(result["某路8号"]["级别"], "弱")
        self.assertEqual(result["某路8号"]["降级原因"], ["单栋路号"])
        self.assertIsNone(result["塔楼路9号"]["级别"])
        self.assertEqual(result["某路1弄"]["级别"], "弱")
        self.assertIn("地址推定", result["某路1弄"]["标签"])
        self.assertIn("原热度", result["热苑"]["标签"])
        self.assertIn("重复挂牌多", result["热苑"]["标签"])
        self.assertEqual(result["冷苑"]["级别"], "弱")
        self.assertIn("冷启动", result["冷苑"]["标签"])
        self.assertIsNone(result["冷苑"]["相对倍数"])
        self.assertNotIn("公告苑", result)
        self.assertNotIn("移除苑", result)

    def test_duplicate_tag_needs_more_than_twice(self):
        doc = plate_doc("2026-12-05", [item("甲苑", 2, 2, raw_last=4, raw_prev=4), item("乙苑", 2, 2, raw_last=5, raw_prev=4)])
        result = evaluate_snapshot(doc, set(), set())
        self.assertNotIn("重复挂牌多", result["甲苑"]["标签"])
        self.assertIn("重复挂牌多", result["乙苑"]["标签"])


class EnrichTests(unittest.TestCase):
    def test_build_signal_keeps_cold_start_profiles_and_masked_roads(self):
        last = [
            listing("新冒小区1号", area="40"),
            listing("新冒小区2号", area="41"),
            listing("新冒小区3号", area="42"),
            listing("新冒小区3号", area="42"),
            listing("新冒小区4号", area="60", floors="共7层"),
            listing("中山北路124***", area="45"),
            listing("中山北路218***", area="46"),
            listing("老楼小区1号", area="70"),
        ]
        prev = [listing("老楼小区2号", area="71"), listing("中山北路176***", area="47")]
        document = build_signal(last, last + prev, query_date="2026-12-05", approved=())
        cold = {row["小区"]: row for row in document["冷启动"]}
        self.assertEqual(cold["新冒小区"]["近1个月"], 4)
        self.assertEqual(cold["新冒小区"]["未去重近1个月"], 5)
        self.assertEqual(cold["新冒小区"]["前2个月"], 0)
        self.assertNotIn("老楼小区", cold)
        self.assertEqual(document["画像"]["新冒小区"], {"总楼层中位数": 6, "面积中位数": "41.5", "套数": 4})
        self.assertEqual(document["画像"]["老楼小区"]["面积中位数"], "70.5")
        roads = {row["路段"]: row for row in document["未归入"]["路段"]}
        self.assertEqual(roads["中山北路"]["近1个月"], 2)
        self.assertEqual(roads["中山北路"]["前2个月"], 1)
        self.assertIn("新冒小区", "".join(document["限制"]))

    def test_road_and_series_keys(self):
        self.assertEqual(road_of_address("中山北路124***"), "中山北路")
        self.assertIsNone(road_of_address("中山北"))
        self.assertEqual(series_area("宜川三村"), "宜川片")
        self.assertIsNone(series_area("曹杨新村"))


class AreaTests(unittest.TestCase):
    def test_series_and_masked_road_area(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc = plate_doc(
                "2026-12-05",
                [item("宜川一村", 3, 1), item("宜川二村", 3, 1), item("宜川五村", 1, 4), item("中潭路100弄", 2, 1, kind="路弄")],
            )
            doc["未归入"]["路段"] = [{"路段": "中潭路", "近1个月": 2, "前2个月": 0, "未去重近1个月": 2, "未去重前2个月": 0}]
            write_docs(root, "testa", [doc])
            alerts = build_alert_document(root)
        areas = {area["片区"]: area for area in alerts["片区"]}
        self.assertIn("宜川片", areas)
        self.assertTrue(any("2 个小区各自达到弱以上" in text for text in areas["宜川片"]["触发"]))
        self.assertEqual((areas["宜川片"]["近1个月"], areas["宜川片"]["前2个月"]), (7, 6))
        road = areas["中潭路沿线"]
        self.assertEqual([m["名称"] for m in road["成员"]], ["中潭路100弄", "中潭路（门牌遮挡）"])
        names = {row["小区"] for row in alerts["条目"]}
        self.assertNotIn("中潭路（门牌遮挡）", names)
        by_name = {row["小区"]: row for row in alerts["条目"]}
        self.assertEqual(by_name["宜川一村"]["片区"], "宜川片")
        self.assertIn("宜川片", {row["小区"] for row in alerts["待核验"]})


class TrackTests(unittest.TestCase):
    def test_streaks_fallback_and_drop(self):
        self.assertEqual(track([("2026-12-01", True)])["状态"], "新出现")
        state = track([("2026-11-10", True), ("2026-11-17", False), ("2026-11-24", False), ("2026-12-01", True), ("2026-12-08", True)])
        self.assertEqual((state["状态"], state["首次出现日"], state["连续次数"]), ("持续", "2026-11-10", 2))
        state = track([("2026-11-10", True), ("2026-11-17", False), ("2026-11-24", False), ("2026-12-01", False), ("2026-12-08", True)])
        self.assertEqual((state["状态"], state["首次出现日"]), ("新出现", "2026-12-08"))
        self.assertEqual(track([("2026-12-01", True), ("2026-12-08", False)])["状态"], "观察中")
        self.assertEqual(
            track([("2026-11-10", True), ("2026-11-17", False), ("2026-11-24", False), ("2026-12-01", False)])["状态"], "回落"
        )
        self.assertEqual(track([("2026-10-01", True), ("2026-12-08", False)])["状态"], "移出")
        self.assertEqual(track([("2026-12-08", False)])["状态"], None)

    def test_daily_queries_do_not_accelerate_weekly_confirmation(self):
        hits = [(f"2026-12-{day:02}", True) for day in range(1, 9)]
        self.assertFalse(track(hits[:-1])["上次触发"])
        self.assertTrue(track(hits)["上次触发"])
        self.assertFalse(track(hits[:1] + [("2026-12-07", False)] + hits[-1:])["上次触发"])
        series = hits[:1] + [(f"2026-12-{day:02}", False) for day in range(2, 23)]
        self.assertEqual(track(series[:-1])["状态"], "观察中")
        self.assertEqual(track(series)["状态"], "回落")
        self.assertEqual(track([series[0], series[-1]])["未触发次数"], 1)

    def test_trial_files_never_advance_alert_history(self):
        docs = [plate_doc("2026-12-01", [item("甲苑", 3, 1)])]
        docs.extend(dict(plate_doc(day, []), daily_trial=True)
                    for day in ("2026-12-08", "2026-12-15", "2026-12-22"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_docs(root, "testa", docs)
            alerts = build_alert_document(root)
        self.assertFalse(alerts["回落观察"])
        self.assertEqual(alerts["条目"][0]["级别"], "弱")

    def test_history_drives_persistence_fallback_and_trend(self):
        weak = lambda name: item(name, 3, 1)  # noqa: E731
        docs = [
            plate_doc("2026-10-01", [weak("丁苑")]),
            plate_doc("2026-11-10", [weak("甲苑"), weak("乙苑")]),
            plate_doc("2026-11-17", []),
            plate_doc("2026-11-24", []),
            plate_doc("2026-12-01", [weak("甲苑"), weak("丙苑")]),
            plate_doc("2026-12-08", [weak("甲苑"), item("丙苑", 1, 3)]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_docs(root, "testa", docs)
            alerts = build_alert_document(root)
        jia = {row["小区"]: row for row in alerts["条目"]}["甲苑"]
        self.assertEqual(jia["原始级别"], "弱")
        self.assertEqual(jia["级别"], "强")
        self.assertIn("持续", jia["标签"])
        self.assertEqual((jia["状态"], jia["首次出现日"], jia["连续次数"]), ("持续", "2026-11-10", 2))
        self.assertEqual([p["查询日"] for p in jia["趋势"]], ["2026-11-10", "2026-12-01", "2026-12-08"])
        fallback = {row["小区"]: row["状态"] for row in alerts["回落观察"]}
        self.assertEqual(fallback, {"丙苑": "观察中", "乙苑": "回落"})
        self.assertEqual(alerts["摘要"]["强"], 1)


class ArchiveTests(unittest.TestCase):
    def test_round_trip_and_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows_dir = Path(tmp)
            last = [listing("长风新村1号"), listing("路名\t带制表符")]
            path = write_row_archive(rows_dir, "testa", "2026-12-01", last, [listing("华阳苑1号")])
            records = read_row_archive(path)
            self.assertEqual([r["窗口"] for r in records], ["近1个月", "近1个月", "前2个月"])
            self.assertEqual(records[0]["小区"], "长风新村")
            self.assertEqual(records[1]["坐落"], "路名 带制表符")
            write_row_archive(rows_dir, "testa", "2026-11-24", last, [])
            write_row_archive(rows_dir, "testb", "2026-12-07", last, [])
            self.assertEqual(previous_archive(rows_dir, "testa", "2026-12-08")[0], "2026-12-01")
            self.assertEqual(previous_archive(rows_dir, "testa", "2026-12-01")[0], "2026-11-24")
            self.assertIsNone(previous_archive(rows_dir, "testa", "2026-11-24"))
            self.assertIsNone(previous_archive(rows_dir / "missing", "testa", "2026-12-08"))

    def test_diff_new_removed_and_gap_limits(self):
        before = archive_records([listing("华阳苑1号", area="51"), listing("华阳苑2号", area="52")], [listing("金沙苑1号")])
        after = archive_records([listing("白玉苑1号")], [listing("金沙苑1号")])
        diff = diff_archives(before, after, "2026-12-01", "2026-12-08")
        self.assertEqual(diff["间隔天数"], 7)
        self.assertEqual(diff["板块新挂"], 1)
        self.assertEqual(diff["板块撤牌"], 2)
        self.assertEqual(diff["小区"]["白玉苑"]["新挂"], 1)
        self.assertEqual(diff["小区"]["华阳苑"], {"新挂": 0, "当前": 0, "撤牌": 2, "上期近1月": 2})
        self.assertNotIn("金沙苑", diff["小区"])
        far = diff_archives(before, after, "2026-10-01", "2026-12-08")
        self.assertFalse(far["撤牌可算"])
        self.assertTrue(far["新挂可算"])
        self.assertIsNone(far["板块撤牌"])
        self.assertFalse(diff_archives(before, after, "2026-09-01", "2026-12-08")["新挂可算"])
        self.assertIsNone(diff_archives(before, after, "2026-12-08", "2026-12-08"))

    def test_rows_dir_must_stay_outside_the_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            with self.assertRaises(ValueError):
                guard_rows_dir(root / "data" / "rows", root)
            self.assertEqual(guard_rows_dir(Path(tmp) / "rows", root), (Path(tmp) / "rows").resolve())


def pages(rows, plate, label):
    chunks = [rows[i : i + 10] for i in range(0, len(rows), 10)] or [[]]
    return {
        (plate, label, index): (200, json.dumps({"htmlView": listing_html(chunk, total=len(rows))}))
        for index, chunk in enumerate(chunks, start=1)
    }


def snapshot_payloads(last, prev):
    payloads = {}
    payloads.update(pages(last, "changfeng", "1个月"))
    payloads.update(pages(last + prev, "changfeng", "3个月"))
    return payloads


def cells(address, area):
    return (address, "一室", "南", "6", str(area))


class CrossSnapshotTests(unittest.TestCase):
    def crawl(self, root, rows_dir, date, last, prev, logs):
        plate = resolve_plates(CHANGFENG)[0]
        return crawl_plates(
            root,
            FakeSource(snapshot_payloads(last, prev)),
            [plate],
            policy=policy([]),
            query_date=date,
            rows_dir=rows_dir,
            log=logs.append,
        )

    def test_new_and_removed_across_two_local_archives(self):
        filler = [cells(f"金沙苑{i}号", 60 + i) for i in range(20)]
        first_last = [cells(f"江宁小区{i}号", 40 + i) for i in range(4)] + [cells("长风新村0号", 30)]
        second_last = [cells(f"长风新村{i}号", 31 + i) for i in range(4)] + [cells("长风新村0号", 30)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            rows_dir = Path(tmp) / "rows"
            (root / "data" / "listings").mkdir(parents=True)
            logs: list[str] = []
            code, wrote = self.crawl(root, rows_dir, "2026-12-01", first_last, filler, logs)
            self.assertEqual((code, wrote), (0, True))
            first = json.loads((root / "data" / "listings" / "changfeng-2026-12-01.json").read_text(encoding="utf-8"))
            self.assertNotIn("跨快照", first)
            self.assertTrue(any("没有更早的逐套存档" in line for line in logs))
            self.assertTrue((rows_dir / "changfeng-2026-12-01.tsv").is_file())
            self.assertEqual(list(root.rglob("*.tsv")), [])

            code, wrote = self.crawl(root, rows_dir, "2026-12-08", second_last, filler, logs)
            self.assertEqual((code, wrote), (0, True))
            second = json.loads((root / "data" / "listings" / "changfeng-2026-12-08.json").read_text(encoding="utf-8"))
            cross = second["跨快照"]
            self.assertEqual((cross["上次查询日"], cross["间隔天数"]), ("2026-12-01", 7))
            self.assertEqual(cross["板块新挂"], 4)
            self.assertEqual(cross["板块撤牌"], 4)
            self.assertEqual(cross["小区"]["长风新村"]["新挂"], 4)
            self.assertEqual(cross["小区"]["江宁小区"]["撤牌"], 4)

            alerts = build_alert_document(root)
            by_name = {row["小区"]: row for row in alerts["条目"]}
            self.assertIn("新挂集中", by_name["长风新村"]["标签"])
            self.assertEqual(by_name["长风新村"]["新挂"], 4)
            self.assertIn("异动待核", by_name["江宁小区"]["标签"])
            self.assertIsNone(by_name["江宁小区"]["级别"])
            self.assertNotIn("冷启动", by_name["江宁小区"]["标签"])
            overview = {plate["slug"]: plate for plate in alerts["板块概览"]}["changfeng"]
            self.assertEqual(overview["跨快照"]["状态"], "有")
            self.assertIn("江宁小区", {row["小区"] for row in alerts["待核验"]})

    def test_no_local_archive_degrades_to_single_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_docs(root, "testa", [plate_doc("2026-12-05", [item("冷苑", 4, 0)])])
            alerts = build_alert_document(root)
        self.assertEqual(alerts["板块概览"][0]["跨快照"]["状态"], "无本机存档")
        row = alerts["条目"][0]
        self.assertEqual((row["小区"], row["级别"], row["新挂"], row["撤牌"]), ("冷苑", "强", None, None))
        self.assertEqual(alerts["摘要"]["强"], 1)


class PublishTests(unittest.TestCase):
    def test_old_format_caoyang_file_is_read(self):
        alerts = build_alert_document(FROZEN_ROOT)
        caoyang = {plate["slug"]: plate for plate in alerts["板块概览"]}["caoyang"]
        self.assertTrue(caoyang["格式"].startswith("旧"))
        self.assertIsNone(caoyang["未归入占比"])
        self.assertEqual({row["小区"] for row in caoyang["小区"]}, {"曹杨五村", "曹杨九村", "曹杨二村"})
        self.assertTrue(all(row["核验"] == "已核小区" for row in caoyang["小区"]))

    def test_committed_snapshots_mark_only_approved_estates_as_checked(self):
        approved = json.loads((ROOT / "data" / "listings" / "approved.json").read_text(encoding="utf-8"))["已核小区"]
        alerts = build_alert_document(ROOT)
        self.assertTrue(alerts["板块概览"])
        for plate in alerts["板块概览"]:
            self.assertTrue(plate["格式"] == "新" or plate["格式"].startswith("旧"), plate["slug"])
            for row in plate["小区"]:
                self.assertIn(row["核验"], {"已核小区", "待核"}, f"{plate['slug']} {row['小区']}")
                if row["小区"] in approved.get(plate["slug"], []):
                    self.assertEqual(row["核验"], "已核小区", f"{plate['slug']} {row['小区']}")

    def test_build_carries_the_alert_page_and_home_banner(self):
        out = Path(tempfile.mkdtemp(prefix="huchai-alerts-"))
        self.addCleanup(lambda: shutil.rmtree(out, ignore_errors=True))
        build_site(ROOT, out)
        data = json.loads((out / "tiers" / "data.json").read_text(encoding="utf-8"))
        self.assertIn("挂牌预警", data)
        self.assertEqual(set(data["挂牌预警"]["摘要"]), {"最新查询日", "总数", "强", "弱", "异动待核", "片区", "待核验"})
        html = (out / "tiers" / "index.html").read_text(encoding="utf-8")
        for token in ('id="alerts"', 'id="review"', 'id="areas"', 'id="plates"', 'id="freshness"', 'class="cards"', "本期预警", "STALE_DAYS = 10"):
            self.assertIn(token, html)
        self.assertNotIn("renderOtherPlates", html)
        self.assertLess(html.index('id="alerts"'), html.index('id="conclusion"'))
        self.assertIn('id="alert-banner"', (out / "index.html").read_text(encoding="utf-8"))
        self.assertIn("tiers/#alerts", (out / "app.js").read_text(encoding="utf-8"))

    def test_any_plate_regenerates_the_site_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / "data", root / "data")
            shutil.copytree(ROOT / "samples", root / "samples")
            logs: list[str] = []
            code = run_listings(
                root,
                fixture_1m=FIXTURES / "one_month.tsv",
                fixture_3m=FIXTURES / "three_months.tsv",
                plates=WANLI,
                now=__import__("datetime").date(2026, 12, 20),
                log=logs.append,
            )
            self.assertEqual(code, 0)
            data = json.loads((root / "site" / "tiers" / "data.json").read_text(encoding="utf-8"))
            slugs = {plate["slug"] for plate in data["挂牌预警"]["板块概览"]}
            self.assertIn("wanli", slugs)
            self.assertTrue(any(line.startswith("本期挂牌预警") for line in logs))


if __name__ == "__main__":
    unittest.main()


class DistrictTests(unittest.TestCase):
    def test_cross_district_review_and_labels(self):
        from huchai.listings_crawl import resolve_plates
        from huchai.listings_prune import _plate_labels

        self.assertEqual([p.slug for p in resolve_plates(daily_trial=True)],
                         ["guangxin", "zhenru", "caoyang", "pengpu", "quyang"])
        self.assertEqual(len(resolve_plates("all")), 9)
        self.assertEqual(len(resolve_plates("all-known")), 11)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plates = resolve_plates("guangxin,pengpu,quyang")
            for plate in plates:
                doc = plate_doc("2026-12-27", [item("测试一村", 10, 1), item("测试二村", 10, 1)])
                doc["板块"] = plate.name
                write_docs(root, plate.slug, [doc])
            data = build_alert_document(root)
            labels = _plate_labels(root)
            for plate in plates:
                label = f"{plate.district_name} {plate.name}"
                self.assertEqual(labels[plate.slug], label)
                items = [r for r in data["待核验"] if r["slug"] == plate.slug]
                self.assertTrue(items)
                for entry in items:
                    self.assertEqual(entry["板块"], label)
                    self.assertIn(plate.district_name + "政府网", entry["动作"])
