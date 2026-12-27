"""挂牌异动预警: early warning from 网上房地产 挂牌 counts.

Every 小区 (and address key) in a plate file is compared with its own plate.
The plate baseline is p0 = 去重近1月 ÷ (去重近1月 + 去重前2月), which equals
r0 / (r0 + 2) for r0 = 2 × 去重近1月 ÷ 去重前2月. Under that baseline the chance
that a 小区 with L + P deduped listings has at least L in the last month is an
exact binomial tail, computed with Fraction. A 小区 with no listings in the two
months before (P = 0) is kept as 冷启动 instead of being dropped.

Nothing here touches 档位, fangdi.json or approved.json. Per-listing rows are
archived only on the local machine (~/.huchai/listings-rows), never in the repo;
plate files only carry the per-小区 counts derived from them.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction
from math import comb
from pathlib import Path
from statistics import median

from huchai.listings import LISTINGS_DIR

RULES_VERSION = "2026-12-20"

STRONG_MIN = 4
WEAK_MIN = 3
STRONG_Q = Fraction(5, 100)
WEAK_Q = Fraction(15, 100)
OLD_MAX_FLOORS = 7
OLD_MAX_AREA = Decimal(70)
DUP_RATIO = 2
LEGACY_MIN = 5
LEGACY_RATIO = Fraction(3, 2)
NEW_MIN = 3
NEW_Q = Fraction(5, 100)
REMOVED_MIN = 3
REMOVED_SHARE = Fraction(1, 2)
NEW_MAX_GAP = 90
REMOVED_MAX_GAP = 60
FALLBACK_MISSES = 3
DROP_DAYS = 56
LEVELS = (None, "弱", "强")

DEFAULT_ROWS_DIR = Path.home() / ".huchai" / "listings-rows"
ROW_FIELDS = ("窗口", "小区", "坐落", "房型", "朝向", "总楼层", "面积", "键")

_PLATE_FILE = re.compile(r"^(?P<slug>[a-z]+)-(?P<date>\d{4}-\d{2}-\d{2})\.json$")
_ARCHIVE_FILE = re.compile(r"^(?P<slug>[a-z]+)-(?P<date>\d{4}-\d{2}-\d{2})\.tsv$")
_SERIES = re.compile(r"^(.{2,6}?)[一二三四五六七八九十]+村$")
_ROAD_OF_KEY = re.compile(r"^(.+?(?:路|街|大道|公路))\d")
_ROAD_OF_ADDRESS = re.compile(r"^((?:(?![路街弄号巷道])[\u4e00-\u9fff]){1,12}?(?:路|街|大道|公路))")

ALERT_RULES = (
    "板块基线 p0 = 去重近1月 ÷（去重近1月 + 去重前2月），即 r0 ÷（r0 + 2），r0 = 2 × 去重近1月 ÷ 去重前2月。",
    "偶然概率 q = P(X ≥ L)，X ~ 二项分布(L + P, p0)，L、P 是小区去重后的近 1 个月和前 2 个月套数。前 2 个月为 0 时 q = p0^L。用精确分数计算，页面上的百分数只供阅读。",
    "强：L ≥ 4 且 q ≤ 5%；前 2 个月为 0 且 L ≥ 4 也记强。弱：L ≥ 3 且 q ≤ 15%；前 2 个月为 0 且 L = 3 也记弱。",
    "画像用房源的总楼层和面积中位数：中位总楼层 ≤ 7 且中位面积 ≤ 70㎡ 记老公房。画像已知且不是老公房的降一级，单栋路号键再降一级。画像未知不降级。",
    "未去重 ÷ 去重 > 2 标「重复挂牌多」；路弄、路号键标「地址推定」；旧规则（近 1 月 ≥ 5 且倍数 ≥ 1.5）只作「原热度」对照标签。",
    "片区：同名序列（宜川一村、宜川三村…）或同一路名的地址键合成片区，门牌被遮挡的未归入行按路名只进片区，不进任何小区。片区合计达到弱，或片区里至少 2 个小区各自达到弱，就记片区联动。",
    "已公告移除（approved.json）或标成已公告拆迁的小区不进预警。预警不改档位。批准进已核小区仍由人工完成；已核小区可按预警消退规则自动移除。",
    "需要本机逐套存档：本次新出现的去重房源 ≥ 3 套，且相对板块新挂占比的偶然概率 ≤ 5%，记「新挂集中」（至少为弱）。上次近 1 个月的房源这次消失 ≥ 3 套且占一半以上，标「异动待核」，不升级。",
    "正式快照：连续触发满 7 天，弱升为强（持续）。最后触发后每隔至少 7 天计一次未触发，连续 3 次记回落；距最后一次触发超过 8 周移出。",
)


def plate_p0(dedup_last: int, dedup_prev: int) -> Fraction | None:
    if dedup_prev <= 0 or dedup_last < 0:
        return None
    return Fraction(dedup_last, dedup_last + dedup_prev)


def binomial_tail(n: int, k: int, p: Fraction) -> Fraction:
    """Exact P(X >= k) for X ~ Bin(n, p)."""
    if k <= 0:
        return Fraction(1)
    if k > n:
        return Fraction(0)
    q = 1 - p
    return sum((comb(n, i) * p**i * q ** (n - i) for i in range(k, n + 1)), Fraction(0))


def chance(last: int, previous: int, p0: Fraction) -> Fraction:
    return binomial_tail(last + previous, last, p0)


def base_level(last: int, previous: int, q: Fraction) -> str | None:
    if previous == 0:
        if last >= STRONG_MIN:
            return "强"
        if last == WEAK_MIN:
            return "弱"
        return None
    if last >= STRONG_MIN and q <= STRONG_Q:
        return "强"
    if last >= WEAK_MIN and q <= WEAK_Q:
        return "弱"
    return None


def demote(level: str | None, steps: int) -> str | None:
    return LEVELS[max(0, LEVELS.index(level) - steps)]


def raise_to(level: str | None, floor: str) -> str:
    return floor if LEVELS.index(level) < LEVELS.index(floor) else level


def legacy_hot(last: int, previous: int) -> bool:
    return previous > 0 and last >= LEGACY_MIN and Fraction(2 * last, previous) >= LEGACY_RATIO


def pct_text(value: Fraction) -> str:
    dec = Decimal(value.numerator) / Decimal(value.denominator) * 100
    return str(dec.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)) + "%"


def two_places(value: Fraction) -> str:
    dec = Decimal(value.numerator) / Decimal(value.denominator)
    return str(dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def relative_ratio(last: int, previous: int, dedup_last: int, dedup_prev: int) -> Fraction | None:
    """(2L / P) ÷ r0. None for 冷启动 or an empty plate month."""
    if previous <= 0 or dedup_last <= 0 or dedup_prev <= 0:
        return None
    return Fraction(last * dedup_prev, previous * dedup_last)


def series_area(name: str) -> str | None:
    match = _SERIES.match(name)
    return f"{match.group(1)}片" if match else None


def road_of_key(name: str) -> str | None:
    match = _ROAD_OF_KEY.match(name)
    return match.group(1) if match else None


def road_of_address(address: str) -> str | None:
    match = _ROAD_OF_ADDRESS.match(re.sub(r"\s+", "", address or ""))
    return match.group(1) if match else None


def area_of(name: str, kind: str) -> str | None:
    if kind in {"路弄", "路号"}:
        road = road_of_key(name)
        return f"{road}沿线" if road else None
    return series_area(name)


def _number(value):
    if isinstance(value, Decimal):
        rounded = value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        return str(rounded.to_integral()) if rounded == rounded.to_integral() else str(rounded)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def judge_profile(profile: dict | None) -> str:
    if not profile:
        return "未知"
    floors = profile.get("总楼层中位数")
    area = profile.get("面积中位数")
    if floors is None or area is None:
        return "未知"
    try:
        area_value = Decimal(str(area))
    except InvalidOperation:
        return "未知"
    return "老公房" if floors <= OLD_MAX_FLOORS and area_value <= OLD_MAX_AREA else "非老公房"


# --- enrichment at crawl time --------------------------------------------------


def enrich_document(document: dict, last_rows: list, prev_rows: list) -> dict:
    """Add 冷启动, 画像 and 未归入.路段 to a freshly built plate document."""
    from huchai.listings_crawl import dedup_key, key_kind, normalize_area, normalize_floors

    groups: dict[str | None, dict] = {}
    for window, rows in (("last", last_rows), ("prev", prev_rows)):
        for row in rows:
            bucket = groups.setdefault(row.community, {"last": {}, "prev": {}, "raw_last": 0, "raw_prev": 0})
            bucket[window].setdefault(dedup_key(row), row)
            bucket["raw_" + window] += 1

    cold = []
    profiles = {}
    for name in sorted(key for key in groups if key):
        bucket = groups[name]
        if bucket["last"] and not bucket["prev"]:
            cold.append(
                {
                    "小区": name,
                    "键类型": key_kind(name),
                    "近1个月": len(bucket["last"]),
                    "前2个月": 0,
                    "未去重近1个月": bucket["raw_last"],
                    "未去重前2个月": 0,
                }
            )
        unique = {**bucket["prev"], **bucket["last"]}
        floors = []
        areas = []
        for row in unique.values():
            text = normalize_floors(row.floors)
            if text.isdigit():
                floors.append(int(text))
            try:
                areas.append(Decimal(normalize_area(row.area)))
            except InvalidOperation:
                pass
        profiles[name] = {
            "总楼层中位数": _number(median(floors)) if floors else None,
            "面积中位数": _number(median(areas)) if areas else None,
            "套数": len(unique),
        }

    roads: dict[str, dict] = {}
    unassigned = groups.get(None) or {"last": {}, "prev": {}}
    for window in ("last", "prev"):
        for key, row in unassigned[window].items():
            road = road_of_address(row.address)
            if not road:
                continue
            entry = roads.setdefault(road, {"last": set(), "prev": set(), "raw_last": 0, "raw_prev": 0})
            entry[window].add(key)
    for window, rows in (("last", last_rows), ("prev", prev_rows)):
        for row in rows:
            if row.community is None and (road := road_of_address(row.address)):
                roads[road]["raw_" + window] += 1

    document["冷启动"] = cold
    document["画像"] = profiles
    block = document.setdefault("未归入", {})
    block["路段"] = [
        {
            "路段": road,
            "近1个月": len(entry["last"]),
            "前2个月": len(entry["prev"]),
            "未去重近1个月": entry["raw_last"],
            "未去重前2个月": entry["raw_prev"],
        }
        for road, entry in sorted(roads.items())
    ]
    return document


# --- local per-listing archive ------------------------------------------------


def guard_rows_dir(rows_dir: Path, root: Path) -> Path:
    """The archive stays outside the repository."""
    resolved = Path(rows_dir).expanduser().resolve()
    repo = Path(root).resolve()
    if resolved == repo or repo in resolved.parents:
        raise ValueError(f"逐套存档目录 {resolved} 在仓库里。逐套房源只存本机，请换到仓库外，例如 ~/.huchai/listings-rows")
    return resolved


def archive_path(rows_dir: Path, slug: str, query_date: str) -> Path:
    return Path(rows_dir) / f"{slug}-{query_date}.tsv"


def _clean(value: str) -> str:
    return re.sub(r"[\t\r\n]+", " ", value or "")


def archive_records(last_rows: list, prev_rows: list) -> list[dict]:
    from huchai.listings_crawl import dedup_key

    records = []
    for window, rows in (("近1个月", last_rows), ("前2个月", prev_rows)):
        for row in rows:
            records.append(
                {
                    "窗口": window,
                    "小区": row.community or "",
                    "坐落": _clean(row.address),
                    "房型": _clean(row.layout),
                    "朝向": _clean(row.orientation),
                    "总楼层": _clean(row.floors),
                    "面积": _clean(row.area),
                    "键": _clean("|".join(dedup_key(row))),
                }
            )
    return records


def write_row_archive(rows_dir: Path, slug: str, query_date: str, last_rows: list, prev_rows: list) -> Path:
    directory = Path(rows_dir)
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["\t".join(ROW_FIELDS)]
    for record in archive_records(last_rows, prev_rows):
        lines.append("\t".join(record[field] for field in ROW_FIELDS))
    path = archive_path(directory, slug, query_date)
    temp = path.with_suffix(".tsv.tmp")
    temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temp.replace(path)
    return path


def read_row_archive(path: Path) -> list[dict]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    if not lines or tuple(lines[0].split("\t")) != ROW_FIELDS:
        raise ValueError(f"{path} 不是逐套存档（表头不对）")
    records = []
    for line in lines[1:]:
        if not line:
            continue
        cells = line.split("\t")
        if len(cells) != len(ROW_FIELDS):
            raise ValueError(f"{path} 有一行列数不对")
        records.append(dict(zip(ROW_FIELDS, cells)))
    return records


def previous_archive(rows_dir: Path, slug: str, query_date: str, *, snapshot_dir: Path | None = None) -> tuple[str, Path] | None:
    directory = Path(rows_dir)
    if not directory.is_dir():
        return None
    found = None
    for path in directory.iterdir():
        match = _ARCHIVE_FILE.match(path.name)
        if not match or match["slug"] != slug or match["date"] >= query_date or not path.is_file():
            continue
        # Older trial TSVs shared the formal directory. Check their JSON marker.
        if snapshot_dir is not None:
            snapshot = snapshot_dir / path.with_suffix(".json").name
            if snapshot.is_file() and json.loads(snapshot.read_text(encoding="utf-8")).get("daily_trial"):
                continue
        if found is None or match["date"] > found[0]:
            found = (match["date"], path)
    return found


def diff_archives(previous: list[dict], current: list[dict], previous_date: str, current_date: str) -> dict | None:
    gap = (dt.date.fromisoformat(current_date) - dt.date.fromisoformat(previous_date)).days
    if gap <= 0:
        return None
    current_all = {row["键"]: row["小区"] for row in current}
    previous_all = {row["键"]: row["小区"] for row in previous}
    previous_recent = {row["键"]: row["小区"] for row in previous if row["窗口"] == "近1个月"}
    can_new = gap <= NEW_MAX_GAP
    can_removed = gap <= REMOVED_MAX_GAP
    new = {key: name for key, name in current_all.items() if key not in previous_all} if can_new else {}
    removed = {key: name for key, name in previous_recent.items() if key not in current_all} if can_removed else {}

    per: dict[str, dict] = {}

    def bump(name: str, field: str) -> None:
        if name:
            per.setdefault(name, {"新挂": 0, "当前": 0, "撤牌": 0, "上期近1月": 0})[field] += 1

    for name in new.values():
        bump(name, "新挂")
    for name in removed.values():
        bump(name, "撤牌")
    for name in list(per):
        per[name]["当前"] = sum(1 for value in current_all.values() if value == name)
        per[name]["上期近1月"] = sum(1 for value in previous_recent.values() if value == name)

    notes = [f"与本机 {previous_date} 的逐套存档比较，间隔 {gap} 天。"]
    if not can_new:
        notes.append(f"间隔超过 {NEW_MAX_GAP} 天，3 个月窗口接不上，不算新挂。")
    if not can_removed:
        notes.append(f"间隔超过 {REMOVED_MAX_GAP} 天，上次近 1 个月的房源可能已经滑出 3 个月窗口，不算撤牌。")
    return {
        "上次查询日": previous_date,
        "间隔天数": gap,
        "新挂可算": can_new,
        "撤牌可算": can_removed,
        "板块新挂": len(new) if can_new else None,
        "板块当前": len(current_all),
        "板块撤牌": len(removed) if can_removed else None,
        "板块上期近1月": len(previous_recent),
        "小区": {name: per[name] for name in sorted(per)},
        "说明": "".join(notes),
    }


def attach_history(
    document: dict,
    rows_dir: Path | None,
    slug: str,
    query_date: str,
    last_rows: list,
    prev_rows: list,
    log=None,
    snapshot_dir: Path | None = None,
) -> dict:
    """Add 跨快照 from the newest earlier local archive. No archive: unchanged."""
    if rows_dir is None:
        return document
    found = previous_archive(rows_dir, slug, query_date, snapshot_dir=snapshot_dir)
    if found is None:
        return document
    previous_date, path = found
    try:
        previous = read_row_archive(path)
    except (OSError, ValueError) as exc:
        if log:
            log(f"本机逐套存档 {path} 读不了（{exc}），这次不做跨快照比较。")
        return document
    diff = diff_archives(previous, archive_records(last_rows, prev_rows), previous_date, query_date)
    if diff is not None:
        document["跨快照"] = diff
    return document


# --- alerts ---------------------------------------------------------------------


def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def plate_history(root: Path) -> dict[str, list[dict]]:
    directory = Path(root).resolve() / LISTINGS_DIR
    history: dict[str, list[dict]] = {}
    if not directory.is_dir():
        return history
    for path in sorted(directory.iterdir()):
        match = _PLATE_FILE.match(path.name)
        if not match or not path.is_file():
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("daily_trial"):
            continue
        doc.setdefault("查询日", match["date"])
        history.setdefault(match["slug"], []).append(doc)
    for docs in history.values():
        docs.sort(key=lambda item: item["查询日"])
    return history


def _approval(root: Path) -> tuple[dict[str, set], dict[str, set]]:
    path = Path(root).resolve() / LISTINGS_DIR / "approved.json"
    if not path.is_file():
        return {}, {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    approved = {slug: set(names) for slug, names in (raw.get("已核小区") or {}).items() if isinstance(names, list)}
    announced: dict[str, set] = {}
    for item in raw.get("已公告移除") or []:
        if isinstance(item, dict) and item.get("板块") and item.get("小区"):
            announced.setdefault(item["板块"], set()).add(item["小区"])
    return approved, announced


def _key_kind(name: str) -> str:
    if re.search(r"(?:路|街|大道|公路)\d+(?:-\d+)?弄$", name):
        return "路弄"
    if re.search(r"(?:路|街|大道|公路)\d+(?:-\d+)?号$", name):
        return "路号"
    return "名称"


def _source_rows(doc: dict) -> list[dict]:
    rows = []
    for row in doc.get("小区") or []:
        rows.append({**row, "键类型": row.get("键类型") or "名称", "_已核": True})
    for key in ("候选", "其他小区", "冷启动"):
        for row in doc.get(key) or []:
            rows.append(dict(row))
    return rows


def evaluate_snapshot(doc: dict, approved: set, announced: set) -> dict:
    """Single-snapshot metrics per 小区 (plus 新挂/撤牌 when the plate file has 跨快照)."""
    board = doc.get("板块层") or {}
    d1, d2 = _int(board.get("去重近1个月")), _int(board.get("去重前2个月"))
    p0 = plate_p0(d1, d2)
    profiles = doc.get("画像") or {}
    cross = doc.get("跨快照") or {}
    cross_rows = cross.get("小区") or {}
    new_share = None
    if cross.get("新挂可算") and _int(cross.get("板块当前")):
        share = Fraction(_int(cross.get("板块新挂")), _int(cross.get("板块当前")))
        if 0 < share < 1:
            new_share = share
    result: dict[str, dict] = {}
    if p0 is None:
        return result
    rows = _source_rows(doc)
    present = {(row.get("小区") or "").strip() for row in rows}
    for name in sorted(cross_rows):
        if name not in present:
            rows.append({"小区": name, "近1个月": 0, "前2个月": 0, "键类型": _key_kind(name)})
    for raw in rows:
        name = (raw.get("小区") or "").strip()
        if not name or name in result:
            continue
        if raw.get("状态") == "已公告拆迁" or name in announced:
            continue
        last, previous = _int(raw.get("近1个月")), _int(raw.get("前2个月"))
        raw_last, raw_prev = _int(raw.get("未去重近1个月")), _int(raw.get("未去重前2个月"))
        kind = raw.get("键类型") or "名称"
        q = chance(last, previous, p0)
        original = base_level(last, previous, q)
        profile = profiles.get(name)
        verdict = judge_profile(profile)
        reasons = []
        steps = 0
        if verdict == "非老公房":
            steps += 1
            reasons.append("非老公房画像")
        if kind == "路号":
            steps += 1
            reasons.append("单栋路号")
        level = demote(original, steps) if original else None
        tags = []
        if previous == 0 and last > 0:
            tags.append("冷启动")
        if legacy_hot(last, previous):
            tags.append("原热度")
        if kind != "名称":
            tags.append("地址推定")
        if last + previous and raw_last + raw_prev > DUP_RATIO * (last + previous):
            tags.append("重复挂牌多")
        moves = cross_rows.get(name) or {}
        new_count = moves.get("新挂") if cross.get("新挂可算") else None
        removed_count = moves.get("撤牌") if cross.get("撤牌可算") else None
        if new_share is not None and _int(new_count) >= NEW_MIN:
            if binomial_tail(_int(moves.get("当前")), _int(new_count), new_share) <= NEW_Q:
                tags.append("新挂集中")
                level = raise_to(level, "弱")
        if removed_count is not None and _int(removed_count) >= REMOVED_MIN and _int(moves.get("上期近1月")):
            if Fraction(_int(removed_count), _int(moves.get("上期近1月"))) >= REMOVED_SHARE:
                tags.append("异动待核")
        rel = relative_ratio(last, previous, d1, d2)
        result[name] = {
            "小区": name,
            "键类型": kind,
            "近1个月": last,
            "前2个月": previous,
            "未去重近1个月": raw_last,
            "未去重前2个月": raw_prev,
            "倍数": two_places(Fraction(2 * last, previous)) if previous else None,
            "相对倍数": two_places(rel) if rel is not None else None,
            "偶然概率": pct_text(q),
            "_q": q,
            "原始级别": original,
            "级别": level,
            "降级原因": reasons,
            "标签": tags,
            "画像": {**(profile or {}), "判定": verdict} if profile else {"判定": verdict},
            "新挂": new_count,
            "撤牌": removed_count,
            "核验": "已核小区" if raw.get("_已核") or name in approved else "待核",
        }
    return result


def _days(earlier: str, later: str) -> int:
    return (dt.date.fromisoformat(later) - dt.date.fromisoformat(earlier)).days


def _misses(last_hit: str, observations: list[tuple[str, bool]]) -> int:
    """Count actual negative confirmations, never infer one from a gap."""
    count = 0
    for date, hit in observations:
        if not hit and _days(last_hit, date) >= 7:
            last_hit = date
            count += 1
    return count


def track(history: list[tuple[str, bool]]) -> dict:
    """Streak bookkeeping over (查询日, 触发) pairs, oldest first; the last pair is now."""
    if not history:
        return {"状态": None}
    current_date, current_hit = history[-1]
    hits = [index for index, (_date, hit) in enumerate(history) if hit]
    if not hits:
        return {"状态": None}
    if current_hit:
        start = len(history) - 1
        for earlier, later in zip(reversed(hits[:-1]), reversed(hits)):
            misses = _misses(history[earlier][0], history[earlier + 1:later])
            if misses >= FALLBACK_MISSES or _days(history[earlier][0], history[later][0]) > DROP_DAYS:
                break
            start = earlier
        streak = 0
        anchor = None
        for date, hit in history[start:]:
            if not hit:
                streak, anchor = 0, None
            elif anchor is None or _days(anchor, date) >= 7:
                streak += 1
                anchor = date
        return {
            "状态": "新出现" if _days(history[start][0], current_date) < 7 else "持续",
            "首次出现日": history[start][0],
            "连续次数": streak,
            "上次触发": streak >= 2,
        }
    last_hit = hits[-1]
    misses = _misses(history[last_hit][0], history[last_hit + 1:])
    days = _days(history[last_hit][0], current_date)
    if days > DROP_DAYS:
        status = "移出"
    elif misses >= FALLBACK_MISSES:
        status = "回落"
    else:
        status = "观察中"
    return {"状态": status, "最后触发日": history[last_hit][0], "未触发次数": misses, "距最后触发天数": days}


def _public(record: dict) -> dict:
    return {key: value for key, value in record.items() if not key.startswith("_")}


def _rank(record: dict) -> tuple:
    level = record.get("级别")
    order = {"强": 0, "弱": 1}.get(level, 2)
    return (order, record["_q"], record["板块"], record["小区"])


def _areas(doc: dict, records: dict[str, dict], p0: Fraction) -> list[dict]:
    board = doc.get("板块层") or {}
    d1, d2 = _int(board.get("去重近1个月")), _int(board.get("去重前2个月"))
    groups: dict[str, list[dict]] = {}
    for record in records.values():
        area = area_of(record["小区"], record["键类型"])
        if area:
            groups.setdefault(area, []).append(
                {
                    "名称": record["小区"],
                    "近1个月": record["近1个月"],
                    "前2个月": record["前2个月"],
                    "级别": record["级别"],
                    "遮挡": False,
                }
            )
    for entry in (doc.get("未归入") or {}).get("路段") or []:
        road = entry.get("路段")
        if not road:
            continue
        groups.setdefault(f"{road}沿线", []).append(
            {
                "名称": f"{road}（门牌遮挡）",
                "近1个月": _int(entry.get("近1个月")),
                "前2个月": _int(entry.get("前2个月")),
                "级别": None,
                "遮挡": True,
            }
        )
    areas = []
    for name in sorted(groups):
        members = groups[name]
        if len(members) < 2:
            continue
        last = sum(item["近1个月"] for item in members)
        previous = sum(item["前2个月"] for item in members)
        if last == 0:
            continue
        q = chance(last, previous, p0)
        aggregate = base_level(last, previous, q)
        fired = [item["名称"] for item in members if not item["遮挡"] and item["级别"]]
        reasons = []
        if aggregate:
            reasons.append(f"片区合计达到{aggregate}")
        if len(fired) >= 2:
            reasons.append(f"{len(fired)} 个小区各自达到弱以上：{'、'.join(fired)}")
        level = aggregate or ("弱" if len(fired) >= 2 else None)
        if not level:
            continue
        rel = relative_ratio(last, previous, d1, d2)
        areas.append(
            {
                "片区": name,
                "近1个月": last,
                "前2个月": previous,
                "相对倍数": two_places(rel) if rel is not None else None,
                "偶然概率": pct_text(q),
                "_q": q,
                "级别": level,
                "触发": reasons,
                "成员": sorted(members, key=lambda item: (item["遮挡"], -item["近1个月"], item["名称"])),
            }
        )
    return areas


def _unassigned_share(doc: dict) -> str | None:
    board = doc.get("板块层") or {}
    total = _int(board.get("近1个月"))
    block = doc.get("未归入")
    if not total or not isinstance(block, dict) or "近1个月" not in block:
        return None
    return pct_text(Fraction(_int(block.get("近1个月")), total))


def plate_label(slug: str, doc: dict) -> str:
    from .listings_crawl import PLATES_BY_SLUG

    plate = PLATES_BY_SLUG.get(slug)
    if plate:
        return f"{plate.district_name} {plate.name}"
    return doc.get("板块") or slug


def review_action(label: str) -> str:
    district, sep, _ = label.partition(" ")
    if not sep or not district.endswith("区"):
        district = "所属区"
    return f"查{district}政府网（意愿征询、旧改、成套改造、征收范围）和贝壳成交；确认后由人工写入 approved.json。"
REMOVAL_ACTION = "核对是否冻结下架、集中成交，或只是中介统一撤牌。"


def build_alert_document(root: Path) -> dict:
    history = plate_history(root)
    approved, announced = _approval(root)
    alerts: list[dict] = []
    areas: list[dict] = []
    fallback: list[dict] = []
    plates: list[dict] = []
    for slug in sorted(history):
        docs = history[slug]
        latest = docs[-1]
        evaluations = [evaluate_snapshot(doc, approved.get(slug, set()), announced.get(slug, set())) for doc in docs]
        current = evaluations[-1]
        dates = [doc["查询日"] for doc in docs]
        board = latest.get("板块层") or {}
        d1, d2 = _int(board.get("去重近1个月")), _int(board.get("去重前2个月"))
        p0 = plate_p0(d1, d2)
        plate_name = plate_label(slug, latest)
        names = sorted({name for evaluation in evaluations for name in evaluation})
        for name in names:
            series = [(date, bool((evaluation.get(name) or {}).get("级别"))) for date, evaluation in zip(dates, evaluations)]
            state = track(series)
            record = current.get(name)
            if record is None or not record["级别"]:
                if state.get("状态") in {"观察中", "回落"}:
                    fallback.append(
                        {
                            "板块": plate_name,
                            "slug": slug,
                            "小区": name,
                            "状态": state["状态"],
                            "最后触发日": state["最后触发日"],
                            "未触发次数": state["未触发次数"],
                            "距最后触发天数": state["距最后触发天数"],
                        }
                    )
            if record is None:
                continue
            if record["级别"] == "弱" and state.get("上次触发"):
                record["级别"] = "强"
                record["标签"].append("持续")
            record["状态"] = state.get("状态")
            record["首次出现日"] = state.get("首次出现日")
            record["连续次数"] = state.get("连续次数", 0)
            record["趋势"] = [
                {
                    "查询日": date,
                    "近1个月": evaluation[name]["近1个月"],
                    "前2个月": evaluation[name]["前2个月"],
                    "级别": evaluation[name]["级别"],
                }
                for date, evaluation in zip(dates, evaluations)
                if name in evaluation
            ]
        plate_areas = _areas(latest, current, p0) if p0 is not None else []
        for area in plate_areas:
            for member in area["成员"]:
                if member["名称"] in current:
                    current[member["名称"]].setdefault("片区", area["片区"])
            areas.append({"板块": plate_name, "slug": slug, "查询日": latest["查询日"], **area})
        plate_alerts = []
        for record in current.values():
            record.setdefault("片区", None)
            if record["级别"] or "异动待核" in record["标签"]:
                plate_alerts.append({"板块": plate_name, "slug": slug, "查询日": latest["查询日"], **record})
        alerts.extend(plate_alerts)
        cross = latest.get("跨快照")
        shown = sorted(
            (
                record
                for record in current.values()
                if record["近1个月"] >= WEAK_MIN or record["级别"] or {"新挂集中", "异动待核"} & set(record["标签"])
            ),
            key=lambda record: (record["_q"], record["小区"]),
        )
        plates.append(
            {
                "slug": slug,
                "板块": plate_name,
                "查询日": latest["查询日"],
                "快照数": len(docs),
                "格式": "新" if "候选" in latest else "旧（没有候选和未归入，只评已核小区）",
                "板块倍数": two_places(Fraction(2 * d1, d2)) if d2 else None,
                "基线p0": pct_text(p0) if p0 is not None else None,
                "未归入占比": _unassigned_share(latest),
                "跨快照": (
                    {"状态": "有", **{key: value for key, value in cross.items() if key != "小区"}}
                    if cross
                    else {"状态": "无本机存档", "说明": "这台机器上没有更早的逐套存档，只用单次快照的规则。"}
                ),
                "预警数": len(plate_alerts),
                "强": sum(1 for record in plate_alerts if record["级别"] == "强"),
                "小区": [_public(record) for record in shown],
                "其余小区数": len(current) - len(shown),
            }
        )
    alerts.sort(key=_rank)
    areas.sort(key=lambda item: ({"强": 0, "弱": 1}[item["级别"]], item["_q"], item["板块"], item["片区"]))
    review = []
    area_names = {(item["slug"], member["名称"]) for item in areas for member in item["成员"]}
    for record in alerts:
        if record["核验"] != "待核" or record["画像"]["判定"] == "非老公房":
            continue
        reasons = []
        if record["级别"] == "强":
            reasons.append("强")
        if (record["slug"], record["小区"]) in area_names:
            reasons.append(f"片区联动（{record['片区']}）")
        if "异动待核" in record["标签"]:
            reasons.append("集中撤牌")
        if not reasons:
            continue
        review.append(
            {
                "板块": record["板块"],
                "slug": record["slug"],
                "小区": record["小区"],
                "级别": record["级别"],
                "原因": reasons,
                "地址推定": record["键类型"] != "名称",
                "动作": REMOVAL_ACTION if reasons == ["集中撤牌"] else review_action(record["板块"]),
            }
        )
    for item in areas:
        members = [member["名称"] for member in item["成员"] if not member["遮挡"]]
        review.append(
            {
                "板块": item["板块"],
                "slug": item["slug"],
                "小区": item["片区"],
                "级别": item["级别"],
                "原因": [f"片区联动：{'；'.join(item['触发'])}"],
                "地址推定": False,
                "动作": f"逐个核对成员（{'、'.join(members)}）是否在同一个旧改或更新范围里。" + review_action(item["板块"]),
            }
        )
    fallback.sort(key=lambda item: (item["状态"] != "观察中", item["板块"], item["小区"]))
    latest_date = max((plate["查询日"] for plate in plates), default=None)
    return {
        "标题": "挂牌异动预警",
        "规则版本": RULES_VERSION,
        "说明": (
            "每个小区和自己所在板块的常态比：近 1 个月挂牌占比明显高于板块时报警。"
            "这是挂牌存量，不是成交，不改档位；批准进已核小区仍由人工完成。"
        ),
        "规则": list(ALERT_RULES),
        "摘要": {
            "最新查询日": latest_date,
            "总数": len(alerts),
            "强": sum(1 for record in alerts if record["级别"] == "强"),
            "弱": sum(1 for record in alerts if record["级别"] == "弱"),
            "异动待核": sum(1 for record in alerts if "异动待核" in record["标签"]),
            "片区": len(areas),
            "待核验": len(review),
        },
        "条目": [_public(record) for record in alerts],
        "片区": [_public(item) for item in areas],
        "待核验": review,
        "回落观察": fallback,
        "板块概览": plates,
    }


def alert_summary_line(document: dict) -> str:
    summary = document.get("摘要") or {}
    return f"本期挂牌预警 {summary.get('总数', 0)} 条（强 {summary.get('强', 0)} 条），片区 {summary.get('片区', 0)} 个，待核验 {summary.get('待核验', 0)} 条。"
