"""Offline matching for prefiltered, community-specific evidence. No alert mutations."""
from datetime import date, datetime, timedelta, timezone

from .listings_alerts import _approval, evaluate_snapshot, plate_history, track

SHANGHAI = timezone(timedelta(hours=8))


def episode(series):
    """Use the latest observed hit in the supplied history, not the crawl date."""
    end = next((i for i in reversed(range(len(series))) if series[i][1]), None)
    if end is None:
        return None
    start = track(series[:end + 1])["首次出现日"]
    return date.fromisoformat(start)


def match(notes, first, as_of, lead=14, lag=7):
    """Inclusive calendar days. Review must verify scope, event and source.
    'seen' is first availability of this version, including its review.
    """
    result = []
    used = set()
    for note in notes:
        key = note.get("id")
        if not key or key in used:
            continue
        stamp = note.get("timestamp")
        try:
            seen = date.fromisoformat(note["seen"])
            if seen > as_of:
                continue
            if type(stamp) not in (int, float) or not 0 < stamp < 10**11:
                raise ValueError
            day = datetime.fromtimestamp(stamp, SHANGHAI).date()
            if day > seen:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            result.append((key, None, None, "时间待核"))
            continue
        used.add(key)
        delta = (day - first).days if first and first <= as_of else None
        if delta is None:
            status = "无触发"
        elif delta < -lead:
            status = "历史背景"
        elif delta > lag:
            status = "后续讨论"
        elif note.get("review") in ("征收项目已核", "成套项目已核"):
            status = note["review"]
        elif note.get("review") == "广告或装修":
            status = "排除"
        else:
            status = "待复核"
        result.append((key, day, delta, status))
    return result


def replay(root, samples, as_of):
    """Reconstruct from formal snapshots only, using the repository's alert rules."""
    approved, announced = _approval(root)
    history = plate_history(root)
    for sample in samples:
        slug, name = sample["slug"], sample["name"]
        series = []
        for doc in history.get(slug, []):
            day = doc["查询日"]
            if day <= as_of.isoformat():
                records = evaluate_snapshot(doc, approved.get(slug, set()), announced.get(slug, set()))
                series.append((day, bool(records.get(name, {}).get("级别"))))
        first = episode(series)
        yield name, first, match(sample["notes"], first, as_of)
