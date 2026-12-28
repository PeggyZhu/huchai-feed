"""挂牌增速 signal: still-listed counts per 小区, from 网上房地产 挂牌.

This is a second, separate evidence type from the 成交 counts in
`huchai.volume`. The numbers here are listings still on the site on the query
day — not sales, not prices — so they live in their own block instead of being
pushed into a 成交 field. Nothing here reads or writes fangdi.json. Counts come
from data/listings/*.json, either entered by hand or written by
`huchai listings --browser`. Only the approved 小区 in that file are published.
"""

from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path

LISTINGS_DIR = Path("data") / "listings"

CALIBER = "挂牌存量"

LISTING_SOURCE = "上海市网上房地产 二手房 挂牌，按区、板块和挂牌时间筛选。"

LISTING_DISCLAIMER = (
    "挂牌信号数是查询日仍挂在网上的房源，不是成交，也不是价格。"
    "已经卖掉或撤牌的广告看不到，所以前几个月偏低，增速会被放大。"
)

LISTING_RULES = (
    "1 个月结果 174 行，3 个月结果 395 行。两张表的前 174 行完全一致，顺序也相同，说明网站按挂牌时间从新到旧排列；第 175–395 行就是前两个月仍挂着的房源。",
    "同一套房可能被几家中介分别挂牌。去重键是小区分组 + 面积 + 总楼层 + 房型 + 朝向，只按这个键合并，不按小区名硬猜。",
    "倍数 = 近 1 个月套数 ÷（前 2 个月套数 ÷ 2）。用精确分数比较，不先四舍五入。",
    "只写已经核过的三个小区。没有批准的小区不进信号，哪怕算出来倍数更高。",
    "挂牌存量不等于成交。网上房地产没有分小区成交，这里不补任何成交数字，也不改档位。",
)


def ratio_of(last: int, previous: int) -> Fraction:
    """Exact 近1个月 ÷ 月均前2个月. Caller must check previous > 0."""
    if previous <= 0:
        raise ValueError("前 2 个月为 0，不做除法")
    return Fraction(2 * last, previous)


def ratio_text(last: int, previous: int) -> str:
    """Two decimals for reading only; comparisons use the fraction."""
    value = ratio_of(last, previous)
    dec = Decimal(value.numerator) / Decimal(value.denominator)
    return str(dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _row(raw: dict, index: int) -> dict:
    name = raw.get("小区")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"listings 第 {index} 行缺少小区")
    counts = {}
    for key in ("近1个月", "前2个月", "未去重近1个月", "未去重前2个月"):
        value = raw.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{name} 的 {key} 必须是非负整数")
        counts[key] = value
    if counts["前2个月"] == 0:
        raise ValueError(f"{name} 的前 2 个月为 0，倍数无法计算，不写信号")
    computed = ratio_text(counts["近1个月"], counts["前2个月"])
    published = raw.get("倍数")
    if published is not None and published != computed:
        raise ValueError(f"{name} 的倍数 {published} 与套数算出的 {computed} 不一致")
    monthly = counts["前2个月"] / 2
    return {
        "小区": name.strip(),
        "近1个月": counts["近1个月"],
        "前2个月": counts["前2个月"],
        "月均前2个月": int(monthly) if float(monthly).is_integer() else monthly,
        "未去重近1个月": counts["未去重近1个月"],
        "未去重前2个月": counts["未去重前2个月"],
        "倍数": computed,
        "说明": raw.get("说明") or "",
    }


def load_listings(root: Path) -> dict:
    """Read the recorded 挂牌 files and use the newest query day."""
    directory = root.resolve() / LISTINGS_DIR
    if not directory.is_dir():
        raise ValueError(f"缺少 {LISTINGS_DIR.as_posix()}/")
    files = sorted(path for path in directory.glob("caoyang-*.json") if path.is_file())
    if not files:
        raise ValueError(f"{LISTINGS_DIR.as_posix()}/ 里没有挂牌文件")
    documents = [json.loads(path.read_text(encoding="utf-8")) for path in files]
    documents = [doc for doc in documents if not doc.get("daily_trial")]
    if not documents:
        raise ValueError("缺少曹杨正式挂牌快照")
    documents.sort(key=lambda item: item["查询日"])
    latest = documents[-1]
    rows = [_row(raw, index) for index, raw in enumerate(latest.get("小区") or [])]
    if not rows:
        raise ValueError("挂牌文件里没有小区")
    names = [row["小区"] for row in rows]
    if len(set(names)) != len(names):
        raise ValueError("挂牌文件里有重复的小区")
    board = latest.get("板块层") or {}
    for key in ("近1个月", "前2个月", "去重近1个月", "去重前2个月"):
        if not isinstance(board.get(key), int) or isinstance(board.get(key), bool):
            raise ValueError(f"板块层的 {key} 必须是整数")
    return {
        "查询日": latest["查询日"],
        "板块": latest.get("板块") or "",
        "来源": latest.get("来源") or "",
        "来源URL": latest.get("来源URL") or "",
        "口径": CALIBER,
        "方法": list(latest.get("方法") or []),
        "限制": list(latest.get("限制") or []),
        "板块层": board,
        "小区": rows,
    }


_PLATE_FILE = re.compile(r"^(?P<slug>[a-z]+)-(?P<date>\d{4}-\d{2}-\d{2})\.json$")


def _count(value: object, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{label} 必须是非负整数")
    return value


def load_other_plates(root: Path) -> list[dict]:
    """Newest data/listings/<slug>-<date>.json for every plate except 曹杨.

    曹杨 keeps its approved 小区 signal. Other plates carry their own approved 小区
    (data/listings/approved.json, written into the plate file's 小区) plus their
    候选 (hot 小区 waiting for a person), grouped by plate.
    """
    directory = root.resolve() / LISTINGS_DIR
    if not directory.is_dir():
        return []
    newest: dict[str, tuple[str, dict]] = {}
    for path in directory.iterdir():
        match = _PLATE_FILE.match(path.name)
        if not match or match["slug"] == "caoyang" or not path.is_file():
            continue
        slug, date = match["slug"], match["date"]
        if slug not in newest or date > newest[slug][0]:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if not doc.get("daily_trial"):
                newest[slug] = (date, doc)
    plates = []
    for slug in sorted(newest):
        date, doc = newest[slug]
        board = doc.get("板块层") or {}
        label = f"{slug} 板块层"
        counts = {key: _count(board.get(key), f"{label}的{key}") for key in ("近1个月", "前2个月", "去重近1个月", "去重前2个月")}
        counts["未去重倍数"] = ratio_text(counts["近1个月"], counts["前2个月"]) if counts["前2个月"] else None
        counts["去重倍数"] = ratio_text(counts["去重近1个月"], counts["去重前2个月"]) if counts["去重前2个月"] else None
        candidates = []
        for raw in doc.get("候选") or []:
            row = _row(raw, len(candidates))
            candidates.append(
                {**row, "状态": raw.get("状态") or "待人工确认", "键类型": raw.get("键类型") or "名称"}
            )
        approved_rows = [_row(raw, index) for index, raw in enumerate(doc.get("小区") or [])]
        unassigned = doc.get("未归入") or {}
        plates.append(
            {
                "slug": slug,
                "板块": doc.get("板块") or slug,
                "查询日": doc.get("查询日") or date,
                "来源": doc.get("来源") or "",
                "板块层": counts,
                "小区": approved_rows,
                "候选": candidates,
                "未归入": {
                    "近1个月": unassigned.get("近1个月"),
                    "前2个月": unassigned.get("前2个月"),
                },
                "限制": list(doc.get("限制") or []),
            }
        )
    return plates


def load_approval_review(root: Path) -> dict | None:
    """The 核验 record of approved.json: who was checked, against which announcement."""
    from .listings_prune import PRUNE_RULES

    path = root.resolve() / LISTINGS_DIR / "approved.json"
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    approved = raw.get("已核小区") or {}
    reviews = raw.get("核验") or []
    removed = raw.get("已公告移除") or []
    reviewed = {(item.get("板块"), item.get("小区")) for item in reviews}
    for slug, names in approved.items():
        for name in names:
            if (slug, name) not in reviewed:
                raise ValueError(f"approved.json: {slug} 的已核小区 {name} 没有核验记录")
    for item in removed:
        if not item.get("公告日") or not item.get("来源URL"):
            raise ValueError(f"approved.json: 移除的 {item.get('小区')} 缺少公告日或来源URL")
    return {
        "核验日": raw.get("核验日") or "",
        "移除规则": raw.get("移除规则") or "",
        "已核小区": approved,
        "核验": reviews,
        "已公告移除": removed,
        "加入日": raw.get("加入日") or {},
        "加入日说明": raw.get("加入日说明") or "",
        "预警移除规则": list(PRUNE_RULES),
        "降温观察": list(raw.get("降温观察") or []),
        "自动移除": list(raw.get("自动移除") or []),
    }


def build_listings_document(root: Path) -> dict:
    listings = load_listings(root)
    board = dict(listings["板块层"])
    board["未去重倍数"] = ratio_text(board["近1个月"], board["前2个月"])
    board["去重倍数"] = ratio_text(board["去重近1个月"], board["去重前2个月"])
    return {
        "查询日": listings["查询日"],
        "标题": "挂牌增速",
        "口径": CALIBER,
        "板块": listings["板块"],
        "来源": listings["来源"],
        "来源URL": listings["来源URL"],
        "说明": (
            "这里数的是查询日仍挂在网上的挂牌，用近 1 个月对比前 2 个月的月均。"
            "它和按成交套数算的量价分是两种证据：挂牌不写进成交字段，也不改档位。"
        ),
        "免责声明": LISTING_DISCLAIMER,
        "规则": list(LISTING_RULES),
        "方法": listings["方法"],
        "限制": listings["限制"],
        "板块层": board,
        "小区": listings["小区"],
        **({"其他板块": other} if (other := load_other_plates(root)) else {}),
        **({"小区核验": review} if (review := load_approval_review(root)) else {}),
    }


def _slim(row: dict) -> dict:
    return {
        "近1个月": row["近1个月"],
        "前2个月": row["前2个月"],
        "月均前2个月": row["月均前2个月"],
        "倍数": row["倍数"],
        "未去重近1个月": row["未去重近1个月"],
        "未去重前2个月": row["未去重前2个月"],
        "查询日": None,
        "说明": row["说明"],
    }


def attach_listings(document: dict, listings: dict) -> dict:
    """Add the 挂牌 block without inventing a 成交 figure.

    The 挂牌 evidence gets its own section on the page. Communities that are
    already on the page also get an inline block on their existing card, so
    a card whose 成交 状态 is 「未采集」 can still show 挂牌 evidence. Nothing
    here creates a 成交 row, promotes a new 小区 into the candidate list, or
    changes a 档位.
    """
    document["挂牌信号"] = listings
    by_name = {row["小区"]: row for row in document.get("小区") or []}
    for row in listings["小区"]:
        card = by_name.get(row["小区"])
        if card is None:
            continue
        block = _slim(row)
        block["查询日"] = listings["查询日"]
        block["来源"] = listings["来源"]
        block["来源URL"] = listings["来源URL"]
        block["口径"] = listings["口径"]
        block["限制"] = list(listings["限制"])
        card["挂牌信号"] = block
    return document


def _tags(row: dict) -> str:
    bits = list(row.get("标签") or [])
    bits.extend(f"降级：{reason}" for reason in row.get("降级原因") or [])
    return "、".join(bits) or "—"


def alert_report(alerts: dict | None) -> list[str]:
    """The 挂牌异动预警 section: the review entry that replaces the old 候选 tables."""
    if not alerts:
        return []
    summary = alerts.get("摘要") or {}
    lines = [
        "",
        "## 挂牌异动预警",
        "",
        f"规则版本 {alerts.get('规则版本')}。共 {summary.get('总数', 0)} 条（强 {summary.get('强', 0)}、弱 {summary.get('弱', 0)}、"
        f"异动待核 {summary.get('异动待核', 0)}），片区 {summary.get('片区', 0)} 个，待核验 {summary.get('待核验', 0)} 条。"
        "旧热度（近 1 个月 ≥ 5 且倍数 ≥ 1.5）只作「原热度」标签。",
        "",
    ]
    rows = alerts.get("条目") or []
    if rows:
        lines.append("| 级别 | 板块 | 小区 | 近1个月（去重） | 前2个月（去重） | 相对板块 | 偶然概率 | 画像 | 标签 | 核验 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for row in rows:
            name = row["小区"] + ("（地址推定）" if row.get("键类型") != "名称" else "")
            relative = f"{row['相对倍数']}×" if row.get("相对倍数") else "冷启动"
            lines.append(
                f"| {row.get('级别') or '异动待核'} | {row['板块']} | {name} | {row['近1个月']} | {row['前2个月']} | "
                f"{relative} | {row['偶然概率']} | {row['画像']['判定']} | {_tags(row)} | {row['核验']} |"
            )
    else:
        lines.append("本期没有达到预警的小区。")
    for area in alerts.get("片区") or []:
        members = "、".join(f"{item['名称']} {item['近1个月']}/{item['前2个月']}" for item in area["成员"])
        lines.extend(
            [
                "",
                f"片区 {area['板块']} {area['片区']}（{area['级别']}）：合计 {area['近1个月']} 对 {area['前2个月']}，"
                f"偶然概率 {area['偶然概率']}。{'；'.join(area['触发'])}。成员：{members}。",
            ]
        )
    return lines


def listing_report(document: dict) -> str:
    """Markdown for samples/m2/listing_backtest.md."""
    listings = document.get("挂牌信号") or {}
    lines = ["# 挂牌增速", ""]
    lines.append(
        f"查询日 {listings.get('查询日')}。来源：{listings.get('来源')}。"
        "这是挂牌存量，不是成交，也不改档位。数字来自 data/listings/，不抓源站。"
    )
    board = listings.get("板块层") or {}
    if board:
        lines.extend(
            [
                "",
                f"{listings.get('板块')}板块层：近 1 个月 {board['近1个月']} 条、前 2 个月 {board['前2个月']} 条，"
                f"倍数 {board['未去重倍数']}×；去重后 {board['去重近1个月']} 对 {board['去重前2个月']}，"
                f"倍数 {board['去重倍数']}×。",
            ]
        )
    lines.extend(["", "## 三个小区", ""])
    lines.append("| 小区 | 近1个月（去重） | 前2个月（去重） | 前2个月月均 | 倍数 | 未去重 近1月 / 前2月 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for row in listings.get("小区") or []:
        lines.append(
            f"| {row['小区']} | {row['近1个月']} | {row['前2个月']} | {row['月均前2个月']} | "
            f"{row['倍数']}× | {row['未去重近1个月']} / {row['未去重前2个月']} |"
        )
    for plate in listings.get("其他板块") or []:
        board = plate["板块层"]
        lines.extend(["", f"## {plate['板块']}（查询日 {plate['查询日']}）", ""])
        lines.append(
            f"板块层：近 1 个月 {board['近1个月']} 条、前 2 个月 {board['前2个月']} 条；"
            f"去重后 {board['去重近1个月']} 对 {board['去重前2个月']}，倍数 {board['去重倍数']}×。"
            f"未归入小区：近 1 个月 {plate['未归入']['近1个月']}、前 2 个月 {plate['未归入']['前2个月']}。"
        )
        if plate.get("小区"):
            lines.extend(["", "已核小区：", "", "| 已核小区 | 近1个月（去重） | 前2个月（去重） | 倍数 |", "| --- | --- | --- | --- |"])
            for row in plate["小区"]:
                lines.append(f"| {row['小区']} | {row['近1个月']} | {row['前2个月']} | {row['倍数']}× |")
    lines.extend(alert_report(document.get("挂牌预警")))
    review = listings.get("小区核验")
    if review:
        lines.extend(["", f"## 已核小区的公告核验（{review['核验日']}）", ""])
        if review.get("移除规则"):
            lines.append(review["移除规则"])
            lines.append("")
        lines.append("| 板块 | 小区 | 状态 | 公告类型 | 公告日 | 来源 | 标注 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for item in review["核验"]:
            lines.append(
                f"| {item['板块']} | {item['小区']} | {item['状态']} | {item.get('公告类型') or '未见公告'} | "
                f"{item.get('公告日') or '—'} | {item.get('来源URL') or '—'} | {item.get('标注') or ''} |"
            )
        removed = review.get("已公告移除") or []
        lines.extend(["", "已公告移除：" + ("、".join(f"{x['小区']}（{x['公告日']}）" for x in removed) if removed else "无")])
        observe = review.get("降温观察") or []
        lines.extend(["", "降温观察：" + ("、".join(f"{x['小区']}（{x['板块']}）" for x in observe) if observe else "无")])
        auto_removed = review.get("自动移除") or []
        if auto_removed:
            lines.extend(["", "自动移除："])
            for item in auto_removed:
                seq = "，".join(item.get("级别序列") or [])
                lines.append(
                    f"- {item.get('小区')}（{item.get('板块')}）移除日 {item.get('移除日')}，"
                    f"原因 {item.get('原因') or '预警消退'}。级别序列：{seq or '—'}"
                )
        else:
            lines.extend(["", "自动移除：无"])
    if listings.get("限制"):
        lines.extend(["", "## 限制", ""])
        for text in listings["限制"]:
            lines.append(f"- {text}")
    if listings.get("来源URL"):
        lines.extend(["", f"来源页：{listings['来源URL']}", ""])
    return "\n".join(lines)
