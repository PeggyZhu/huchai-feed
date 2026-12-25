"""Daily-series union, month-to-date, and missing-day flags.

Every case builds its own small snapshot set with synthetic numbers that
replay the 2026-12 incident: a hand rewrite of fangdi.json dropped earlier
days, the next crawl archived the truncated copy, and some days were never
collected. Nothing here reads the live fangdi.json or snapshots/.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import shutil
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

from huchai.build_site import build_site
from huchai.cli import main
from huchai.crawl import run_crawl
from huchai.series import (
    DAILY_SERIES_START,
    collect_anchors,
    month_to_date,
    rebuild_latest,
    union_document,
)
from huchai.snapshot import dump, load_json, publish_latest, validate_snapshot

MONTHLY = [
    {"key": "2026-10", "deals": 30000, "sourced": True},
    {"key": "2026-11", "deals": 31000, "sourced": True, "yoy": 10},
]


def day(key: str, deals: int, origin: str | None = "fangdi") -> dict:
    row = {"key": key, "deals": deals, "sourced": True}
    if origin:
        row["origin"] = origin
    return row


def days(start: int, end: int, deals: int = 100) -> list[dict]:
    return [day(f"2026-12-{n:02d}", deals) for n in range(start, end + 1)]


def snapshot(updated: str, as_of: str, daily: list[dict], mtd: dict, *, monthly=None, writer=True) -> dict:
    document = {
        "updated": updated,
        "asOf": as_of,
        "source": "fixture",
        "mtd": mtd,
        "monthly": list(MONTHLY if monthly is None else monthly),
        "daily": [day("2026-10-11", 1500, origin=None), *daily],
    }
    if writer:
        document["writer"] = "huchai-feed"
    return document


def incident_sources() -> list[dict]:
    """12-01..12-11 crawled, then a hand rewrite kept only 12-12, 12-13, 12-16."""

    early = snapshot(
        "2026-12-08",
        "2026-12-07",
        days(1, 7),
        {"deals": 700, "yoy": None, "through": "2026-12-07", "partial": True},
    )
    full = snapshot(
        "2026-12-12",
        "2026-12-11",
        days(1, 10) + [day("2026-12-11", 111)],
        {"deals": 1111, "yoy": None, "through": "2026-12-11", "partial": True},
    )
    truncated = snapshot(
        "2026-12-22",
        "2026-12-21",
        [
            day("2026-12-12", 200, origin=None),
            day("2026-12-13", 200, origin=None),
            day("2026-12-16", 100, origin=None),
            day("2026-12-21", 90),
        ],
        {"deals": 2000, "yoy": None, "through": "2026-12-16", "partial": True},
    )
    return [early, full, truncated]


def write_root(sources: list[dict], latest: dict | None = None) -> Path:
    root = Path(tempfile.mkdtemp(prefix="huchai-series-"))
    (root / "snapshots").mkdir()
    for document in sources:
        (root / "snapshots" / f"{document['updated']}.json").write_text(dump(document), encoding="utf-8")
    newest = max(sources, key=lambda item: item["updated"])
    (root / "fangdi.json").write_text(dump(latest or newest), encoding="utf-8")
    return root


def quiet(callable_, *args, **kwargs):
    with redirect_stdout(io.StringIO()):
        return callable_(*args, **kwargs)


class UnionTests(unittest.TestCase):
    def test_union_restores_days_a_newer_snapshot_dropped(self):
        rebuilt = union_document(incident_sources())
        validate_snapshot(rebuilt)
        keys = [row["key"] for row in rebuilt["daily"]]
        for n in range(1, 14):
            self.assertIn(f"2026-12-{n:02d}", keys)
        self.assertIn("2026-12-16", keys)
        self.assertIn("2026-12-21", keys)
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(rebuilt["updated"], "2026-12-22")
        self.assertEqual(rebuilt["asOf"], "2026-12-21")

    def test_newest_snapshot_wins_per_date(self):
        sources = incident_sources()
        sources[2]["daily"].append(day("2026-12-05", 555, origin="manual"))
        rebuilt = union_document(sources)
        values = {row["key"]: row["deals"] for row in rebuilt["daily"]}
        self.assertEqual(values["2026-12-05"], 555)
        self.assertEqual(values["2026-12-11"], 111)

    def test_input_order_does_not_matter(self):
        sources = incident_sources()
        self.assertEqual(union_document(sources), union_document(list(reversed(sources))))

    def test_missing_days_are_flagged_not_filled(self):
        rebuilt = union_document(incident_sources())
        coverage = rebuilt["dailyCoverage"]
        missing = [item["key"] for item in coverage["missing"]]
        self.assertEqual(coverage["from"], DAILY_SERIES_START)
        self.assertEqual(coverage["through"], "2026-12-21")
        self.assertEqual(
            missing,
            ["2026-12-14", "2026-12-15", "2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"],
        )
        self.assertEqual(coverage["present"], 21 - len(missing))
        self.assertTrue(all(item["status"] == "missing" for item in coverage["missing"]))
        held = {row["key"] for row in rebuilt["daily"]}
        self.assertFalse(held & set(missing))

    def test_complete_months_survive_a_newer_partial(self):
        sources = incident_sources()
        sources[2]["monthly"] = [{"key": "2026-11", "deals": 999, "sourced": True, "partial": True}]
        rebuilt = union_document(sources)
        months = {row["key"]: row for row in rebuilt["monthly"]}
        self.assertEqual(months["2026-11"]["deals"], 31000)
        self.assertNotIn("partial", months["2026-11"])
        self.assertEqual(months["2026-10"]["deals"], 30000)


class MonthToDateTests(unittest.TestCase):
    def test_official_cumulative_plus_later_days_with_missing_flagged(self):
        mtd = union_document(incident_sources())["mtd"]
        self.assertEqual(mtd["deals"], 2000 + 90)
        self.assertEqual(mtd["through"], "2026-12-21")
        self.assertTrue(mtd["partial"])
        self.assertFalse(mtd["complete"])
        self.assertEqual(mtd["basis"], "official+daily")
        self.assertEqual(mtd["missingDays"], ["2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"])
        self.assertEqual(mtd["confirmed"], {"deals": 2000, "through": "2026-12-16"})
        self.assertEqual(mtd["anchor"]["deals"], 2000)
        self.assertIn("下限", mtd["note"])
        self.assertIn("2026-12-17", mtd["note"])
        december = next(row for row in union_document(incident_sources())["monthly"] if row["key"] == "2026-12")
        self.assertEqual(december["deals"], 2090)
        self.assertTrue(december["partial"])
        self.assertFalse(december["complete"])

    def test_daily_rows_alone_give_a_contiguous_base_then_flag_gaps(self):
        daily = days(1, 5) + [day("2026-12-08", 50)]
        result = month_to_date(daily, None, "2026-12", "2026-12-09")
        self.assertEqual(result["basis"], "daily")
        self.assertEqual(result["base"], {"deals": 500, "through": "2026-12-05"})
        self.assertEqual(result["deals"], 550)
        self.assertFalse(result["complete"])
        self.assertEqual(result["missingDays"], ["2026-12-06", "2026-12-07", "2026-12-09"])
        self.assertEqual(result["confirmed"], {"deals": 500, "through": "2026-12-05"})

    def test_gap_free_month_is_complete(self):
        result = month_to_date(days(1, 6), None, "2026-12", "2026-12-06")
        self.assertEqual(result["deals"], 600)
        self.assertTrue(result["complete"])
        self.assertEqual(result["missingDays"], [])

    def test_official_cumulative_wins_over_the_daily_prefix(self):
        anchor = {"deals": 999, "through": "2026-12-03"}
        result = month_to_date(days(1, 4), anchor, "2026-12", "2026-12-04")
        self.assertEqual(result["deals"], 999 + 100)
        self.assertEqual(result["basis"], "official+daily")

    def test_no_base_is_not_a_cumulative(self):
        result = month_to_date([day("2026-12-03", 100)], None, "2026-12", "2026-12-03")
        self.assertIsNone(result["deals"])
        self.assertEqual(result["missingDays"], ["2026-12-01", "2026-12-02"])
        result = month_to_date([day("2026-12-01", 100)], None, "2026-12", "2026-12-01")
        self.assertIsNone(result["deals"])

    def test_anchor_from_another_month_or_after_through_is_ignored(self):
        anchor = {"deals": 999, "through": "2026-12-10"}
        result = month_to_date(days(1, 4), anchor, "2026-12", "2026-12-04")
        self.assertEqual(result["basis"], "daily")
        self.assertEqual(result["deals"], 400)

    def test_lower_bound_never_becomes_an_anchor(self):
        rebuilt = union_document(incident_sources())
        anchors = collect_anchors([rebuilt])
        self.assertEqual(anchors["2026-12"]["deals"], 2000)
        self.assertEqual(anchors["2026-12"]["through"], "2026-12-16")
        again = union_document([*incident_sources(), rebuilt])
        self.assertEqual(again["mtd"]["deals"], 2090)

    def test_complete_month_closes_mtd(self):
        sources = incident_sources()
        sources[2]["monthly"] = [*MONTHLY, {"key": "2026-12", "deals": 40000, "sourced": True}]
        sources[2]["asOf"] = "2026-12-31"
        mtd = union_document(sources)["mtd"]
        self.assertEqual(mtd, {"deals": 40000, "yoy": None, "through": "2026-12-31"})


class RebuildCommandTests(unittest.TestCase):
    def setUp(self):
        sources = incident_sources()
        self.root = write_root(sources, latest=sources[2])
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def test_check_fails_on_a_truncated_fangdi_then_rebuild_fixes_it(self):
        self.assertEqual(quiet(main, ["rebuild", "--root", str(self.root), "--check"]), 1)
        archives = {path.name: path.read_bytes() for path in (self.root / "snapshots").glob("2*.json")}
        self.assertEqual(quiet(main, ["rebuild", "--root", str(self.root)]), 0)
        latest = load_json(self.root / "fangdi.json")
        self.assertIn("2026-12-01", [row["key"] for row in latest["daily"]])
        self.assertEqual(latest["mtd"]["deals"], 2090)
        self.assertTrue((self.root / "snapshots" / "index.json").is_file())
        for name, blob in archives.items():
            self.assertEqual((self.root / "snapshots" / name).read_bytes(), blob)
        self.assertEqual(quiet(main, ["rebuild", "--root", str(self.root), "--check"]), 0)
        before = (self.root / "fangdi.json").read_bytes()
        self.assertEqual(quiet(main, ["rebuild", "--root", str(self.root)]), 0)
        self.assertEqual((self.root / "fangdi.json").read_bytes(), before)

    def test_dry_run_writes_nothing(self):
        before = (self.root / "fangdi.json").read_bytes()
        self.assertEqual(quiet(main, ["rebuild", "--root", str(self.root), "--dry-run"]), 0)
        self.assertEqual((self.root / "fangdi.json").read_bytes(), before)
        self.assertFalse((self.root / "snapshots" / "index.json").exists())

    def test_rows_only_in_fangdi_json_are_kept(self):
        latest = load_json(self.root / "fangdi.json")
        latest["daily"].append(day("2026-12-22", 80, origin="manual"))
        latest["asOf"] = "2026-12-22"
        (self.root / "fangdi.json").write_text(dump(latest), encoding="utf-8")
        rebuilt = rebuild_latest(self.root)
        self.assertIn("2026-12-22", [row["key"] for row in rebuilt["daily"]])
        self.assertEqual(rebuilt["asOf"], "2026-12-22")

    def test_build_publishes_the_rebuilt_document(self):
        out = Path(tempfile.mkdtemp(prefix="huchai-series-dist-"))
        self.addCleanup(lambda: shutil.rmtree(out, ignore_errors=True))
        (self.root / "site").mkdir()
        for name in ("index.html", "app.js", "styles.css"):
            shutil.copy(Path(__file__).resolve().parents[1] / "site" / name, self.root / "site" / name)
        (self.root / "site" / "tiers").mkdir()
        shutil.copy(
            Path(__file__).resolve().parents[1] / "site" / "tiers" / "index.html",
            self.root / "site" / "tiers" / "index.html",
        )
        import huchai.build_site as build_module

        original = build_module.build_document
        build_module.build_document = lambda root: {}
        self.addCleanup(lambda: setattr(build_module, "build_document", original))
        with redirect_stdout(io.StringIO()), unittest.mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            build_site(self.root, out / "dist")
        self.assertIn("rebuild", err.getvalue())
        published = json.loads((out / "dist" / "fangdi.json").read_text(encoding="utf-8"))
        self.assertIn("2026-12-01", [row["key"] for row in published["daily"]])
        self.assertIn("dailyCoverage", published)


class WriterTests(unittest.TestCase):
    def setUp(self):
        sources = incident_sources()
        self.root = write_root(sources, latest=sources[2])
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def test_crawl_on_a_truncated_fangdi_archives_the_full_series(self):
        fixture = self.root / "sell.json"
        fixture.write_text('{"sellcount": 95, "date": "2026-12-22"}\n', encoding="utf-8")
        code = quiet(run_crawl, self.root, fixture=fixture, now=dt.date(2026, 12, 23))
        self.assertEqual(code, 0)
        written = load_json(self.root / "snapshots" / "2026-12-23.json")
        self.assertEqual(written, load_json(self.root / "fangdi.json"))
        keys = [row["key"] for row in written["daily"]]
        for n in range(1, 14):
            self.assertIn(f"2026-12-{n:02d}", keys)
        self.assertEqual(written["daily"][-1], {**written["daily"][-1], "key": "2026-12-22", "deals": 95})
        self.assertEqual(written["mtd"]["deals"], 2000 + 90 + 95)
        self.assertEqual(written["mtd"]["missingDays"], ["2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"])
        self.assertEqual(written["mtd"]["anchor"]["through"], "2026-12-16")
        missing = [item["key"] for item in written["dailyCoverage"]["missing"]]
        self.assertEqual(missing[-1], "2026-12-20")

    def test_import_backfills_a_missing_day_and_extends_confirmed(self):
        code = quiet(
            main,
            ["import", "--root", str(self.root), "--deals", "70", "--date", "2026-12-17", "--now", "2026-12-23"],
        )
        self.assertEqual(code, 0)
        latest = load_json(self.root / "fangdi.json")
        self.assertEqual(latest["mtd"]["deals"], 2000 + 70 + 90)
        self.assertEqual(latest["mtd"]["confirmed"], {"deals": 2070, "through": "2026-12-17"})
        self.assertEqual(latest["mtd"]["missingDays"], ["2026-12-18", "2026-12-19", "2026-12-20"])
        self.assertNotIn("2026-12-17", [item["key"] for item in latest["dailyCoverage"]["missing"]])

    def test_publish_refuses_to_drop_an_archived_day(self):
        latest = load_json(self.root / "fangdi.json")
        latest["updated"] = "2026-12-23"
        with self.assertRaises(ValueError) as caught:
            publish_latest(self.root, latest)
        self.assertIn("2026-12-01", str(caught.exception))
        self.assertFalse((self.root / "snapshots" / "2026-12-23.json").exists())


if __name__ == "__main__":
    unittest.main()
