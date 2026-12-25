"""Daily series and month-to-date derived from every snapshot we hold.

``fangdi.json`` is a view, not the source of truth: the daily series is the
union of all ``snapshots/*.json`` (plus the current ``fangdi.json``), newest
snapshot winning per date. Month-to-date and the current partial month are
recomputed from that union so every writer derives them the same way.
"""

from __future__ import annotations

import calendar
import copy
import datetime as dt
from pathlib import Path

from huchai.corrections import apply_corrections, load_corrections
from huchai.snapshot import (
    assert_covers_history,
    atomic_write,
    dump,
    history_paths,
    index_document,
    load_history,
    load_json,
    validate_snapshot,
)

# Daily rows before this date are hand-picked peaks, not a series, so gaps
# before it are not reported as missing.
DAILY_SERIES_START = "2026-12-01"
MISSING_NOTE = "没有任何快照收录这一天的网签套数。未插值，也没有估算。"
META_KEYS = ("updated", "asOf", "source", "writer", "ingest", "endpoint")


def union_document(sources: list[dict]) -> dict:
    """Fold snapshot documents into one, newest ``updated`` winning per key.

    ``sources`` with the same ``updated`` keep their given order: later wins.
    """

    if not sources:
        raise ValueError("no snapshots to rebuild from")
    ordered = sorted(enumerate(sources), key=lambda pair: (pair[1]["updated"], pair[0]))
    ordered_docs = [doc for _index, doc in ordered]
    newest = ordered_docs[-1]

    daily: dict[str, dict] = {}
    complete: dict[str, dict] = {}
    partial: dict[str, dict] = {}
    for document in ordered_docs:
        for row in document["daily"]:
            daily[row["key"]] = copy.deepcopy(row)
        for row in document["monthly"]:
            target = partial if row.get("partial") else complete
            target[row["key"]] = copy.deepcopy(row)
    monthly = dict(partial)
    monthly.update(complete)

    merged: dict = {}
    for key in META_KEYS:
        if key in newest:
            merged[key] = newest[key]
    merged["asOf"] = max(document["asOf"] for document in ordered_docs)
    merged["mtd"] = copy.deepcopy(newest["mtd"])
    merged["monthly"] = [monthly[key] for key in sorted(monthly)]
    merged["daily"] = [daily[key] for key in sorted(daily)]
    for key, value in newest.items():
        if key not in merged and key not in ("dailyCoverage",):
            merged[key] = copy.deepcopy(value)
    refresh_derived(merged, collect_anchors(ordered_docs))
    return merged


def collect_anchors(sources: list[dict]) -> dict[str, dict]:
    """Sourced month-to-date cumulatives, latest ``through`` per month.

    A legacy ``mtd`` (written before ``basis`` existed, by hand or by the old
    merge) with a number is a cumulative someone read off a page. A derived
    ``mtd`` only passes on the ``anchor`` it was built from, so a lower bound
    over missing days never turns into an official figure.
    """

    anchors: dict[str, dict] = {}
    for document in sorted(sources, key=lambda item: item["updated"]):
        mtd = document.get("mtd") or {}
        if "basis" in mtd:
            candidate = mtd.get("anchor")
        elif isinstance(mtd.get("deals"), int) and mtd.get("through"):
            candidate = {
                "deals": mtd["deals"],
                "through": mtd["through"],
                "yoy": mtd.get("yoy"),
                "note": mtd.get("note") or "",
                "snapshot": document["updated"],
            }
        else:
            candidate = None
        if not candidate:
            continue
        month = candidate["through"][:7]
        held = anchors.get(month)
        if held is None or candidate["through"] >= held["through"]:
            anchors[month] = dict(candidate)
    return anchors


def month_to_date(daily: list[dict], anchor: dict | None, month_key: str, through: str) -> dict:
    """Cumulative for ``month_key`` up to ``through`` from what we hold.

    The base is the official cumulative when there is one, otherwise the
    contiguous run of daily rows from the 1st (at least two days). Daily rows
    after the base are added; days with no row are listed in ``missingDays``
    and the total is then a lower bound (``complete: false``). With no base
    at all ``deals`` is ``None``: sparse days are not a cumulative.
    """

    days = {row["key"]: int(row["deals"]) for row in daily if row["key"][:7] == month_key and row["key"] <= through}
    first = f"{month_key}-01"
    if anchor is not None and (anchor["through"][:7] != month_key or anchor["through"] > through):
        anchor = None

    base_deals: int | None = None
    base_through: str | None = None
    basis = "daily"
    if anchor is not None:
        base_deals, base_through, basis = int(anchor["deals"]), anchor["through"], "official"
    else:
        run = _run_from(first, days, through)
        if len(run) >= 2:
            base_deals, base_through = sum(days[key] for key in run), run[-1]

    if base_through is None:
        present = sorted(days)
        missing = [key for key in _dates(first, through) if key not in days]
        return {
            "deals": None,
            "through": through,
            "complete": False,
            "basis": "none",
            "present": present,
            "missingDays": missing,
            "confirmed": None,
            "anchor": None,
        }

    tail = _dates(_next(base_through), through)
    added = [key for key in tail if key in days]
    missing = [key for key in tail if key not in days]
    confirmed_through = base_through
    confirmed_deals = base_deals
    for key in tail:
        if key not in days:
            break
        confirmed_through = key
        confirmed_deals += days[key]
    if added and basis == "official":
        basis = "official+daily"
    return {
        "deals": base_deals + sum(days[key] for key in added),
        "through": through,
        "complete": not missing,
        "basis": basis,
        "base": {"deals": base_deals, "through": base_through},
        "added": added,
        "missingDays": missing,
        "confirmed": {"deals": confirmed_deals, "through": confirmed_through},
        "anchor": anchor,
    }


def refresh_derived(document: dict, anchors: dict[str, dict]) -> None:
    """Recompute ``mtd``, partial month rows and ``dailyCoverage`` in place."""

    as_of = document["asOf"]
    month_key = as_of[:7]
    monthly = {row["key"]: row for row in document["monthly"]}

    months = {row["key"][:7] for row in document["daily"]} | set(anchors) | {month_key}
    for key in sorted(months):
        if key > month_key:
            continue
        existing = monthly.get(key)
        if existing is not None and not existing.get("partial"):
            continue
        through = min(as_of, month_end(key))
        result = month_to_date(document["daily"], anchors.get(key), key, through)
        if result["deals"] is None:
            continue
        row = _month_row(key, result, existing)
        monthly[key] = row
    document["monthly"] = [monthly[key] for key in sorted(monthly)]

    current = monthly.get(month_key)
    if current is not None and not current.get("partial"):
        document["mtd"] = {"deals": current["deals"], "yoy": current.get("yoy"), "through": month_end(month_key)}
    else:
        result = month_to_date(document["daily"], anchors.get(month_key), month_key, as_of)
        document["mtd"] = _mtd_block(month_key, result)

    coverage = daily_coverage(document["daily"], as_of)
    if coverage is None:
        document.pop("dailyCoverage", None)
    else:
        document["dailyCoverage"] = coverage


def daily_coverage(daily: list[dict], as_of: str) -> dict | None:
    if as_of < DAILY_SERIES_START:
        return None
    held = {row["key"] for row in daily}
    window = _dates(DAILY_SERIES_START, as_of)
    missing = [key for key in window if key not in held]
    return {
        "from": DAILY_SERIES_START,
        "through": as_of,
        "present": len(window) - len(missing),
        "missing": [{"key": key, "status": "missing", "note": MISSING_NOTE} for key in missing],
    }


def load_sources(root: Path) -> list[dict]:
    """Every dated snapshot, then ``fangdi.json`` (wins a tie on ``updated``)."""

    sources = []
    for path in history_paths(root):
        document = load_json(path)
        validate_snapshot(document)
        sources.append(document)
    latest_path = root / "fangdi.json"
    if latest_path.is_file():
        latest = load_json(latest_path)
        validate_snapshot(latest)
        sources.append(latest)
    return sources


def rebuild_latest(root: Path) -> dict:
    sources = load_sources(root)
    merged = union_document(sources)
    corrections = load_corrections(root)
    if not corrections:
        return merged
    corrected = apply_corrections(merged, corrections, sources=sources)
    refresh_derived(corrected, collect_anchors(sources))
    return corrected


def run_rebuild(root: Path, *, check: bool = False, dry_run: bool = False) -> int:
    """Regenerate ``fangdi.json`` and ``snapshots/index.json`` from the archives."""

    root = root.resolve()
    rebuilt = rebuild_latest(root)
    validate_snapshot(rebuilt)
    assert_covers_history(root, rebuilt)
    text = dump(rebuilt)
    index_text = dump(index_document(load_history(root)))
    latest_path = root / "fangdi.json"
    index_path = root / "snapshots" / "index.json"
    stale = [
        path.relative_to(root).as_posix()
        for path, wanted in ((latest_path, text), (index_path, index_text))
        if not path.is_file() or path.read_text(encoding="utf-8") != wanted
    ]
    coverage = rebuilt.get("dailyCoverage") or {}
    missing = [item["key"] for item in coverage.get("missing", [])]
    mtd = rebuilt["mtd"]
    print(f"asOf {rebuilt['asOf']}  daily {len(rebuilt['daily'])} 天")
    if coverage:
        print(f"{coverage['from']} 至 {coverage['through']}：收录 {coverage['present']} 天，缺失 {len(missing)} 天")
        if missing:
            print("缺失：" + "、".join(missing))
    print(f"月内累计 {mtd.get('deals')}（截至 {mtd.get('through')}，{'完整' if mtd.get('complete', True) else '有缺日'}）")
    if check:
        if stale:
            print("与快照重建结果不一致：" + "、".join(stale) + "。请运行 python3 -m huchai rebuild，不要手改。")
            return 1
        print("fangdi.json 与快照重建结果一致")
        return 0
    if dry_run:
        print(text)
        print("dry-run: no files written")
        return 0
    if not stale:
        print("unchanged")
        return 0
    atomic_write(latest_path, text)
    atomic_write(index_path, index_text)
    print("wrote " + "、".join(stale))
    return 0


def month_end(month_key: str) -> str:
    year, month = (int(part) for part in month_key.split("-"))
    return f"{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}"


def _mtd_block(month_key: str, result: dict) -> dict:
    through = result["through"]
    partial = through < month_end(month_key)
    block = {
        "deals": result["deals"],
        "yoy": None,
        "through": through,
        "partial": partial or not result["complete"],
        "complete": result["complete"],
        "basis": result["basis"],
        "missingDays": result["missingDays"],
        "confirmed": result["confirmed"],
        "anchor": result["anchor"],
        "note": _note(result, partial),
    }
    anchor = result["anchor"]
    if anchor is not None and result["basis"] == "official" and result["deals"] == anchor["deals"]:
        block["yoy"] = anchor.get("yoy")
    return block


def _month_row(key: str, result: dict, existing: dict | None) -> dict:
    row = {
        "key": key,
        "deals": result["deals"],
        "sourced": True,
        "note": _note(result, True, month=True),
        "partial": True,
    }
    if not result["complete"]:
        row["complete"] = False
        row["missingDays"] = result["missingDays"]
    if existing is not None and existing.get("yoy") is not None and result["basis"] == "official":
        row["yoy"] = existing["yoy"]
    return row


def _note(result: dict, partial: bool, *, month: bool = False) -> str:
    if result["deals"] is None:
        present = result["present"]
        if not present:
            coverage = "本月还没有收录到单日"
        elif len(present) == 1:
            coverage = f"只收录到 {present[0]} 一天"
        elif len(present) > 8:
            coverage = f"已收录 {len(present)} 天（{present[0]} 至 {present[-1]}）"
        else:
            coverage = "已收录 " + "、".join(present)
        reason = "一天不能当成月内累计。" if len(present) == 1 else "中间有缺日，没有完整月内累计。"
        return coverage + "，" + reason

    base = result["base"]
    if result["basis"].startswith("official"):
        text = f"官方累计 {base['deals']} 套（截至 {base['through']}）"
    else:
        text = f"{base['through'][:8]}01 至 {base['through']} 的连续日合计 {base['deals']} 套"
    if result["added"]:
        text += "，加已收录单日 " + "、".join(result["added"])
    text += "。含商业、车位。"
    if result["missingDays"]:
        text += (
            f"缺 {len(result['missingDays'])} 天（" + "、".join(result["missingDays"]) + "），"
            f"合计 {result['deals']} 套只是下限，实际月内累计更高。"
            f"连续无缺的累计到 {result['confirmed']['through']} 为 {result['confirmed']['deals']} 套。"
        )
    if partial:
        text += "未完月，不估算整月。" if not month else "未到月底。"
    return text


def _run_from(first: str, days: dict[str, int], through: str) -> list[str]:
    run = []
    for key in _dates(first, through):
        if key not in days:
            break
        run.append(key)
    return run


def _dates(start: str, end: str) -> list[str]:
    if start > end:
        return []
    cursor = dt.date.fromisoformat(start)
    last = dt.date.fromisoformat(end)
    found = []
    while cursor <= last:
        found.append(cursor.isoformat())
        cursor += dt.timedelta(days=1)
    return found


def _next(day: str) -> str:
    return (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
