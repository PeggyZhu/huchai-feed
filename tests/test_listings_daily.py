import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from huchai.listings_alerts import ROW_FIELDS
from huchai.listings_crawl import resolve_plates
from huchai.listings_daily import changes, write_report
from huchai.listings_prune import evaluate_community


def row(key, name="甲苑", window="近1个月"):
    return {"键": key, "小区": name, "窗口": window, "坐落": "逐套地址不公开"}


class DailyAlerts(unittest.TestCase):
    def test_unique_keys_aging_and_protection(self):
        old = [row(str(i)) for i in range(5)]
        new = [row("0"), row("0"), row("1", window="前2个月"), row("new"), row("new")]
        result = changes(old, new, set())
        self.assertEqual((result["新增"], result["消失"], result["净增"]), (1, 3, -2))
        self.assertEqual(result["明细"][0]["预警"], ["集中消失待核"])
        self.assertFalse(changes(old, new, {"甲苑"})["明细"][0]["预警"])

    def test_exact_dates_and_private_output(self):
        day = dt.date(2027, 1, 2)
        plate = resolve_plates()[0]
        with TemporaryDirectory() as tmp:
            root, rows = Path(tmp) / "repo", Path(tmp) / "rows"
            def save(days, records):
                folder = "" if days else "daily-trial"
                directory = root / "data/listings" / folder
                directory.mkdir(parents=True, exist_ok=True)
                (rows / folder).mkdir(parents=True, exist_ok=True)
                date = (day - dt.timedelta(days=days)).isoformat()
                stem = f"{plate.slug}-{date}"
                n = len(records)
                doc = {"查询日": date, "板块": "普陀区 " + plate.name, "板块层": {
                    "近1个月": n, "前2个月": 1, "去重近1个月": n, "去重前2个月": 1}}
                (directory / (stem + ".json")).write_text(json.dumps(doc))
                data = records + [row("old", window="前2个月")]
                tsv = rows / folder / (stem + ".tsv")
                lines = ["\t".join(ROW_FIELDS)] + ["\t".join(r.get(f, "") for f in ROW_FIELDS) for r in data]
                tsv.write_text("\n".join(lines))
                return tsv

            stable = [row(str(i), "乙苑") for i in range(50)]
            save(0, stable + [row("new" + str(i)) for i in range(3)])
            save(3, stable)
            save(6, stable)
            save(14, stable).write_text("bad")
            def run():
                return write_report(root, rows, day, [plate], log=lambda _: None)["窗口"]
            three, seven, fourteen = run()
            self.assertEqual(three["明细"][0]["预警"], ["新挂集中"])
            self.assertIn("缺测", seven)
            self.assertIn("缺测", fourteen)
            save(7, stable)
            save(14, stable)
            self.assertEqual([w["净增"] for w in run()], [3, 3, 3])
            files = list((root / "data/listings/daily-trial/reports").iterdir())
            self.assertEqual(len(files), 2)
            for path in files:
                self.assertNotIn("逐套地址不公开", path.read_text())
                self.assertNotIn("new0", path.read_text())
            self.assertFalse((root / "site").exists())
            self.assertFalse((root / "data/listings/approved.json").exists())

    def test_calendar_grace_and_resets(self):
        start = dt.date(2026, 12, 20)
        def review(days, overrides=None):
            docs, levels = [], []
            for i in days:
                docs.append({"查询日": (start + dt.timedelta(days=i)).isoformat(),
                             "板块层": {"去重近1个月": 1, "去重前2个月": 4}})
                levels.append({"甲苑": (overrides or {}).get(i)})
            return evaluate_community(slug="caoyang", name="甲苑", join_date=start.isoformat(),
                                      docs=docs, published=levels, protected=False)
        self.assertTrue(review(range(15))["宽限期"])
        self.assertFalse(review(range(28))["移除"])
        self.assertTrue(review(range(29))["移除"])
        self.assertTrue(review([21, 28])["移除"])
        self.assertFalse(review([50])["移除"])
        self.assertFalse(review(range(29), {27: "强"})["移除"])
        self.assertFalse(review(range(35), {26: "弱"})["移除"])
        self.assertTrue(review(range(36), {26: "弱", 33: "弱"})["移除"])
