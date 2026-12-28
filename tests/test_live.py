from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import shutil
import unittest
from unittest.mock import patch

from huchai import live
from huchai.ingest import run_import
from huchai.snapshot import dump, load_json


class LiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "live"
        for name in ("snapshots", "data/netsign"):
            shutil.copytree(live.CODE / name, self.root / name)
        shutil.copy(live.CODE / "fangdi.json", self.root)
        listing = self.root / "data/listings"
        listing.mkdir()
        for path in (live.CODE / "data/listings").glob("*.json"):
            if not load_json(path).get("daily_trial"):
                shutil.copy(path, listing)
        self.day = date(2020, 1, 3)
        self.report = {"date": str(self.day), "plates": [
            {"slug": "pengpu", "ready": True, "windows": {}},
            {"slug": "quyang", "ready": False, "windows": {}}]}
        self.report["plates"].extend(
            {"slug": slug, "ready": False, "windows": {}}
            for slug in ("guangxin", "zhenru", "caoyang")
        )
        self.path = self.root / "daily" / f"{self.day}.json"
        self.path.parent.mkdir()
        self.path.write_text(dump(self.report))

    def test_release_is_aggregate_only(self):
        out = self.root.parent / "site"
        live.publish(self.root, None, out)
        bundle = load_json(out / "daily/data.json")
        self.assertEqual(bundle["reports"], [self.report])
        self.assertEqual(bundle["labels"]["pengpu"], "静安区 彭浦板块")
        self.assertTrue((out / "daily/index.html").is_file())
        self.assertFalse(list(out.rglob("*.tsv")))
        self.assertFalse((out / "data/listings").exists())
        (self.root / "secret.tsv").write_text("private")
        with self.assertRaises(ValueError):
            live.publish(self.root, None, out)
        self.assertEqual(load_json(out / "daily/data.json"), bundle)

    def test_unknown_fields_and_empty_runs_rejected(self):
        for bad in ({"地址": "hidden"}, {"ready": False}):
            row = dict(self.report["plates"][0], **bad)
            with self.assertRaises(ValueError):
                live.validate_report(dict(self.report, plates=[row]))
        with self.assertRaises(ValueError):
            live.validate_report(dict(self.report, plates=self.report["plates"] * 2))

    def test_previous_observation_is_not_a_three_day_window(self):
        def read(root, rows, plate, day):
            return [{"键": str(day), "小区": "甲苑", "窗口": "近1个月", "坐落": "private"}] if day.day in (1, 3) and day.month == 1 else None
        args = SimpleNamespace(day=self.day, live=self.root, source=self.root, net=None,
                               rows_dir=self.root.parent / "rows", plates="pengpu")
        with patch.object(live, "snapshot", side_effect=read):
            live.export(args)
            result = load_json(self.path)
            self.assertNotIn("private", dump(result))
            windows = next(p["windows"] for p in result["plates"] if p["slug"] == "pengpu")
            self.assertEqual(set(windows), {"last"})
            self.assertEqual(windows["last"]["gap"], 2)
            live.export(args)
            self.assertEqual(load_json(self.path), result)

    def test_prevent_data_loss_and_backdating(self):
        old = self.root.parent / "old"
        shutil.copytree(self.root, old)
        self.report["plates"][0], self.report["plates"][1] = self.report["plates"][1], self.report["plates"][0]
        self.report["plates"][0]["ready"] = True
        self.report["plates"][1]["ready"] = False
        self.path.write_text(dump(self.report))
        with self.assertRaisesRegex(ValueError, "丢失"):
            live.check(self.root, old)
        self.path.write_text((old / "daily" / self.path.name).read_text())
        earlier = "2020-01-02"
        (self.path.parent / f"{earlier}.json").write_text(dump(dict(self.report, date=earlier)))
        with self.assertRaisesRegex(ValueError, "倒填"):
            live.check(self.root, old)

    def args(self, net=None):
        return SimpleNamespace(day=date(2020, 1, 4), live=self.root, source=self.root,
                               net=net, rows_dir=self.root.parent / "rows", plates="pengpu")

    def test_targeted_retry_cannot_shrink_plan(self):
        row = {"键": "a", "小区": "甲苑", "窗口": "近1个月"}
        with patch.object(live, "snapshot", return_value=[row]):
            live.export(self.args())
        report = load_json(self.path.parent / "2020-01-04.json")
        self.assertEqual(len(report["plates"]), 5)
        self.assertEqual([p["slug"] for p in report["plates"] if p["ready"]], ["pengpu"])
        with self.assertRaises(ValueError):
            live.validate_report(dict(report, plates=[p for p in report["plates"] if p["ready"]]))

    def test_net_only_when_listings_missing(self):
        net = self.root.parent / "net"
        shutil.copytree(self.root, net)
        trade = date.fromisoformat(load_json(net / "fangdi.json")["asOf"]) + timedelta(days=1)
        run_import(net, now=trade + timedelta(days=1), trade_date=str(trade), deals=765)
        before = self.path.read_bytes()
        with patch.object(live, "dt", wraps=live.dt) as clock:
            clock.datetime.now.return_value = live.dt.datetime.combine(trade, live.dt.time())
            live.export(self.args(net))
        self.assertEqual(load_json(self.root / "fangdi.json")["asOf"], str(trade))
        self.assertEqual(load_json(self.root / "fangdi.json"), load_json(net / "fangdi.json"))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.path.parent / "2020-01-04.json").exists())

    def test_bad_net_does_not_block_listings(self):
        net = self.root.parent / "net"
        net.mkdir()
        (net / "fangdi.json").write_text("broken")
        before = (self.root / "fangdi.json").read_bytes()
        with patch.object(live, "snapshot", return_value=[{"键":"a", "小区":"甲苑", "窗口":"近1个月"}]):
            live.export(self.args(net))
        self.assertEqual((self.root / "fangdi.json").read_bytes(), before)
        self.assertTrue((self.path.parent / "2020-01-04.json").is_file())

    def test_both_failed_keep_every_byte(self):
        before = {p: (self.root / p).read_bytes() for p in live.inventory(self.root)}
        with self.assertRaises(ValueError):
            live.export(self.args(self.root.parent / "missing"))
        self.assertEqual(before, {p: (self.root / p).read_bytes() for p in live.inventory(self.root)})

    def test_retry_preserves_windows_and_ready_plates(self):
        old = self.root.parent / "old"
        window = {"gap": 3, "added": 4, "gone": 1, "alerts": []}
        self.report["plates"][0]["windows"] = {"last": window, "3": window}
        self.path.write_text(dump(self.report))
        shutil.copytree(self.root, old)
        args = self.args()
        args.day, args.plates = self.day, "quyang"
        with patch.object(live, "snapshot", return_value=[{"键":"a", "小区":"甲苑", "窗口":"近1个月"}]):
            live.export(args)
        result = load_json(self.path)
        plates = {p["slug"]: p for p in result["plates"]}
        self.assertTrue(plates["quyang"]["ready"])
        self.assertEqual(plates["pengpu"]["windows"], {"last": window, "3": window})
        for damaged in ({}, {"last": dict(window, gap=5)}, {"last": dict(window, gap=1)}):
            plates["pengpu"]["windows"] = damaged
            self.path.write_text(dump(result))
            with self.assertRaises(ValueError):
                live.check(self.root, old)

    def test_strict_refuses_partial_export(self):
        args = self.args(self.root.parent / "absent")
        args.strict = True
        with patch.object(live, "snapshot", return_value=[{"键":"a", "小区":"甲苑", "窗口":"近1个月"}]):
            with self.assertRaisesRegex(ValueError, "验收模式"):
                live.export(args)
        self.assertFalse((self.path.parent / "2020-01-04.json").exists())

    def test_retry_keeps_fixed_windows_and_allows_closer_baseline(self):
        from copy import deepcopy
        windows = self.report["plates"][0]["windows"]
        for gap in (3, 7, 14):
            windows[str(gap)] = {"gap": gap, "added": 4, "gone": 1, "alerts": []}
        windows["last"] = windows["3"]
        new = deepcopy(self.report)
        new["plates"][0]["windows"] = {"last": dict(windows["last"], gap=1)}
        merged = live.merge_retry(self.report, new)
        saved = merged["plates"][0]["windows"]
        self.assertEqual(saved["last"]["gap"], 1)
        for k in ("3", "7", "14"):
            self.assertEqual(saved[k], windows[k])
        new["plates"][0]["windows"]["7"] = dict(windows["7"], added=0)
        with self.assertRaisesRegex(ValueError, "冲突"):
            live.merge_retry(self.report, new)

    def test_scheduled_net_only_skips_listings_entirely(self):
        args = self.args(live.CODE)
        args.net_only = True
        before = self.path.read_bytes()
        with patch.object(live, "aggregate") as read_listings:
            live.export(args)
        read_listings.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.path.parent / "2020-01-04.json").exists())
