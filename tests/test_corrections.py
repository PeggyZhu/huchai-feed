"""Sourced daily corrections win over a stale snapshot row on rebuild."""

from __future__ import annotations

import io
import shutil
import unittest
from contextlib import redirect_stdout

from huchai.cli import main
from huchai.corrections import apply_corrections, load_corrections
from huchai.series import rebuild_latest, union_document
from huchai.snapshot import load_json
from tests.corpus import live_copy
from tests.test_series import day, snapshot, write_root

NOTE = (
    "更正：2026-12-22 01:25 抓取时网上房地产尚未更新，920 套属于 2026-12-20。"
    "12-21 改为 647 套。百年建筑网。"
)
SOURCE = "https://www.100njz.com/a/26122209/0568D487B7F0B12A.html"


def stale_sources() -> list[dict]:
    early = snapshot(
        "2026-12-22",
        "2026-12-21",
        [
            day("2026-12-21", 920),
        ],
        {"deals": 2000, "yoy": None, "through": "2026-12-16", "partial": True},
    )
    early["daily"][-1]["area"] = 73858.15
    early["daily"][-1]["amountYuan"] = 2656783286.88
    later = snapshot(
        "2026-12-25",
        "2026-12-24",
        [
            day("2026-12-20", 920, origin="sourced"),
            day("2026-12-21", 920),
            day("2026-12-22", 527),
            day("2026-12-24", 635),
        ],
        {"deals": 2000, "yoy": None, "through": "2026-12-16", "partial": True},
    )
    later["daily"][2]["area"] = 73858.15
    later["daily"][2]["amountYuan"] = 2656783286.88
    return [early, later]


class CorrectionApplyTests(unittest.TestCase):
    def test_correction_wins_over_the_stale_snapshot_row(self):
        rebuilt = union_document(stale_sources())
        values = {row["key"]: row["deals"] for row in rebuilt["daily"]}
        self.assertEqual(values["2026-12-21"], 920)
        corrected = apply_corrections(
            rebuilt,
            [
                {
                    "key": "2026-12-21",
                    "deals": 647,
                    "note": NOTE,
                    "sourceUrl": SOURCE,
                    "origin": "sourced",
                    "moveFieldsTo": "2026-12-20",
                    "moveFields": ["area", "amountYuan"],
                    "replacesDeals": 920,
                }
            ],
            sources=stale_sources(),
        )
        days = {row["key"]: row for row in corrected["daily"]}
        self.assertEqual(days["2026-12-21"]["deals"], 647)
        self.assertEqual(days["2026-12-21"]["origin"], "sourced")
        self.assertEqual(days["2026-12-21"]["sourceUrl"], SOURCE)
        self.assertNotIn("area", days["2026-12-21"])
        self.assertNotIn("amountYuan", days["2026-12-21"])
        self.assertEqual(days["2026-12-20"]["deals"], 920)
        self.assertEqual(days["2026-12-20"]["area"], 73858.15)
        self.assertEqual(days["2026-12-20"]["amountYuan"], 2656783286.88)
        nines = [row["key"] for row in corrected["daily"] if row["deals"] == 920]
        self.assertEqual(nines, ["2026-12-20"])


class CorrectionCommandTests(unittest.TestCase):
    def setUp(self):
        sources = stale_sources()
        self.root = write_root(sources, latest=sources[1])
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def test_rebuild_keeps_the_correction_after_snapshots_still_hold_920(self):
        code = self._correct()
        self.assertEqual(code, 0)
        archives = {
            path.name: path.read_bytes()
            for path in (self.root / "snapshots").glob("2*.json")
        }
        latest = load_json(self.root / "fangdi.json")
        days = {row["key"]: row for row in latest["daily"]}
        self.assertEqual(days["2026-12-21"]["deals"], 647)
        self.assertEqual(days["2026-12-20"]["area"], 73858.15)
        rebuilt = rebuild_latest(self.root)
        self.assertEqual(
            next(row["deals"] for row in rebuilt["daily"] if row["key"] == "2026-12-21"),
            647,
        )
        for name, blob in archives.items():
            self.assertEqual((self.root / "snapshots" / name).read_bytes(), blob)
        stale = load_json(self.root / "snapshots" / "2026-12-25.json")
        self.assertEqual(
            next(row["deals"] for row in stale["daily"] if row["key"] == "2026-12-21"),
            920,
        )

    def test_dry_run_writes_nothing(self):
        before = (self.root / "fangdi.json").read_bytes()
        code = self._correct(dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "fangdi.json").read_bytes(), before)
        self.assertFalse((self.root / "data" / "netsign" / "corrections.json").exists())

    def _correct(self, *, dry_run: bool = False) -> int:
        argv = [
            "correct",
            "--root",
            str(self.root),
            "--date",
            "2026-12-21",
            "--deals",
            "647",
            "--note",
            NOTE,
            "--source-url",
            SOURCE,
            "--move-fields-to",
            "2026-12-20",
            "--replaces-deals",
            "920",
        ]
        if dry_run:
            argv.append("--dry-run")
        with redirect_stdout(io.StringIO()):
            return main(argv)


class LiveCorrectionTests(unittest.TestCase):
    def test_live_rebuild_applies_the_committed_correction_if_present(self):
        root = live_copy(self)
        corrections = load_corrections(root)
        if not corrections:
            self.skipTest("no committed netsign correction yet")
        rebuilt = rebuild_latest(root)
        days = {row["key"]: row for row in rebuilt["daily"]}
        for item in corrections:
            self.assertEqual(days[item["key"]]["deals"], item["deals"])
            self.assertEqual(days[item["key"]].get("sourceUrl"), item["sourceUrl"])


if __name__ == "__main__":
    unittest.main()
