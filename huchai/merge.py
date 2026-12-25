"""Fold one crawled day into a snapshot without dropping history."""

from __future__ import annotations

import calendar
import copy
import datetime as dt

from huchai.client import API_URL
from huchai.parse import Observation
from huchai.series import collect_anchors, refresh_derived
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

    if observation.date >= merged["asOf"]:
        merged["asOf"] = observation.date
    merged["updated"] = updated
    merged["source"] = source_name or SOURCE
    merged["writer"] = "huchai-feed"
    merged["ingest"] = ingest
    merged["endpoint"] = API_URL
    refresh_derived(merged, collect_anchors([snapshot]))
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
        "note": observation.note or note or DAILY_NOTE,
    }
    if observation.source_url:
        row["sourceUrl"] = observation.source_url
    if observation.area is not None:
        row["area"] = round(observation.area, 2)
    if observation.amount_yuan is not None:
        row["amountYuan"] = round(observation.amount_yuan, 2)
    return row


def _month_end(month_key: str) -> str:
    year, month = (int(part) for part in month_key.split("-"))
    last = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-{last:02d}"


def _find(rows: list[dict], key: str) -> dict | None:
    for row in rows:
        if row.get("key") == key:
            return row
    return None
