"""Local, aggregate-only watchlist. Never changes published alerts or approvals."""
from collections import Counter
from datetime import timedelta
from fractions import Fraction
from html import escape
import json
from pathlib import Path

from .listings import LISTINGS_DIR
from .listings_alerts import (
    NEW_MIN, NEW_Q, REMOVED_MIN, REMOVED_SHARE, archive_path, binomial_tail,
    guard_rows_dir, read_row_archive,
)
from .listings_crawl import load_approval
from .listings_prune import crawl_incomplete, protected_names

WINDOWS = (3, 7, 14)


def snapshot(root, rows_dir, plate, day):
    """Prefer a trial pair. A damaged trial must not silently become a formal observation."""
    date = day.isoformat()
    for folder in ("daily-trial", ""):
        path = root / LISTINGS_DIR / folder / f"{plate.slug}-{date}.json"
        tsv = archive_path(rows_dir / folder, plate.slug, date)
        if not path.exists() and not tsv.exists():
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if (crawl_incomplete(doc) or doc["查询日"] != date
                    or doc.get("板块") != f"{plate.district_name} {plate.name}"):
                return None
            records = read_row_archive(tsv)
            counts = Counter(row["窗口"] for row in records)
            expected = {k: doc["板块层"].get(k) for k in ("近1个月", "前2个月")}
            if not counts["前2个月"] or counts != Counter(expected):
                return None
            if any(not row["键"].strip() for row in records):
                return None
            return records
        except (ValueError, OSError, TypeError):
            return None
    return None


def changes(previous, current, protected):
    """Two endpoints, not cumulative transactions. Aging into 前2个月 is not a loss."""
    def index(records, recent=False):
        return {r["键"]: r["小区"] for r in records if not recent or r["窗口"] == "近1个月"}

    old, new = index(previous), index(current)
    before, now = index(previous, True), index(current, True)
    added = Counter(now[k] for k in now.keys() - old.keys())
    gone = Counter(before[k] for k in before.keys() - new.keys())
    base = Fraction(added.total(), len(now)) if now else Fraction(0)
    old_counts, counts = Counter(before.values()), Counter(now.values())
    items = []
    for name in sorted(added.keys() | gone.keys()):
        tags = []
        if name and name not in protected:
            if added[name] >= NEW_MIN and binomial_tail(counts[name], added[name], base) <= NEW_Q:
                tags.append("新挂集中")
            if gone[name] >= REMOVED_MIN and gone[name] >= old_counts[name] * REMOVED_SHARE:
                tags.append("集中消失待核")
        items.append({"小区": name or "未归入", "新增": added[name], "消失": gone[name],
                      "净增": added[name] - gone[name], "预警": tags})
    return {"新增": added.total(), "消失": gone.total(), "净增": added.total() - gone.total(),
            "明细": items}


def build_report(root, rows_dir, day, plates):
    protected = protected_names(load_approval(root))
    windows = []
    for plate in dict.fromkeys(plates):
        current = snapshot(root, rows_dir, plate, day)
        for days in WINDOWS:
            start = day - timedelta(days=days)
            row = {"板块": f"{plate.district_name} {plate.name}", "天数": days, "基准日": start.isoformat()}
            if current is None:
                row["缺测"] = "查询日存档缺失或不完整"
            else:
                previous = snapshot(root, rows_dir, plate, start)
                if previous is None:
                    row["缺测"] = "基准日存档缺失或不完整"
                else:
                    row.update(changes(previous, current, protected.get(plate.slug, set())))
            windows.append(row)
    return {"查询日": day.isoformat(), "窗口": windows}


def render(report):
    rows, alerts, details = [], [], []
    for row in report["窗口"]:
        label = f'{escape(row["板块"])} · {row["天数"]}天'
        cells = f'<td>{label}</td><td>{row["基准日"]}</td>'
        if "缺测" in row:
            rows.append(f'<tr>{cells}<td colspan="3">{row["缺测"]}</td></tr>')
            continue
        rows.append(f'<tr>{cells}<td>{row["新增"]}</td><td>{row["消失"]}</td><td>{row["净增"]:+}</td></tr>')
        lines = []
        for item in row["明细"]:
            lines.append(f'<tr><td>{escape(item["小区"])}</td><td>{item["新增"]}</td>'
                         f'<td>{item["消失"]}</td><td>{item["净增"]:+}</td></tr>')
            if item["预警"]:
                alerts.append(f'<li>{label} · {escape(item["小区"])} · <b>{"、".join(item["预警"])}</b>'
                              f'　新增 {item["新增"]}，消失 {item["消失"]}，净增 {item["净增"]:+}</li>')
        if lines:
            details.append(f'<details><summary>{label} · {len(lines)} 项变化</summary>'
                           '<table><tr><th>小区</th><th>新增</th><th>消失</th><th>净增</th></tr>'
                           + ''.join(lines) + '</table></details>')
    valid = sum("缺测" not in w for w in report["窗口"])
    if not alerts:
        alerts.append("<li>可比较窗口内暂无提醒。</li>" if valid else "<li>数据不足，暂时无法判断。</li>")
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>日频挂牌观察</title><style>
body{{font:16px/1.7 system-ui;margin:3% auto;padding:0 16px;max-width:880px;color:#163a38}}
table{{width:100%;border-collapse:collapse}}th,td{{padding:7px;border-bottom:1px solid #ddd;text-align:right}}
th:first-child,td:first-child{{text-align:left}}b{{color:#963e18}}p{{color:#526664}}
</style><h1>日频挂牌观察 · {report["查询日"]}</h1>
<p>仅供核查，不影响正式评级和已核名单。按两端逐套键去重比较，净增为新增减消失。消失不代表成交或征收。</p>
<h2>优先核查</h2><p>可比较 {valid} / {len(report["窗口"])} 个窗口</p><ul>{''.join(alerts)}</ul>
<h2>板块变化（套）</h2><table><tr><th>板块与窗口</th><th>基准日</th><th>新增</th><th>消失</th><th>净增</th></tr>
{''.join(rows)}</table><p>新挂集中要求新增至少 3 套且相对板块的二项尾概率不超过 5%。集中消失要求至少 3 套且占原近月挂牌一半以上。</p>
<h2>小区明细</h2>{''.join(details) or '<p>暂无可展示的变化。</p>'}</html>"""


def write_report(root, rows_dir, day, plates, log=print):
    rows_dir = guard_rows_dir(rows_dir, root)
    report = build_report(root, rows_dir, day, plates)
    directory = Path(root) / LISTINGS_DIR / "daily-trial" / "reports"
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{day}-" + "-".join(sorted({p.slug for p in plates}))
    for ext, content in (("json", json.dumps(report, ensure_ascii=False, indent=2)), ("html", render(report))):
        path = directory / f"{stem}.{ext}"
        temp = path.with_suffix(f".{ext}.tmp")
        temp.write_text(content, encoding="utf-8")
        temp.replace(path)
    valid = [w for w in report["窗口"] if "缺测" not in w]
    hits = sum(bool(item["预警"]) for w in valid for item in w["明细"])
    outcome = f"{hits} 条提醒" if valid else "数据不足，暂时无法判断"
    log(f"日频观察：可比较 {len(valid)}/{len(report['窗口'])} 个窗口，{outcome}。{path}")
    return report
