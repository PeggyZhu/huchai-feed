"""Offline speculation signals from reviewed notes, separate from official evidence.

Run from the repo: python -m huchai.listings_speculation notes.json labels.json YYYY-MM-DD
Labels are keyed by note ID. Scope counts all targeted communities, even outside the sample.
"""
import csv
import json
import sys
from datetime import date
from pathlib import Path

from .listings_timing import replay


WEIGHTS = {"出售炒作预期": 2.0, "求购预期": 1.0, "求购带拆迁标签": 0.5}


def heat(first, rows, labels, as_of):
    """Weight explicit sale promotions twice as much as explicit demand.
    Ambiguous relocation-home ads are retained separately without assigning intent.
    """
    if not first:
        return ["不适用"] * 6
    points = 0.0
    buys, sales, uncertain, pending = [], [], [], []
    for key, day, delta, _ in rows:
        if delta is None or not -14 <= delta <= 7:
            continue
        label = labels.get(key, {})
        if not label.get("seen") or date.fromisoformat(label["seen"]) > as_of:
            pending.append(key)
            continue
        kind = label["kind"]
        if kind in WEIGHTS:
            scope = label["scope"]
            if type(scope) is not int or scope < 1:
                raise ValueError("scope must count all targeted communities")
            points += WEIGHTS[kind] / scope
            (sales if kind == "出售炒作预期" else buys).append(day)
        elif kind == "动迁房属性待核":
            uncertain.append(day)
        elif kind != "无交易信号":
            pending.append(key)
    def dates(days):
        return "、".join(d.isoformat() for d in sorted(days)) or "—"
    return [round(points, 4), dates(buys), dates(sales), dates(uncertain),
            len(pending), "完整" if (as_of - first).days >= 7 else "未满7天"]


def main(notes_path, labels_path, cutoff):
    samples, labels = [json.loads(Path(p).read_text(encoding="utf-8"))
                       for p in (notes_path, labels_path)]
    as_of = date.fromisoformat(cutoff)
    out = csv.writer(sys.stdout)
    out.writerow(["小区", "首次观察触发", "投机热度分", "求购日期", "明确预期出售日期",
                  "属性待核出售日期", "待标注数", "日历窗口"])
    for name, first, rows in replay(Path.cwd(), samples, as_of):
        out.writerow([name, first, *heat(first, rows, labels, as_of)])


if __name__ == "__main__":
    main(*sys.argv[1:])
