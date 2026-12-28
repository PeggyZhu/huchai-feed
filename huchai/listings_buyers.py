"""Buyer intent from reviewed XHS search results, independent of listing scores.

python -m huchai.listings_buyers samples.json labels.json YYYY-MM-DD
Samples use listings_timing.replay's format plus coverage (successful, comparable
daily searches through that date, including zero results). Supply ALL name
matches, not just demolition mentions. Labels keyed by note ID: seen (review
date), kind, scope (number of targeted communities), author (stable anonymous
key). Historical publication alignment is not evidence of timely discovery.
"""
import csv
import json
import sys
from datetime import date, timedelta
from pathlib import Path

from .listings_timing import replay
from .listings_alerts import plate_history, _source_rows

WEIGHTS = {"明确求购": 1, "本人看房": .6, "中介代求": .25, "泛求": .2}
EXCLUDED = {"无买意", "出售", "租赁", "装修", "传闻"}


def buyer_index(first, rows, labels, coverage, as_of):
    """Two non-overlapping weeks ending on first trigger, Shanghai dates."""
    if not first or first > as_of:
        return [None, None, None, "无触发", 0, 0]
    weeks = [{}, {}]
    pending = 0
    late = 0
    for key, day, delta, _ in rows:
        if day is None:
            pending += 1
            continue
        if day > as_of or not -13 <= delta <= 0:
            continue
        label = labels.get(key, {})
        if not label.get("seen") or date.fromisoformat(label["seen"]) > as_of:
            pending += 1
            continue
        kind = label.get("kind")
        if kind in EXCLUDED:
            continue
        scope = label.get("scope")
        if kind not in WEIGHTS or type(scope) is not int or scope < 1:
            pending += 1
            continue
        # Show provisional evidence even if the author is unknown; never score it.
        author = label.get("author")
        if not author:
            pending += 1
        if date.fromisoformat(label["seen"]) > first:
            late += 1
        week = weeks[int(delta < -6)]
        identity = author or ("unknown", key)
        week[identity] = max(week.get(identity, 0), WEIGHTS[kind] / scope)
    current, previous = (sum(w.values()) for w in weeks)
    covered = set(coverage)
    complete = all((first - timedelta(days=i)).isoformat() in covered for i in range(14))
    score = None
    if not complete or pending:
        status = "数据不足"
    elif late:
        status = "事后补录"
    elif len(weeks[0].keys() | weeks[1].keys()) < 3:
        status = "样本不足"
    else:
        # Shrink small changes toward 50. No signal from posts after the trigger.
        score = round(50 + 50 * (current - previous) / (current + previous + 2), 1)
        status = "升温" if score >= 60 else "降温" if score <= 40 else "平稳"
    return [round(current, 3), round(previous, 3), score, status, pending, late]


def historical_index(sample, history, first, rows, labels, as_of):
    """Do not interpret unavailable pre-announcement snapshots as negative signals."""
    if not first:
        docs = [doc for doc in history.get(sample["slug"], [])
                if doc["查询日"] <= as_of.isoformat()]
        if not docs:
            return [None, None, None, "缺挂牌快照", 0, 0]
        if not any(row.get("小区") == sample["name"] for doc in docs
                   for row in _source_rows(doc)):
            return [None, None, None, "缺小区记录", 0, 0]
    return buyer_index(first, rows, labels, sample.get("coverage", []), as_of)


def main(samples_path, labels_path, cutoff):
    samples, labels = [json.loads(Path(p).read_text(encoding="utf-8"))
                       for p in (samples_path, labels_path)]
    as_of = date.fromisoformat(cutoff)
    for sample in samples:
        for note in sample["notes"]:
            label = labels.get(note["id"])
            if label and label.get("seen"):
                label["seen"] = max(label["seen"], note["seen"])
    history = plate_history(Path.cwd())
    writer = csv.writer(sys.stdout)
    writer.writerow(["小区", "首次触发", "当周意向量（含待核）", "前周意向量（含待核）",
                     "买方入场指数", "趋势", "待核", "触发后补录买意"])
    for sample, (name, first, rows) in zip(samples, replay(Path.cwd(), samples, as_of)):
        writer.writerow([name, first, *historical_index(sample, history, first, rows, labels, as_of)])


if __name__ == "__main__":
    main(*sys.argv[1:])
