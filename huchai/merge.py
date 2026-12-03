"""Fold one crawled day into a snapshot without dropping history."""

from __future__ import annotations

import calendar
import copy
import datetime as dt

from huchai.client import API_URL
from huchai.parse import Observation
from huchai.snapshot import REVISABLE_ORIGINS

SOURCE = "网上房地产（fangdi.com.cn 二手房昨日网签，含商业、车位）"
DAILY_NOTE = "含商业、车位。网上房地产二手房昨日网签。"


def merge_observation(
    snapshot: dict,
    observation: Observation,
    *,
    updated: str,
    origin: str = "fangdi",
    note: str | None = None,
    source_name: str | None = None,
    ingest: str = "crawl",
) -> tuple[dict, bool]:
    """Return ``(document, changed)``. The input snapshot is not mutated."""

    existing = _find(snapshot["daily"], observation.date)
    if existing is not None and int(existing["deals"]) == observation.deals and snapshot["asOf"] >= observation.date:
        return snapshot, False
    if existing is not None and int(existing["deals"]) != observation.deals and existing.get("origin") not in REVISABLE_ORIGINS:
        raise ValueError(
            f"refusing to overwrite hand-curated {observation.date}: "
            f"{existing['deals']} vs {observation.deals}"
        )

    merged = copy.deepcopy(snapshot)
    row = _daily_row(observation, origin=origin, note=note)
    if existing is None:
        merged["daily"].append(row)
    else:
        for index, item in enumerate(merged["daily"]):
            if item["key"] == observation.date:
                merged["daily"][index] = row
                break
    merged["daily"].sort(key=lambda item: item["key"])

    previous_as_of = snapshot["asOf"]
    previous_mtd = copy.deepcopy(snapshot.get("mtd") or {})
    if observation.date >= merged["asOf"]:
        merged["asOf"] = observation.date
    merged["updated"] = updated
    merged["source"] = source_name or SOURCE
    merged["writer"] = "huchai-feed"
    merged["ingest"] = ingest
    merged["endpoint"] = API_URL
    _recompute_month(merged, observation.date[:7])
    if observation.date[:7] == previous_as_of[:7] or merged["asOf"][:7] != previous_as_of[:7]:
        _recompute_mtd(merged, previous_mtd, previous_as_of)
    return merged, True


def merge_month(
    snapshot: dict,
    month_key: str,
    deals: int,
    *,
    yoy: float | int | None = None,
    note: str,
    updated: str,
    source_name: str | None = None,
    ingest: str = "import",
    today: dt.date | None = None,
) -> tuple[dict, bool]:
    """Fold a sourced complete month into a snapshot without adding daily rows.

    The input snapshot is not mutated. A month already marked complete is
    left alone when the total matches, and refused when it differs.
    """

    month_key = _validated_month_key(month_key)
    if not isinstance(deals, int) or isinstance(deals, bool) or deals < 1:
        raise ValueError("完整月套数必须是正整数")
    yoy = _normalize_yoy(yoy)
    month_end = _month_end(month_key)
    if today is not None and month_end >= today.isoformat():
        raise ValueError(f"{month_key} 尚未结束，不能录入完整月")

    existing = _find(snapshot["monthly"], month_key)
    if existing is not None and not existing.get("partial"):
        same_deals = int(existing["deals"]) == deals
        same_yoy = (existing.get("yoy") is None and yoy is None) or existing.get("yoy") == yoy
        mtd = snapshot.get("mtd") or {}
        already_closed = (
            same_deals
            and same_yoy
            and not mtd.get("partial")
            and mtd.get("deals") == deals
            and mtd.get("through") == month_end
            and snapshot["asOf"] >= month_end
        )
        if already_closed:
            return snapshot, False
        if not same_deals:
            raise ValueError(
                f"refusing to overwrite complete month {month_key}: "
                f"{existing['deals']} vs {deals}"
            )

    row: dict = {
        "key": month_key,
        "deals": deals,
        "sourced": True,
    }
    if yoy is not None:
        row["yoy"] = yoy
    if note:
        row["note"] = note

    merged = copy.deepcopy(snapshot)
    rows = merged["monthly"]
    if existing is None:
        rows.append(row)
    else:
        for index, item in enumerate(rows):
            if item["key"] == month_key:
                rows[index] = row
                break
    rows.sort(key=lambda item: item["key"])

    if merged["asOf"] < month_end:
        merged["asOf"] = month_end
    merged["updated"] = updated
    merged["source"] = source_name or SOURCE
    merged["writer"] = "huchai-feed"
    merged["ingest"] = ingest
    merged["endpoint"] = API_URL

    if merged["asOf"][:7] == month_key:
        closed = {
            "deals": deals,
            "yoy": yoy,
            "through": month_end,
        }
        merged["mtd"] = closed
    return merged, True


def _normalize_yoy(yoy: float | int | None) -> float | int | None:
    if yoy is None:
        return None
    if isinstance(yoy, bool) or not isinstance(yoy, (int, float)):
        raise ValueError("同比必须是数字")
    if float(yoy) == int(yoy):
        return int(yoy)
    return float(yoy)


def _validated_month_key(month_key: str) -> str:
    if not isinstance(month_key, str) or len(month_key) != 7 or month_key[4] != "-":
        raise ValueError(f"完整月必须是 YYYY-MM，收到 {month_key!r}")
    try:
        year = int(month_key[:4])
        month = int(month_key[5:7])
        dt.date(year, month, 1)
    except ValueError as exc:
        raise ValueError(f"完整月不是有效月份：{month_key}") from exc
    if month_key != f"{year:04d}-{month:02d}":
        raise ValueError(f"完整月必须是 YYYY-MM，收到 {month_key!r}")
    return month_key


def _daily_row(observation: Observation, *, origin: str, note: str | None) -> dict:
    row = {
        "key": observation.date,
        "deals": observation.deals,
        "sourced": True,
        "origin": origin,
        "note": note or DAILY_NOTE,
    }
    if observation.area is not None:
        row["area"] = round(observation.area, 2)
    if observation.amount_yuan is not None:
        row["amountYuan"] = round(observation.amount_yuan, 2)
    return row


def _recompute_month(snapshot: dict, month_key: str) -> None:
    rows = snapshot["monthly"]
    existing = _find(rows, month_key)
    if existing is not None and not existing.get("partial"):
        return
    days = [row for row in snapshot["daily"] if row["key"].startswith(month_key)]
    dates = [row["key"] for row in days]
    # One day is a daily print, not a month total. October's hand partials stay put
    # until a real contiguous run from the 1st exists.
    if not _contiguous_from_start(dates) or len(dates) < 2:
        return
    last = _month_end(month_key)
    covered_through = dates[-1]
    partial = covered_through < last
    updated = {
        "key": month_key,
        "deals": sum(int(row["deals"]) for row in days),
        "sourced": True,
        "note": (
            f"截至 {covered_through} 的连续日合计，含商业、车位，未到月底。"
            if partial
            else "本月各日均已收录，合计为完整月，含商业、车位。"
        ),
    }
    if partial:
        updated["partial"] = True
    if existing is not None and existing.get("yoy") is not None:
        updated["yoy"] = existing["yoy"]
    if existing is None:
        rows.append(updated)
    else:
        for index, item in enumerate(rows):
            if item["key"] == month_key:
                rows[index] = updated
                break
    rows.sort(key=lambda item: item["key"])


def _recompute_mtd(snapshot: dict, previous_mtd: dict, previous_as_of: str) -> None:
    """Refresh the month-to-date block from days we actually hold.

    A single day is not promoted to a cumulative. A hand-entered cumulative in
    the same month is left alone when the crawled days still have gaps, so a
    new peak day cannot wipe a sourced total such as October's 14174.
    """

    as_of = snapshot["asOf"]
    month_key = as_of[:7]
    days = [row for row in snapshot["daily"] if row["key"].startswith(month_key) and row["key"] <= as_of]
    days.sort(key=lambda row: row["key"])
    dates = [row["key"] for row in days]
    month_row = _find(snapshot["monthly"], month_key)
    contiguous = _contiguous_from_start(dates) and bool(dates) and dates[-1] == as_of
    if contiguous and len(dates) >= 2:
        partial = as_of < _month_end(month_key)
        snapshot["mtd"] = {
            "deals": sum(int(row["deals"]) for row in days),
            "yoy": month_row.get("yoy") if month_row and month_row.get("yoy") is not None else None,
            "through": as_of,
            "partial": partial,
            "note": (
                f"截至 {as_of} 的连续日合计，含商业、车位。"
                if partial
                else f"{month_key} 各日均已收录，含商业、车位。"
            ),
        }
        return

    crossed_month = month_key != previous_as_of[:7]
    if not crossed_month and previous_mtd.get("deals") is not None:
        snapshot["mtd"] = previous_mtd
        return

    if len(dates) > 8:
        coverage = f"已收录 {len(dates)} 天（{dates[0]} 至 {dates[-1]}）"
    elif len(dates) == 1:
        coverage = f"只收录到 {dates[0]} 一天"
    elif dates:
        coverage = "已收录 " + "、".join(dates)
    else:
        coverage = "本月还没有收录到单日"
    reason = "中间有缺日，没有完整月内累计。" if len(dates) != 1 else "一天不能当成月内累计。"
    snapshot["mtd"] = {
        "deals": None,
        "yoy": None,
        "through": as_of,
        "partial": True,
        "note": coverage + "，" + reason,
    }


def _contiguous_from_start(dates: list[str]) -> bool:
    if not dates:
        return False
    ordered = sorted(dates)
    start = dt.date.fromisoformat(ordered[0][:7] + "-01")
    parsed = [dt.date.fromisoformat(value) for value in ordered]
    if parsed[0] != start:
        return False
    return all((right - left).days == 1 for left, right in zip(parsed, parsed[1:]))


def _month_end(month_key: str) -> str:
    year, month = (int(part) for part in month_key.split("-"))
    last = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-{last:02d}"


def _find(rows: list[dict], key: str) -> dict | None:
    for row in rows:
        if row.get("key") == key:
            return row
    return None
