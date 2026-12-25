"""Refuse a dateless yesterday-sell crawl before fangdi's morning update."""

from __future__ import annotations

import datetime as dt
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from huchai.cli import main
from huchai.crawl import refuse_stale_yesterday, run_crawl
from huchai.snapshot import load_json
from tests.corpus import frozen_baseline

SHANGHAI = ZoneInfo("Asia/Shanghai")
BEFORE_UPDATE = dt.datetime(2026, 12, 22, 1, 25, tzinfo=SHANGHAI)
AFTER_UPDATE = dt.datetime(2026, 12, 22, 10, 0, tzinfo=SHANGHAI)


class CrawlGuardTests(unittest.TestCase):
    def copy_repo(self) -> Path:
        return frozen_baseline(self)

    def test_crawl_refuses_yesterday_sell_before_fangdi_daily_update(self):
        root = self.copy_repo()
        before = self._bytes(root)
        fixture = root / "sell.json"
        fixture.write_text('{"sellcount": 920, "sellarea": 73858.15}\n', encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            run_crawl(root, fixture=fixture, now=BEFORE_UPDATE)
        self.assertIn("06:00", str(caught.exception))
        self.assertEqual(self._bytes(root), before)
        code = main(
            [
                "crawl",
                "--root",
                str(root),
                "--fixture",
                str(fixture),
                "--now",
                "2026-12-22T01:25",
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(self._bytes(root), before)

    def test_explicit_payload_date_is_kept_before_the_morning_update(self):
        root = self.copy_repo()
        fixture = root / "sell.json"
        fixture.write_text('{"sellcount": 647, "date": "2026-12-21"}\n', encoding="utf-8")
        code = run_crawl(root, fixture=fixture, now=BEFORE_UPDATE)
        self.assertEqual(code, 0)
        latest = load_json(root / "fangdi.json")
        day = next(row for row in latest["daily"] if row["key"] == "2026-12-21")
        self.assertEqual(day["deals"], 647)

    def test_after_the_morning_update_a_dateless_payload_is_yesterday(self):
        root = self.copy_repo()
        fixture = root / "sell.json"
        fixture.write_text('{"sellcount": 647, "sellarea": 50000}\n', encoding="utf-8")
        code = run_crawl(root, fixture=fixture, now=AFTER_UPDATE)
        self.assertEqual(code, 0)
        latest = load_json(root / "fangdi.json")
        day = next(row for row in latest["daily"] if row["key"] == "2026-12-21")
        self.assertEqual(day["deals"], 647)

    def test_date_only_now_does_not_trip_the_clock_guard(self):
        refuse_stale_yesterday({"sellcount": 920}, None)
        root = self.copy_repo()
        fixture = root / "sell.json"
        fixture.write_text('{"sellcount": 697, "sellarea": 54928.77}\n', encoding="utf-8")
        code = main(
            ["crawl", "--root", str(root), "--fixture", str(fixture), "--now", "2026-11-14"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(load_json(root / "fangdi.json")["daily"][-1]["deals"], 697)

    def _bytes(self, root: Path) -> dict:
        paths = [root / "fangdi.json", *sorted((root / "snapshots").glob("*.json"))]
        return {str(path.relative_to(root)): path.read_bytes() for path in paths}


if __name__ == "__main__":
    unittest.main()
