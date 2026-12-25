"""已核小区 auto-review from 挂牌预警 levels across saved plate crawls.

After alerts are computed, each approved 小区 is scored on that plate's
saved ``data/listings/<plate>-<查询日>.json`` history. Weak or missing alerts
mark 降温观察. Two consecutive crawls with no alert, or three consecutive
crawls without a 强 alert, remove the 小区 and record 自动移除. Official
announcement protection, grace after 加入日, and neutral crawls (failed /
incomplete plate file, or no computable row) are applied first.

This module does not change 档位, ``assign_tier``, or fangdi.json. Weak
alerts are never added to 已核小区. A previously auto-removed 小区 that
later turns 强 stays out and is left 待核 for a person.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from pathlib import Path

from huchai.listings import LISTINGS_DIR
from huchai.listings_alerts import _approval, evaluate_snapshot, plate_history, track
from huchai.listings_crawl import APPROVAL_FILE, load_approval

GRACE_CRAWLS = 2
NO_ALERT_REMOVE = 2
NO_STRONG_REMOVE = 3
REMOVAL_REASON = "预警消退"
OBSERVE_LABEL = "降温观察"

# 曹杨三村在 approved.json 出现之前就已经对外公布。原核验日 / 最早挂牌查询日。
CAOYANG_PRE_FILE_JOIN = "2026-12-04"
CAOYANG_PRE_FILE_NAMES = ("曹杨五村", "曹杨九村", "曹杨二村")

JOIN_INFERENCE_NOTE = (
    "已核小区若无加入日：曹杨五村、曹杨九村、曹杨二村在 approved.json 出现前已公布，"
    "取 2026-12-04（原核验日，也是最早一份曹杨挂牌查询日）。"
    "其余小区取 approved.json git 历史里首次写入已核小区的提交日"
    "（宜川一村、宜川三村、宜川四村为 2026-12-05；2026-12-25 写入的小区为 2026-12-25）。"
    "git 不可用时退回该文件当时的核验日。之后新加入的小区在写入时记下加入日。"
)

PRUNE_RULES = (
    "加入已核小区之后的前 2 次该板块抓取为宽限期，不自动移除。宽限期内的抓取不计入连续消退次数。",
    "任一期为弱或没有预警，仍留在已核小区，但标为降温观察。",
    "连续 2 期完全没有预警，或连续 3 期没有强预警（弱或没有），自动移出已核小区，原因记预警消退。",
    "任一期强预警清零连续计数，并取消降温观察。持续（连续触发把弱升为强）按强计。",
    "核验状态为已公告、已公告移除、或其它已公告状态的小区，不自动移除。",
    "该板块已保存文件不完整或标为抓取失败，或该小区当天没有可计算的预警行（例如前 2 个月为 0 且旧文件没有冷启动），这一期中性：不计入移除，也不清零。没有写下文件的日期不进入该板块的抓取序列。",
    "自动移除后即使再次出现强预警也不自动加回，只显示待核。弱预警从不自动加入已核小区。",
)


def _parse_date(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return dt.date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        return None


def _approved_map(raw: dict) -> dict[str, list[str]]:
    approved = raw.get("已核小区") or {}
    if not isinstance(approved, dict):
        return {}
    result: dict[str, list[str]] = {}
    for slug, names in approved.items():
        if not isinstance(names, list):
            continue
        cleaned = [item.strip() for item in names if isinstance(item, str) and item.strip()]
        result[str(slug)] = cleaned
    return result


def _join_map(raw: dict) -> dict[str, dict[str, str]]:
    block = raw.get("加入日") or {}
    if not isinstance(block, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for slug, names in block.items():
        if not isinstance(names, dict):
            continue
        result[str(slug)] = {
            str(name): parsed
            for name, value in names.items()
            if (parsed := _parse_date(value))
        }
    return result


def announced_status(status: object) -> bool:
    text = str(status or "").strip()
    return bool(text) and ("已公告" in text)


def protected_names(raw: dict) -> dict[str, set[str]]:
    """小区 that must never be auto-removed: 已公告移除 or 核验 announced status."""
    protected: dict[str, set[str]] = {}
    for item in raw.get("已公告移除") or []:
        if isinstance(item, dict) and item.get("板块") and item.get("小区"):
            protected.setdefault(str(item["板块"]), set()).add(str(item["小区"]).strip())
    for item in raw.get("核验") or []:
        if not isinstance(item, dict):
            continue
        slug, name = item.get("板块"), item.get("小区")
        if slug and name and announced_status(item.get("状态")):
            protected.setdefault(str(slug), set()).add(str(name).strip())
    return protected


def crawl_incomplete(doc: dict) -> bool:
    """True when the saved plate file cannot support alert evaluation."""
    if not isinstance(doc, dict):
        return True
    if doc.get("失败") or doc.get("不完整") or doc.get("抓取失败"):
        return True
    status = str(doc.get("状态") or "")
    if status in {"失败", "不完整", "抓取失败"}:
        return True
    if not _parse_date(doc.get("查询日")):
        return True
    board = doc.get("板块层")
    if not isinstance(board, dict):
        return True
    for key in ("去重近1个月", "去重前2个月"):
        value = board.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return True
    return False


def _git_first_join_dates(root: Path) -> dict[tuple[str, str], str]:
    """First git commit date that listed each (板块, 小区) in 已核小区."""
    repo = Path(root).resolve()
    try:
        listed = subprocess.run(
            ["git", "-C", str(repo), "log", "--follow", "--pretty=format:%H %ad", "--date=short", "--", "data/listings/approved.json"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return {}
    if listed.returncode != 0 or not listed.stdout.strip():
        return {}
    found: dict[tuple[str, str], str] = {}
    for line in reversed(listed.stdout.splitlines()):
        parts = line.split()
        if len(parts) < 2:
            continue
        commit, date = parts[0], parts[1]
        shown = subprocess.run(
            ["git", "-C", str(repo), "show", f"{commit}:data/listings/approved.json"],
            check=False,
            capture_output=True,
            text=True,
        )
        if shown.returncode != 0:
            continue
        try:
            raw = json.loads(shown.stdout)
        except json.JSONDecodeError:
            continue
        parsed = _parse_date(date) or _parse_date(raw.get("核验日"))
        if not parsed:
            continue
        for slug, names in _approved_map(raw).items():
            for name in names:
                found.setdefault((slug, name), parsed)
    return found


def infer_join_date(
    slug: str,
    name: str,
    raw: dict,
    git_dates: dict[tuple[str, str], str] | None = None,
) -> str:
    stored = _join_map(raw).get(slug, {}).get(name)
    if stored:
        return stored
    if slug == "caoyang" and name in CAOYANG_PRE_FILE_NAMES:
        return CAOYANG_PRE_FILE_JOIN
    if git_dates and (slug, name) in git_dates:
        return git_dates[(slug, name)]
    fallback = _parse_date(raw.get("核验日"))
    if fallback:
        return fallback
    return CAOYANG_PRE_FILE_JOIN


def fill_join_dates(raw: dict, root: Path | None = None) -> dict[str, dict[str, str]]:
    git_dates = _git_first_join_dates(root) if root is not None else {}
    filled: dict[str, dict[str, str]] = {}
    stored = _join_map(raw)
    for slug, names in _approved_map(raw).items():
        filled[slug] = {}
        for name in names:
            filled[slug][name] = stored.get(slug, {}).get(name) or infer_join_date(slug, name, raw, git_dates)
    return filled


def _published_levels(docs: list[dict], approved: set, announced: set) -> list[dict[str, str | None]]:
    """Per crawl, 小区 → published 级别 (including 持续), or missing key if no row."""
    evaluations = [evaluate_snapshot(doc, approved, announced) for doc in docs]
    dates = [doc["查询日"] for doc in docs]
    published: list[dict[str, str | None]] = []
    for index, evaluation in enumerate(evaluations):
        current: dict[str, str | None] = {}
        for name, record in evaluation.items():
            series = [
                (dates[earlier], bool((evaluations[earlier].get(name) or {}).get("级别")))
                for earlier in range(index + 1)
            ]
            state = track(series)
            level = record.get("级别")
            if level == "弱" and state.get("上次触发"):
                level = "强"
            current[name] = level
        published.append(current)
    return published


def _level_token(level: str | None, missing: bool, incomplete: bool) -> str:
    if incomplete:
        return "不完整"
    if missing:
        return "缺行"
    if level == "强":
        return "强"
    if level == "弱":
        return "弱"
    return "无"


def evaluate_community(
    *,
    slug: str,
    name: str,
    join_date: str,
    docs: list[dict],
    published: list[dict[str, str | None]],
    protected: bool,
) -> dict:
    """Score one approved 小区. Does not mutate approved.json."""
    # Only this plate's saved files. A date that other plates crawled is not
    # treated as a failure here: plates entered the archive on different days.
    timeline = []
    for index, doc in enumerate(docs):
        date = doc["查询日"]
        levels = published[index] if index < len(published) else {}
        incomplete = crawl_incomplete(doc)
        missing = (not incomplete) and name not in levels
        level = None if missing or incomplete else levels.get(name)
        timeline.append(
            {
                "查询日": date,
                "级别": level,
                "记号": _level_token(level, missing, incomplete),
                "中性": incomplete or missing,
                "宽限": False,
            }
        )

    post_join = [item for item in timeline if item["查询日"] > join_date]
    grace_dates = {item["查询日"] for item in post_join[:GRACE_CRAWLS]}
    for item in timeline:
        item["宽限"] = item["查询日"] in grace_dates

    no_alert = 0
    no_strong = 0
    observe = False
    last_level = None
    last_date = None
    sequence = []
    for item in timeline:
        sequence.append(f"{item['查询日']}:{item['记号']}")
        if item["中性"]:
            continue
        last_level = item["级别"]
        last_date = item["查询日"]
        if item["级别"] == "强":
            no_alert = 0
            no_strong = 0
            observe = False
            continue
        observe = True
        # Join-day / pre-join crawls and the grace window can mark 降温观察,
        # but they do not count toward the consecutive removal thresholds.
        if item["查询日"] <= join_date or item["宽限"]:
            continue
        no_strong += 1
        if item["级别"] is None:
            no_alert += 1
        else:
            no_alert = 0

    # First 2 crawls with 查询日 after 加入日 are grace: never removed yet.
    in_grace = len(post_join) <= GRACE_CRAWLS

    remove = False
    reason = None
    if protected:
        action = "公告保护"
    elif in_grace:
        action = "宽限期"
    elif no_alert >= NO_ALERT_REMOVE:
        remove = True
        action = "自动移除"
        reason = REMOVAL_REASON
    elif no_strong >= NO_STRONG_REMOVE:
        remove = True
        action = "自动移除"
        reason = REMOVAL_REASON
    elif observe:
        action = OBSERVE_LABEL
    else:
        action = "保留"

    if observe and in_grace and not protected:
        action = "宽限期"

    return {
        "板块": slug,
        "小区": name,
        "加入日": join_date,
        "保护": protected,
        "宽限期": in_grace,
        "降温观察": observe and not remove,
        "移除": remove and not protected,
        "动作": action,
        "原因": reason,
        "最近查询日": last_date,
        "最近级别": last_level,
        "连续无预警": no_alert,
        "连续无强": no_strong,
        "级别序列": sequence,
    }


def _review_history(root: Path) -> dict[str, list[dict]]:
    """Exclude trial snapshots from removal counts and dates, including later weekly reviews."""
    return {
        slug: [doc for doc in docs if not doc.get("daily_trial")]
        for slug, docs in plate_history(root).items()
    }


def review_approved(root: Path, raw: dict | None = None) -> dict:
    """Evaluate every approved 小区 from saved plate files. Read-only."""
    root = Path(root).resolve()
    raw = raw if raw is not None else load_approval(root)
    history = _review_history(root)
    approved_sets, announced = _approval(root)
    join_dates = fill_join_dates(raw, root)
    protected = protected_names(raw)
    rows = []
    for slug, names in _approved_map(raw).items():
        docs = history.get(slug) or []
        published = _published_levels(docs, approved_sets.get(slug, set()), announced.get(slug, set())) if docs else []
        for name in names:
            rows.append(
                evaluate_community(
                    slug=slug,
                    name=name,
                    join_date=join_dates.get(slug, {}).get(name) or infer_join_date(slug, name, raw),
                    docs=docs,
                    published=published,
                    protected=name in protected.get(slug, set()),
                )
            )
    removals = [row for row in rows if row["移除"]]
    observe = [row for row in rows if row["降温观察"]]
    return {
        "加入日": join_dates,
        "加入日说明": raw.get("加入日说明") or JOIN_INFERENCE_NOTE,
        "规则": list(PRUNE_RULES),
        "小区": rows,
        "降温观察": [
            {
                "板块": row["板块"],
                "slug": row["板块"],
                "小区": row["小区"],
                "查询日": row["最近查询日"],
                "级别": row["最近级别"],
                "加入日": row["加入日"],
                "宽限期": row["宽限期"],
            }
            for row in observe
        ],
        "将移除": removals,
        "自动移除": list(raw.get("自动移除") or []),
    }


def _dump_approval(raw: dict) -> str:
    return json.dumps(raw, ensure_ascii=False, indent=2) + "\n"


def apply_review(root: Path, *, dry_run: bool = False, log=print) -> dict:
    """Write 加入日 / 降温观察 / 自动移除. dry_run prints the plan and writes nothing."""
    root = Path(root).resolve()
    path = root / LISTINGS_DIR / APPROVAL_FILE
    if not path.is_file():
        log("没有 data/listings/approved.json，跳过已核小区预警复核。")
        return {"小区": [], "将移除": [], "降温观察": [], "写入": False}
    raw = json.loads(path.read_text(encoding="utf-8"))
    plan = review_approved(root, raw)
    latest = None
    history = _review_history(root)
    for docs in history.values():
        if docs:
            date = docs[-1]["查询日"]
            latest = date if latest is None or date > latest else latest

    raw["加入日"] = plan["加入日"]
    raw["加入日说明"] = plan["加入日说明"]
    raw["预警移除规则"] = list(PRUNE_RULES)
    raw["降温观察"] = plan["降温观察"]

    removed_now = []
    approved = _approved_map(raw)
    history_rows = [item for item in (raw.get("自动移除") or []) if isinstance(item, dict)]
    for row in plan["将移除"]:
        slug, name = row["板块"], row["小区"]
        names = approved.get(slug) or []
        if name not in names:
            continue
        approved[slug] = [item for item in names if item != name]
        record = {
            "小区": name,
            "板块": slug,
            "移除日": latest or row["最近查询日"],
            "原因": REMOVAL_REASON,
            "级别序列": row["级别序列"],
            "加入日": row["加入日"],
        }
        history_rows.append(record)
        removed_now.append(record)
        log(f"自动移除 {slug} {name}：{REMOVAL_REASON}；序列 {'，'.join(row['级别序列'])}")
    raw["已核小区"] = approved
    raw["自动移除"] = history_rows
    # Keep 降温观察 only for names still approved.
    still = {(slug, name) for slug, names in approved.items() for name in names}
    raw["降温观察"] = [item for item in raw["降温观察"] if (item["板块"], item["小区"]) in still]

    plan["本次移除"] = removed_now
    plan["写入"] = False
    _log_plan(plan, log)
    if dry_run:
        log("dry-run: approved.json 未写入")
        return plan
    path.write_text(_dump_approval(raw), encoding="utf-8")
    plan["写入"] = True
    log(str(path))
    return plan


def _log_plan(plan: dict, log) -> None:
    log("已核小区预警复核：")
    for row in plan.get("小区") or []:
        log(
            f"  {row['板块']} {row['小区']} 加入日 {row['加入日']} "
            f"最近 {row['最近查询日'] or '—'} {row['最近级别'] or '无'} "
            f"→ {row['动作']}"
            f"{'（宽限期）' if row['宽限期'] and row['动作'] != '宽限期' else ''}"
        )
    log(
        f"降温观察 {len(plan.get('降温观察') or [])} 个，"
        f"将移除 {len(plan.get('将移除') or [])} 个。"
    )


def _plate_labels(root: Path) -> dict[str, str]:
    labels = {}
    for slug, docs in plate_history(root).items():
        if not docs:
            continue
        labels[slug] = (docs[-1].get("板块") or slug).replace("普陀区 ", "")
    return labels


def prune_summary_block(root: Path) -> dict:
    """Read-only block for site/tiers/data.json."""
    raw = load_approval(root)
    if not raw:
        return {
            "降温观察": [],
            "自动移除": [],
            "规则": list(PRUNE_RULES),
            "加入日说明": JOIN_INFERENCE_NOTE,
        }
    plan = review_approved(root, raw)
    labels = _plate_labels(Path(root))
    stored_removed = [item for item in (raw.get("自动移除") or []) if isinstance(item, dict)]
    observe = []
    for item in plan["降温观察"]:
        slug = item.get("slug") or item["板块"]
        observe.append({**item, "slug": slug, "板块": labels.get(slug, slug)})
    return {
        "降温观察": observe,
        "自动移除": stored_removed,
        "规则": list(PRUNE_RULES),
        "加入日": plan["加入日"],
        "加入日说明": plan["加入日说明"],
        "复核": [
            {
                "板块": labels.get(row["板块"], row["板块"]),
                "slug": row["板块"],
                "小区": row["小区"],
                "加入日": row["加入日"],
                "动作": row["动作"],
                "宽限期": row["宽限期"],
                "降温观察": row["降温观察"],
                "最近查询日": row["最近查询日"],
                "最近级别": row["最近级别"],
                "级别序列": row["级别序列"],
            }
            for row in plan["小区"]
        ],
    }


def run_prune(root: Path, *, dry_run: bool = False, log=print) -> int:
    apply_review(root, dry_run=dry_run, log=log)
    return 0
