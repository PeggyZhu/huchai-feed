from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import shutil
import unittest
from unittest.mock import patch

from huchai import live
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
            windows = result["plates"][0]["windows"]
            self.assertEqual(set(windows), {"last"})
            self.assertEqual(windows["last"]["gap"], 2)
            live.export(args)
            self.assertEqual(load_json(self.path), result)

    def test_prevent_data_loss_and_backdating(self):
        old = self.root.parent / "old"
        shutil.copytree(self.root, old)
        self.report["plates"].reverse()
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
