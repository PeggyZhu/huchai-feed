"""Read 普陀板块 listing rows through a real Chrome window and score 挂牌增速.

Same rule as ``huchai crawl --browser``: a normal installed Chrome, the shared
profile, and no run under CI. This module does not solve, OCR, replay, or
bypass a captcha. A blocked page either waits for a person in that window or
stops with a screenshot path.

The published signal is unchanged. fangdi lists newest first, so the first N
rows of the 3-month result must equal the 1-month rows. ``last1m`` is that
prefix and ``prev2m`` is the tail. Dedup key is 小区分组 + area + floors +
layout + orientation. ratio = last1m / (prev2m / 2). Hot means deduped
last1m >= 5 and ratio >= 1.5. Approved 小区 update in place. A newly hot
小区 is recorded as a candidate and is not added to the published list.
"""

from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from huchai.browser import (
    DEFAULT_PROFILE,
    browser_running,
    launch,
    looks_blocked,
    refuse_in_ci,
)
from huchai.cdp import CdpConnection, CdpError, page_websocket
from huchai.errors import SourceBlocked, SourceError
from huchai.listings import ratio_of, ratio_text

SHANGHAI = ZoneInfo("Asia/Shanghai")

ENTRY_URL = "https://www.fangdi.com.cn/old_house/old_house.html"
LIST_PAGE = "https://www.fangdi.com.cn/old_house/old_house_list.html"
SELECT_URL = "https://www.fangdi.com.cn/oldhouse/selectOldHouse.action"

# 普陀区
DISTRICT_PUTUO = "9999a061b2bf2968"
REGION_CAOYANG_PLATE = "614bbaf257063723"

APPROVED = ("曹杨五村", "曹杨九村", "曹杨二村")
TIME_WINDOWS = ("1个月", "3个月")
ONE_MONTH_LABELS = {"1个月", "一个月", "近1个月", "近一个月"}
THREE_MONTH_LABELS = {"3个月", "三个月", "近3个月", "近三个月"}
PAGE_KEYS = ("currentPage", "page", "pageNo", "pageIndex")

PAGE_SIZE = 10
MAX_PAGES = 400
HOT_MIN = 5
HOT_RATIO = Fraction(3, 2)
CAPTCHA_WAITING = "CAPTCHA: waiting for human in Chrome window"

_COMMUNITY = re.compile(
    r"曹杨[一二三四五六七八九]村"
    r"|[\u4e00-\u9fff]{2,12}(?:新村|小区|公寓|大楼|花园)"
    r"|[\u4e00-\u9fff]{2,10}(?:苑|园|坊)"
)
_TOTAL = re.compile(r"共\s*(\d+)\s*条")
_FLOOR_ONLY = re.compile(r"^(?:共)?(\d+)层?$")
_FLOOR_OF = re.compile(r"共(\d+)层")
_FLOOR_PAIR = re.compile(r"^\d+/(\d+)$")


class PrefixError(ValueError):
    """The 3-month rows are not the 1-month rows followed by older listings."""


@dataclass(frozen=True)
class Plate:
    id: str
    name: str
    slug: str


PUTUO_PLATES: tuple[Plate, ...] = (
    Plate("e5e5d9c5a207f8f8", "长征板块", "changzheng"),
    Plate("1a7b2438c183df14", "长寿板块", "changshou"),
    Plate("2c466ff1c1f4f80e", "光新板块", "guangxin"),
    Plate("bd50662b596ab9da", "万里板块", "wanli"),
    Plate("befbb7889ebdfaf6", "武宁板块", "wuning"),
    Plate("b9eed58a8a04bbbb", "桃浦板块", "taopu"),
    Plate("9746ed2c5bba1fe4", "真如板块", "zhenru"),
    Plate("614bbaf257063723", "曹杨板块", "caoyang"),
    Plate("0abba635c472ca8c", "长风板块", "changfeng"),
)
DISTRICT_PLATE = Plate("", "普陀区（全区）", "putuo")
_CA0 = next(plate for plate in PUTUO_PLATES if plate.id == REGION_CAOYANG_PLATE)
PLATES_BY_ID = {plate.id: plate for plate in PUTUO_PLATES}
KNOWN_REGION_IDS = set(PLATES_BY_ID)


@dataclass(frozen=True)
class ListingRow:
    address: str
    layout: str
    orientation: str
    floors: str
    area: str

    @property
    def community(self) -> str | None:
        return assign_community(self.address)

    def identity(self) -> tuple[str, str, str, str, str]:
        return (self.address, self.layout, self.orientation, self.floors, self.area)


@dataclass(frozen=True)
class QueryShape:
    """Parameter names taken from the page when it shows them.

    The district and region *values* stay the ids above. ``blockName`` is never
    set, so a 小区 called 曹杨新村 cannot become the query.
    """

    district_key: str = "district"
    region_key: str = "region"
    time_key: str = "time"
    page_key: str = "currentPage"
    # verified by site JS
    time_1m: str = "4d29bb4241910ce3"
    time_3m: str = "c3243f2018413f06"

    def time_value(self, label: str) -> str:
        if label == "1个月":
            return self.time_1m
        if label == "3个月":
            return self.time_3m
        raise ValueError(f"挂牌时间只接受 1个月 或 3个月，收到 {label!r}")


def resolve_plates(spec: str) -> list[Plate]:
    text = (spec or "").strip()
    if not text:
        text = REGION_CAOYANG_PLATE
    if text == "all":
        return list(PUTUO_PLATES)
    if text == "district":
        return [DISTRICT_PLATE]
    ids = [item.strip() for item in text.split(",") if item.strip()]
    if not ids:
        raise ValueError("plates 不能为空")
    bad = [item for item in ids if item not in PLATES_BY_ID]
    if bad:
        raise ValueError(f"未知板块 id: {bad[0]}")
    return [PLATES_BY_ID[item] for item in ids]


def _prompt(message: str) -> None:
    print(message, flush=True)


@dataclass(frozen=True)
class WaitPolicy:
    mode: str = "wait"
    timeout: float = 600
    poll: float = 2
    settle: float = 1.5
    settle_polls: int = 6
    sleep: object = time.sleep
    clock: object = time.monotonic
    prompt: object = _prompt


def require_visible_desktop() -> None:
    """A person has to be able to see the Chrome window. Never fall back to headless."""
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        raise ValueError(
            "挂牌抓取要有可见的 Chrome 窗口，当前没有显示器。"
            "请在本机桌面或云电脑的 VNC 里跑，不要用无头浏览器。"
        )


def assign_community(address: str) -> str | None:
    """Name a row only when the text itself contains a 小区.

    A road (曹杨路, 兰溪路, …) stays unassigned. 曹杨板块 is not a 小区.
    曹杨新村 is a 小区 only when those characters are in the address; it is
    never the search filter.
    """
    text = re.sub(r"\s+", "", address or "")
    if not text:
        return None
    found: list[str] = []
    for match in _COMMUNITY.finditer(text):
        name = match.group(0)
        if text[match.end() : match.end() + 1] in {"路", "街", "道"}:
            continue
        found.append(name)
    if not found:
        return None
    villages = [name for name in found if re.fullmatch(r"曹杨[一二三四五六七八九]村", name)]
    if villages:
        return villages[0]
    return max(found, key=len)


def normalize_area(value: str) -> str:
    text = value.strip().replace(",", "").replace("㎡", "").replace("平米", "").replace("平方米", "")
    text = re.sub(r"\s+", "", text)
    try:
        number = Decimal(text)
    except InvalidOperation:
        return text
    rendered = format(number, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def normalize_floors(value: str) -> str:
    raw = re.sub(r"\s+", "", value or "")
    match = _FLOOR_ONLY.fullmatch(raw)
    if match:
        return match.group(1)
    match = _FLOOR_PAIR.fullmatch(raw)
    if match:
        return match.group(1)
    match = _FLOOR_OF.search(raw)
    if match:
        return match.group(1)
    return raw


def dedup_key(row: ListingRow) -> tuple[str, str, str, str, str]:
    """小区分组 + area + floors + layout + orientation."""
    group = row.community if row.community else row.address
    return (group, normalize_area(row.area), normalize_floors(row.floors), row.layout, row.orientation)


def is_hot(last: int, previous: int) -> bool:
    """Deduped counts. Compare the exact fraction, not the two-decimal text."""
    if last < HOT_MIN or previous <= 0:
        return False
    return ratio_of(last, previous) >= HOT_RATIO


def split_by_prefix(
    one_month: list[ListingRow], three_month: list[ListingRow]
) -> tuple[list[ListingRow], list[ListingRow]]:
    """Return (last1m, prev2m). Fail if 3m does not start with 1m rows."""
    count = len(one_month)
    if len(three_month) < count:
        raise PrefixError(
            f"3 个月结果只有 {len(three_month)} 行，少于 1 个月的 {count} 行。"
            "网站可能不再把近 1 个月排在最前。不写文件。"
        )
    for index, (left, right) in enumerate(zip(one_month, three_month[:count]), start=1):
        if left.identity() != right.identity():
            raise PrefixError(
                f"3 个月结果的前 {count} 行与 1 个月结果不一致，停在第 {index} 行："
                f"1个月={left.identity()}，3个月={right.identity()}。"
                "预期网站按挂牌时间从新到旧排列。不写文件。"
            )
    return list(one_month), list(three_month[count:])


def _columns(headers: list[str]) -> dict | None:
    def first(predicate) -> int | None:
        for index, header in enumerate(headers):
            if predicate(header):
                return index
        return None

    layout = first(lambda header: "房型" in header or "户型" in header)
    orientation = first(lambda header: "朝向" in header)
    floors = first(lambda header: "总楼层" in header)
    if floors is None:
        floors = first(lambda header: "楼层" in header)
    area = first(lambda header: "面积" in header)
    locations = [
        index
        for index, header in enumerate(headers)
        if "坐落" in header or ("地址" in header and "网址" not in header)
    ]
    villages = [index for index, header in enumerate(headers) if "小区" in header]
    if None in (layout, orientation, floors, area):
        return None
    if not locations and not villages:
        return None
    return {
        "layout": layout,
        "orientation": orientation,
        "floors": floors,
        "area": area,
        "locations": locations,
        "villages": villages,
    }


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return row[index].strip()


def _address_text(row: list[str], columns: dict) -> str:
    village = ""
    for index in columns["villages"]:
        text = _cell(row, index)
        if text:
            village = text
            break
    location = ""
    for index in columns["locations"]:
        text = _cell(row, index)
        if text:
            location = text
            break
    if village and assign_community(village):
        return village
    if location:
        return location
    return village


def _row_from_cells(row: list[str], columns: dict) -> ListingRow | None:
    address = _address_text(row, columns)
    if not address:
        return None
    return ListingRow(
        address=re.sub(r"\s+", " ", address).strip(),
        layout=re.sub(r"\s+", " ", _cell(row, columns["layout"])).strip(),
        orientation=re.sub(r"\s+", " ", _cell(row, columns["orientation"])).strip(),
        floors=re.sub(r"\s+", " ", _cell(row, columns["floors"])).strip(),
        area=re.sub(r"\s+", " ", _cell(row, columns["area"])).strip(),
    )


class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._table_depth = 0
        self._rows: list[list[str]] | None = None
        self._row: list[str] | None = None
        self._parts: list[str] | None = None
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "table":
            if self._table_depth == 0:
                self._rows = []
            self._table_depth += 1
        elif tag == "tr" and self._table_depth == 1:
            self._row = []
        elif tag in {"td", "th"} and self._row is not None and self._table_depth == 1:
            self._parts = []
        elif tag == "br" and self._parts is not None:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1
            return
        if self._skip:
            return
        if tag in {"td", "th"} and self._parts is not None and self._row is not None:
            text = re.sub(r"\s+", " ", "".join(self._parts)).strip()
            self._row.append(text)
            self._parts = None
        elif tag == "tr" and self._row is not None and self._rows is not None and self._table_depth == 1:
            if any(cell.strip() for cell in self._row):
                self._rows.append(self._row)
            self._row = None
        elif tag == "table" and self._table_depth:
            self._table_depth -= 1
            if self._table_depth == 0 and self._rows is not None:
                self.tables.append(self._rows)
                self._rows = None

    def handle_data(self, data: str) -> None:
        if self._skip or self._parts is None:
            return
        self._parts.append(data)


def _rows_from_table(table: list[list[str]]) -> list[ListingRow]:
    header_at = None
    columns = None
    for index, row in enumerate(table):
        found = _columns(row)
        if found is not None:
            header_at = index
            columns = found
            break
    if header_at is None or columns is None:
        return []
    rows: list[ListingRow] = []
    for row in table[header_at + 1 :]:
        if _columns(row) is not None:
            continue
        parsed = _row_from_cells(row, columns)
        if parsed is not None:
            rows.append(parsed)
    return rows


def parse_listing_html(html: str) -> list[ListingRow]:
    parser = _TableParser()
    parser.feed(html or "")
    parser.close()
    best: list[ListingRow] = []
    for table in parser.tables:
        rows = _rows_from_table(table)
        if len(rows) > len(best):
            best = rows
    if best:
        return best
    return []


def has_listing_table_header(text: str) -> bool:
    parser = _TableParser()
    parser.feed(text or "")
    parser.close()
    for table in parser.tables:
        for row in table:
            if _columns(row) is not None:
                return True
    return False


def _as_count(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _total_in_text(text: str) -> int | None:
    match = _TOTAL.search(text or "")
    if match is None:
        return None
    return int(match.group(1))


def _rows_from_objects(items: list) -> list[ListingRow]:
    rows: list[ListingRow] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        address = ""
        for key in ("房屋坐落", "坐落", "地址", "小区", "location", "address"):
            if isinstance(item.get(key), str) and item[key].strip():
                address = item[key].strip()
                break
        if not address:
            continue

        def pick(*keys: str) -> str:
            for key in keys:
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    return re.sub(r"\s+", " ", value).strip()
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return str(value)
            return ""

        rows.append(
            ListingRow(
                address=re.sub(r"\s+", " ", address).strip(),
                layout=pick("房型", "户型", "house_type", "layout"),
                orientation=pick("朝向", "orientation"),
                floors=pick("总楼层", "楼层", "total_floor", "floors"),
                area=pick("面积", "area"),
            )
        )
    return rows


def parse_listing_document(body: str) -> tuple[list[ListingRow], int | None]:
    """Parse one saved page or one selectOldHouse response. Returns (rows, total or None)."""
    stripped = (body or "").lstrip()
    html = body or ""
    json_total = None
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SourceError("挂牌结果不是可解析的 JSON 或 HTML") from exc
        if isinstance(data, list):
            return _rows_from_objects(data), None
        if isinstance(data, dict):
            if isinstance(data.get("rows"), list) and not (data.get("htmlView") or data.get("html")):
                for key in ("total", "totalCount", "totalRecords", "count"):
                    json_total = _as_count(data.get(key))
                    if json_total is not None:
                        break
                return _rows_from_objects(data["rows"]), json_total
            view = data.get("htmlView") or data.get("html") or ""
            html = view if isinstance(view, str) else ""
            for key in ("total", "totalCount", "totalRecords", "count"):
                json_total = _as_count(data.get(key))
                if json_total is not None:
                    break
    html_total = _total_in_text(html)
    if json_total is not None and html_total is not None and json_total != html_total:
        raise SourceError(f"总条数不一致：接口 {json_total}，页面 {html_total}。不写文件。")
    return parse_listing_html(html), json_total if json_total is not None else html_total


def parse_listing_tsv(text: str) -> list[ListingRow]:
    sample = text.lstrip("\ufeff")
    reader = csv.reader(io.StringIO(sample), delimiter="\t")
    table = [[cell.strip() for cell in row] for row in reader if any(cell.strip() for cell in row)]
    if not table or _columns(table[0]) is None:
        raise ValueError("TSV 里没有挂牌表头（需要坐落或小区、房型、朝向、楼层、面积）")
    return _rows_from_table(table)


def load_rows(path: Path) -> list[ListingRow]:
    """A fixture is the whole query, not one page of ten."""
    text = Path(path).read_text(encoding="utf-8")
    suffix = Path(path).suffix.lower()
    first = text.lstrip("\ufeff").splitlines()[0] if text.strip() else ""
    if suffix == ".tsv" or (suffix == ".txt" and "\t" in first):
        return parse_listing_tsv(text)
    rows, _total = parse_listing_document(text)
    return rows


def is_listing_blocked(status: int, body: str) -> bool:
    """True for a block/challenge page."""
    if status in (401, 403, 412, 418, 429):
        return True
    sample = (body or "")[:20000]
    lowered = sample.lower()
    if "$_ts" in sample:
        return True
    if "人机验证" in sample or "访问验证" in sample:
        return True
    if "precondition failed" in lowered or "access denied" in lowered:
        return True
    return False


def classify_response(status: int, body: str) -> str:
    """Classify one selectOldHouse response: ready / captcha / verify."""
    if is_listing_blocked(status, body):
        return "captcha"
    if status != 200:
        return "verify"
    text = body or ""
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return "verify"
        if isinstance(data, list):
            return "ready"
        if isinstance(data, dict):
            if isinstance(data.get("rows"), list):
                return "ready"
            view = data.get("htmlView") or data.get("html")
            if isinstance(view, str) and has_listing_table_header(view):
                return "ready"
            return "verify"
        return "verify"
    if has_listing_table_header(text):
        return "ready"
    return "verify"


def interpret_form(fields: list[dict] | None) -> QueryShape:
    """Read the live search form. Fall back to documented parameter names."""
    shape = QueryShape()
    if not fields:
        return shape
    month_labels: list[str] = []
    saw_one = False
    saw_three = False
    for field in fields:
        if not isinstance(field, dict):
            continue
        name = str(field.get("name") or "").strip()
        if not name:
            continue
        options = field.get("options") or []
        texts: dict[str, str] = {}
        if field.get("tag") == "input":
            value = str(field.get("value") or "")
            label = str(field.get("text") or field.get("label") or "").strip()
            options = [{"value": value, "text": label or value}]
        for option in options:
            if not isinstance(option, dict):
                continue
            value = str(option.get("value") or "")
            text = str(option.get("text") or "").strip()
            texts[value] = text
            if "个月" in text or "个月" in value:
                month_labels.append(text or value)
            if text in ONE_MONTH_LABELS or value in ONE_MONTH_LABELS:
                shape = replace(shape, time_key=name, time_1m=value or text)
                saw_one = True
            if text in THREE_MONTH_LABELS or value in THREE_MONTH_LABELS:
                shape = replace(shape, time_key=name, time_3m=value or text)
                saw_three = True
        if DISTRICT_PUTUO in texts:
            shape = replace(shape, district_key=name)
        if REGION_CAOYANG_PLATE in texts:
            label = texts[REGION_CAOYANG_PLATE]
            if label == "曹杨新村":
                raise ValueError("曹杨板块的选项名写成了小区「曹杨新村」，停止，不用这个条件。")
            shape = replace(shape, region_key=name)
        if field.get("tag") == "input" and name in PAGE_KEYS:
            shape = replace(shape, page_key=name)
    if month_labels and not (saw_one and saw_three):
        shown = "、".join(dict.fromkeys(month_labels))
        raise ValueError(f"挂牌时间选项是 {shown}，没有「1个月」和「3个月」。不改用别的区间。")
    return shape


def query_params(
    time_label: str,
    page: int,
    shape: QueryShape | None = None,
    plate: Plate | None = None,
) -> dict[str, str]:
    if time_label not in TIME_WINDOWS:
        raise ValueError(f"挂牌时间只接受 1个月 或 3个月，收到 {time_label!r}")
    if page < 1:
        raise ValueError("页码从 1 开始")
    chosen = shape or QueryShape()
    selected = plate or _CA0
    region_value = selected.id
    params = {
        chosen.district_key: DISTRICT_PUTUO,
        chosen.region_key: region_value,
        chosen.time_key: chosen.time_value(time_label),
        chosen.page_key: str(page),
    }
    if "曹杨新村" in params.values() or "blockName" in params:
        raise ValueError("查询条件不能把曹杨新村当作小区，也不能带 blockName。")
    if params[chosen.district_key] != DISTRICT_PUTUO:
        raise ValueError("区县条件必须是普陀区编号。")
    region = params[chosen.region_key]
    if region not in ("", *KNOWN_REGION_IDS):
        raise ValueError("区域条件必须是空（普陀全区）或普陀板块编号。")
    return params


def list_page_url(
    time_label: str,
    page: int,
    shape: QueryShape | None = None,
    plate: Plate | None = None,
) -> str:
    return LIST_PAGE + "?" + urlencode(query_params(time_label, page, shape, plate))


def raw_and_deduped(rows: list[ListingRow]) -> tuple[int, int]:
    return len(rows), len({dedup_key(row) for row in rows})


def _blurb(last: int, previous: int, raw_last: int, raw_previous: int) -> str:
    return (
        f"去重后近 1 个月 {last} 套，前 2 个月 {previous} 套，"
        f"倍数 {ratio_text(last, previous)}。未去重 {raw_last} / {raw_previous}。"
    )


def _record(name: str, last_rows: list[ListingRow], prev_rows: list[ListingRow]) -> dict | None:
    raw_last, last = raw_and_deduped(last_rows)
    raw_prev, prev = raw_and_deduped(prev_rows)
    if prev <= 0:
        return None
    return {
        "小区": name,
        "近1个月": last,
        "前2个月": prev,
        "未去重近1个月": raw_last,
        "未去重前2个月": raw_prev,
        "说明": _blurb(last, prev, raw_last, raw_prev),
    }


def build_signal(
    one_month: list[ListingRow],
    three_month: list[ListingRow],
    *,
    query_date: str,
    plate: Plate | None = None,
    approved: tuple[str, ...] | None = None,
) -> dict:
    """Build one data/listings file. Raises PrefixError instead of writing a bad split."""
    dt.date.fromisoformat(query_date)
    selected = plate or _CA0
    default_approved = APPROVED if selected.slug == "caoyang" else ()
    approved_list = tuple(approved) if approved is not None else default_approved

    last_rows, prev_rows = split_by_prefix(one_month, three_month)
    raw_last, dedup_last = raw_and_deduped(last_rows)
    raw_prev, dedup_prev = raw_and_deduped(prev_rows)
    if raw_prev <= 0:
        raise ValueError("前 2 个月板块行数为 0，倍数无法计算，不写文件。")

    def grouped(rows: list[ListingRow]) -> dict[str | None, list[ListingRow]]:
        buckets: dict[str | None, list[ListingRow]] = {}
        for row in rows:
            buckets.setdefault(row.community, []).append(row)
        return buckets

    last_groups = grouped(last_rows)
    prev_groups = grouped(prev_rows)
    names = sorted(name for name in (set(last_groups) | set(prev_groups)) if name)
    approved_set = set(approved_list)

    published: list[dict] = []
    candidates: list[dict] = []
    others: list[dict] = []
    skipped: list[str] = []
    for name in names:
        record = _record(name, last_groups.get(name, []), prev_groups.get(name, []))
        if record is None:
            skipped.append(name)
            continue
        if name in approved_set:
            continue
        hot = is_hot(record["近1个月"], record["前2个月"])
        extra = {
            **record,
            "倍数": ratio_text(record["近1个月"], record["前2个月"]),
            "状态": "待人工确认" if hot else "未达热度",
        }
        if hot:
            candidates.append(extra)
        else:
            others.append(extra)

    for name in approved_list:
        record = _record(name, last_groups.get(name, []), prev_groups.get(name, []))
        if record is None:
            if name not in skipped:
                skipped.append(name)
            continue
        published.append(record)

    candidates.sort(key=lambda row: (-ratio_of(row["近1个月"], row["前2个月"]), row["小区"]))
    others.sort(key=lambda row: row["小区"])

    unassigned_last = last_groups.get(None, [])
    unassigned_prev = prev_groups.get(None, [])
    raw_u_last, dedup_u_last = raw_and_deduped(unassigned_last)
    raw_u_prev, dedup_u_prev = raw_and_deduped(unassigned_prev)
    unassigned_total = raw_u_last + raw_u_prev
    addresses = sorted({row.address for row in unassigned_last + unassigned_prev})

    limits = [
        "这是查询日仍挂着的挂牌存量，不是成交。已经卖掉或撤牌的广告看不到，前两个月因此偏低，增速会被放大。",
        f"{unassigned_total} 条 3 个月窗口内的板块挂牌只写了路名或没有识别出小区，没有归入任何小区，也没有硬归。",
        "网上房地产没有分小区成交。这里不补成交数字，也不改动全市网签快照 fangdi.json。",
        f"查询用的是普陀区和{selected.name}编号，不是把曹杨新村当作小区名称去搜。",
    ]
    if selected.slug == "caoyang":
        limits.insert(
            2,
            "曹杨新村公告日是 2026-08-26，正好压在 3 个月窗口的边上。这里看到的是公告之后挂牌是否加速，不是公告前后的成交对比。",
        )
    if skipped:
        limits.append(
            "、".join(skipped)
            + " 这次没有可算的前 2 个月去重套数（没有数到，或前 2 个月为 0）。不写入小区信号，也不编倍数。"
        )

    three_count = len(three_month)
    title = "曹杨板块挂牌增速" if selected.slug == "caoyang" else f"{selected.name}挂牌增速"
    source_line = f"上海市网上房地产 二手房 挂牌（{selected.name}，按挂牌时间筛选）"

    return {
        "标题": title,
        "口径": "挂牌存量",
        "查询日": query_date,
        "板块": f"普陀区 {selected.name}",
        "来源": source_line,
        "来源URL": ENTRY_URL,
        "方法": [
            (
                f"查询日 {query_date}（Asia/Shanghai），普陀区 / {selected.name} / 挂牌时间筛选。"
                f"1 个月结果 {raw_last} 行，3 个月结果 {three_count} 行。"
            ),
            (
                f"3 个月结果的前 {raw_last} 行与 1 个月结果完全一致，顺序也相同，"
                f"说明网站按挂牌时间从新到旧排列。第 {raw_last + 1}–{three_count} 行即前两个月仍挂着的房源。"
            ),
            "去重键：小区分组 + 面积 + 总楼层 + 房型 + 朝向。同一套房被多家中介挂牌时只算一套。未归入小区的行用原始坐落作为分组，避免把不同路名并成一套。",
            "倍数 = 近 1 个月套数 ÷（前 2 个月套数 ÷ 2），用精确分数算，页面上的小数只供阅读。",
            "热度：去重后近 1 个月 ≥ 5 且倍数 ≥ 1.5。已核过的小区更新数字；新达到热度的小区只写入「候选」，不自动进入对外的小区信号。",
        ],
        "板块层": {
            "近1个月": raw_last,
            "前2个月": raw_prev,
            "去重近1个月": dedup_last,
            "去重前2个月": dedup_prev,
        },
        "小区": published,
        "候选": candidates,
        "其他小区": others,
        "未归入": {
            "近1个月": raw_u_last,
            "前2个月": raw_u_prev,
            "去重近1个月": dedup_u_last,
            "去重前2个月": dedup_u_prev,
            "坐落": addresses,
            "说明": "这些行只有路名或无法识别的坐落，没有归入小区。",
        },
        "限制": limits,
    }


def format_summary(document: dict) -> str:
    board = document["板块层"]
    lines = [
        (
            f"1个月 {board['近1个月']} 行，3个月 {board['近1个月'] + board['前2个月']} 行，前缀已核对。"
        ),
        (
            f"板块 近1个月 {board['近1个月']}（去重 {board['去重近1个月']}），"
            f"前2个月 {board['前2个月']}（去重 {board['去重前2个月']}）"
        ),
    ]
    for row in document["小区"]:
        lines.append(
            f"小区 {row['小区']} 去重 {row['近1个月']}/{row['前2个月']} "
            f"未去重 {row['未去重近1个月']}/{row['未去重前2个月']}"
        )
    for row in document.get("候选") or []:
        lines.append(
            f"候选 {row['小区']} 去重 {row['近1个月']}/{row['前2个月']} "
            f"倍数 {row['倍数']} 待人工确认"
        )
    for row in document.get("其他小区") or []:
        lines.append(
            f"其他 {row['小区']} 去重 {row['近1个月']}/{row['前2个月']} {row['状态']}"
        )
    missed = document["未归入"]
    lines.append(f"未归入 近1个月 {missed['近1个月']} 前2个月 {missed['前2个月']}")
    return "\n".join(lines)


def _entry_has_search_form(html: str) -> bool:
    text = html or ""
    if "房源查询" not in text:
        return False
    if "check_input" not in text:
        return False
    if "imgVerify" not in text:
        return False
    return "验证码" in text


def classify_document(url: str, html: str) -> str:
    """'ready', 'pending', or 'captcha' for the visible tab."""
    if not url or url.startswith("about:"):
        return "pending"
    blocked = looks_blocked({"challenge": "$_ts" in (html or ""), "snippet": (html or "")[:800]})
    if blocked or is_listing_blocked(200, html or ""):
        return "captcha"
    if "fangdi.com.cn" not in url:
        return "pending"
    if _entry_has_search_form(html or ""):
        return "ready"
    if "二手房" in (html or "") or "房源" in (html or ""):
        return "ready"
    return "pending"


def wait_until_ready(classify, policy: WaitPolicy, on_captcha, on_fail) -> None:
    """Poll until classify() is 'ready'."""
    if policy.mode not in {"wait", "exit"}:
        raise ValueError("captcha 只能是 wait 或 exit")
    for _ in range(policy.settle_polls):
        if classify() == "ready":
            return
        policy.sleep(policy.settle)
    started = policy.clock()
    announced = False
    while True:
        kind = classify()
        if kind == "ready":
            return
        if policy.mode == "exit" or policy.clock() - started >= policy.timeout:
            path = on_fail()
            raise SourceBlocked(
                "遇到人机验证、412 或拦截页，已停止。爬虫不会识别、绕过或自动完成验证码。\n"
                f"截图：{path}\n"
                "浏览器窗口留着。在窗口里过完验证后，重跑同一条命令。"
            )
        if not announced:
            policy.prompt(CAPTCHA_WAITING)
            policy.prompt("请在已经打开的 Chrome 窗口里完成验证，完成后这里会继续。")
            on_captcha()
            announced = True
        policy.sleep(policy.poll)


def fetch_clear(source, time_label: str, page: int, policy: WaitPolicy) -> str:
    """POST one result page. On a block/verify gate, wait or stop."""
    slot: dict[str, object] = {"body": "", "kind": "verify"}

    def classify() -> str:
        try:
            status, body = source.fetch(time_label, page)
        except CdpError:
            slot["kind"] = "captcha"
            return "captcha"
        slot["body"] = body
        kind = classify_response(status, body)
        slot["kind"] = kind
        return kind

    def on_gate() -> None:
        if slot.get("kind") == "verify":
            handler = getattr(source, "request_human_query", None)
            if callable(handler):
                handler(time_label)
                waiter = getattr(source, "wait_human_submitted", None)
                if callable(waiter):
                    waiter(policy)
                return
        source.reveal(time_label, page)

    wait_until_ready(
        classify,
        replace(policy, settle=0, settle_polls=0),
        on_captcha=on_gate,
        on_fail=source.screenshot,
    )
    body = slot["body"]
    if not isinstance(body, str):
        raise SourceError("挂牌结果为空")
    return body


def collect_query(
    source,
    time_label: str,
    policy: WaitPolicy,
    *,
    page_interval: float = 0.5,
    log=print,
) -> list[ListingRow]:
    """Read every page. Stop at a short page or at the stated total."""
    rows: list[ListingRow] = []
    previous: list[tuple] | None = None
    total: int | None = None
    for page in range(1, MAX_PAGES + 1):
        if page > 1 and page_interval:
            policy.sleep(page_interval)
        body = fetch_clear(source, time_label, page, policy)
        batch, page_total = parse_listing_document(body)
        if page_total is not None:
            if total is None:
                total = page_total
            elif page_total != total:
                raise SourceError(f"{time_label} 总条数从 {total} 变成 {page_total}，停止且不写文件。")
        identities = [row.identity() for row in batch]
        if previous is not None and identities == previous and identities:
            raise SourceError(f"{time_label} 第 {page} 页与上一页相同，翻页没有前进。不写文件。")
        previous = identities
        if not batch:
            if total not in (None, len(rows)):
                raise SourceError(
                    f"{time_label} 第 {page} 页是空的，但总条数是 {total}，已收集 {len(rows)}。不写文件。"
                )
            break
        rows.extend(batch)
        log(f"{time_label} 第 {page} 页 {len(batch)} 行")
        if total is not None and len(rows) > total:
            raise SourceError(
                f"{time_label} 已收集 {len(rows)} 行，超过页面说的 {total} 条。不写文件。"
            )
        if total is not None and len(rows) == total:
            break
        if len(batch) < PAGE_SIZE:
            if total is not None and len(rows) != total:
                raise SourceError(
                    f"{time_label} 页面显示共 {total} 条，实际收集 {len(rows)} 条。不写文件。"
                )
            break
    else:
        raise SourceError(f"{time_label} 翻过 {MAX_PAGES} 页仍未收齐，不写文件。")
    if total is not None and len(rows) != total:
        raise SourceError(f"{time_label} 页面显示共 {total} 条，实际收集 {len(rows)} 条。不写文件。")
    return rows


_DOC_JS = """(() => {
  const html = document.documentElement ? document.documentElement.outerHTML.slice(0, 30000) : "";
  return JSON.stringify({url: location.href, title: document.title || "", html: html});
})()"""

_FORM_JS = """(() => {
  function labelOf(el) {
    if (el.labels && el.labels.length) {
      return Array.from(el.labels).map((node) => node.innerText || "").join("");
    }
    const parent = el.closest ? el.closest("label") : null;
    if (parent) return parent.innerText || "";
    return el.getAttribute("aria-label") || "";
  }
  const fields = [];
  for (const el of document.querySelectorAll("select, input")) {
    const name = el.name || el.id || "";
    if (!name) continue;
    if (el.tagName === "SELECT") {
      fields.push({
        tag: "select",
        name: name,
        options: Array.from(el.options).map((option) => ({
          value: option.value || "",
          text: (option.text || "").trim(),
        })),
      });
    } else {
      fields.push({
        tag: "input",
        name: name,
        type: el.type || "",
        value: el.value || "",
        text: labelOf(el).trim(),
      });
    }
  }
  return JSON.stringify(fields);
})()"""


def _post_expression(params: dict[str, str]) -> str:
    form = json.dumps(params, ensure_ascii=False)
    url = json.dumps(SELECT_URL)
    return f"""(async () => {{
  const form = {form};
  const response = await fetch({url}, {{
    method: "POST",
    credentials: "include",
    headers: {{
      "Accept": "application/json, text/javascript, */*; q=0.01",
      "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
      "X-Requested-With": "XMLHttpRequest"
    }},
    body: new URLSearchParams(form).toString()
  }});
  const text = await response.text();
  const limit = 800000;
  return JSON.stringify({{
    status: response.status,
    truncated: text.length > limit,
    body: text.slice(0, limit)
  }});
}})()"""


def _prepare_query_expression(district: str, region: str, time_value: str) -> str:
    payload = json.dumps({"district": district, "region": region, "time": time_value}, ensure_ascii=False)
    return f"""(async () => {{
  const cfg = {payload};
  const district = document.querySelector("#district") || document.querySelector("select[name='district']");
  if (district) {{
    district.value = cfg.district;
    district.dispatchEvent(new Event("change", {{bubbles: true}}));
  }}
  const regionWrap = document.querySelector("#region");
  if (regionWrap) {{
    try {{
      const response = await fetch("https://www.fangdi.com.cn/oldhouse/getRegion.action", {{
        method: "POST",
        credentials: "include",
        headers: {{
          "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"
        }},
        body: new URLSearchParams({{dic: cfg.district}}).toString()
      }});
      const data = await response.json();
      const list = Array.isArray(data && data.regionList) ? data.regionList : [];
      const select = document.createElement("select");
      select.name = "region";
      const empty = document.createElement("option");
      empty.value = "";
      empty.textContent = "全部";
      select.appendChild(empty);
      for (const item of list) {{
        const op = document.createElement("option");
        op.value = item && item.id ? String(item.id) : "";
        op.textContent = item && item.region ? String(item.region) : "";
        select.appendChild(op);
      }}
      regionWrap.innerHTML = "";
      regionWrap.appendChild(select);
      if (cfg.region) {{
        select.value = cfg.region;
      }}
      select.dispatchEvent(new Event("change", {{bubbles: true}}));
    }} catch (_err) {{
    }}
  }}
  const timeSel = document.querySelector("select[name='time']");
  if (timeSel) {{
    timeSel.value = cfg.time;
    timeSel.dispatchEvent(new Event("change", {{bubbles: true}}));
  }}
  try {{
    if (window.layui && typeof window.layui.form === "function") {{
      const f = window.layui.form();
      if (f && typeof f.render === "function") {{
        f.render("select");
      }}
    }}
  }} catch (_err) {{
  }}
  const input = document.querySelector("input[name='check_input']");
  if (input && input.scrollIntoView) {{
    input.scrollIntoView({{behavior: "instant", block: "center"}});
  }}
  return true;
}})()"""


class ChromeListingSource:
    """One visible Chrome. ``start`` launches it; ``fetch`` runs inside the tab."""

    def __init__(
        self,
        *,
        port: int = 9222,
        profile: Path | None = None,
        launch_browser: bool = True,
    ) -> None:
        self.port = port
        self.profile = Path(profile) if profile is not None else DEFAULT_PROFILE
        self.launch_browser = launch_browser
        self.process = None
        self.connection: CdpConnection | None = None
        self.shape = QueryShape()
        self.leave_open = False
        self.plate: Plate = _CA0
        self.wait_policy = WaitPolicy()
        self.human_queries = 0

    def set_plate(self, plate: Plate) -> None:
        self.plate = plate

    def start(self, policy: WaitPolicy) -> None:
        self.wait_policy = policy
        if not browser_running(self.port):
            if not self.launch_browser:
                raise SourceError(
                    f"{self.port} 端口上没有调试接口。先自己启动 Chrome，或去掉 --no-launch。"
                )
            self.process = launch(self.port, self.profile, url=ENTRY_URL, headless=False)
        self.connection = CdpConnection(
            page_websocket(self.port, new_tab_url=ENTRY_URL),
            timeout=60,
        )
        self._wait_entry(policy)
        self.shape = self._read_form()

    def _evaluate(self, expression: str, *, await_promise: bool = True) -> object:
        if self.connection is None:
            raise SourceError("还没有连上浏览器")
        return self.connection.evaluate(expression, await_promise=await_promise)

    def _document(self) -> tuple[str, str]:
        try:
            raw = self._evaluate(_DOC_JS, await_promise=False)
        except CdpError:
            return "", ""
        if not isinstance(raw, str):
            return "", ""
        payload = json.loads(raw)
        return str(payload.get("url") or ""), str(payload.get("html") or "")

    def _classify_entry(self) -> str:
        url, html = self._document()
        return classify_document(url, html)

    def _wait_entry(self, policy: WaitPolicy) -> None:
        wait_until_ready(
            self._classify_entry,
            policy,
            on_captcha=lambda: None,
            on_fail=self.screenshot,
        )

    def _read_form(self) -> QueryShape:
        try:
            raw = self._evaluate(_FORM_JS, await_promise=False)
        except CdpError:
            return QueryShape()
        if not isinstance(raw, str):
            return QueryShape()
        try:
            fields = json.loads(raw)
        except json.JSONDecodeError:
            return QueryShape()
        if not isinstance(fields, list):
            return QueryShape()
        return interpret_form(fields)

    def fetch(self, time_label: str, page: int) -> tuple[int, str]:
        params = query_params(time_label, page, self.shape, self.plate)
        raw = self._evaluate(_post_expression(params))
        if not isinstance(raw, str):
            raise SourceError("页面里的挂牌请求没有返回内容")
        payload = json.loads(raw)
        if payload.get("truncated"):
            raise SourceError("结果页超出读取上限，没有截断后继续。不写文件。")
        status = payload.get("status")
        if not isinstance(status, int):
            raise SourceError("挂牌请求没有 HTTP 状态")
        return status, payload.get("body") or ""

    def request_human_query(self, time_label: str) -> None:
        self.human_queries += 1
        if self.connection is None:
            return
        try:
            self.connection.call("Page.navigate", {"url": ENTRY_URL})
        except CdpError:
            pass
        for _ in range(40):
            try:
                ready = self._evaluate(
                    "document.readyState === 'complete' && !!document.querySelector('#district')"
                )
                if bool(ready):
                    break
            except CdpError:
                pass
            self.wait_policy.sleep(0.5)
        expr = _prepare_query_expression(
            DISTRICT_PUTUO,
            self.plate.id,
            self.shape.time_value(time_label),
        )
        try:
            self._evaluate(expr, await_promise=True)
        except CdpError:
            pass
        print("请在 Chrome 里输入验证码并点「查询」，结果出来后这里自动继续翻页。", flush=True)

    def wait_human_submitted(self, policy: WaitPolicy) -> None:
        def classify() -> str:
            url, html = self._document()
            if "/old_house/old_house_list.html" in url and has_listing_table_header(html):
                return "ready"
            return "captcha"

        wait_until_ready(
            classify,
            replace(policy, settle=0, settle_polls=0),
            on_captcha=lambda: None,
            on_fail=self.screenshot,
        )

    def reveal(self, time_label: str, page: int) -> None:
        """Show the search entry page in the visible tab. Once per wait."""
        if self.connection is None:
            return
        url = ENTRY_URL
        try:
            self.connection.call("Page.navigate", {"url": url})
        except CdpError as exc:
            print(f"无法自动打开查询页，请在 Chrome 里打开：{url}（{exc}）", flush=True)

    def screenshot(self) -> str:
        directory = self.profile.parent / "captcha"
        directory.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = directory / f"listings-{stamp}.png"
        if self.connection is None:
            return f"{path}（没有浏览器连接）"
        try:
            try:
                result = self.connection.call("Page.captureScreenshot", {"format": "png"})
            except CdpError:
                self.connection.call("Page.enable")
                result = self.connection.call("Page.captureScreenshot", {"format": "png"})
            path.write_bytes(base64.b64decode(result["data"]))
            return str(path)
        except (CdpError, KeyError, ValueError, OSError) as exc:
            return f"{path}（截图失败：{exc}）"

    def close(self) -> None:
        connection, self.connection = self.connection, None
        if connection is not None:
            try:
                connection.close()
            except (CdpError, OSError):
                pass
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=10)
        except Exception:
            process.kill()
            process.wait(timeout=5)


def approved_names(root: Path, slug: str = "caoyang") -> tuple[str, ...]:
    """小区 already published in the newest file for this plate."""
    directory = Path(root) / "data" / "listings"
    pattern = f"{slug}-*.json"
    files = sorted(path for path in directory.glob(pattern) if path.is_file()) if directory.is_dir() else []
    fallback: tuple[str, ...] = APPROVED if slug == "caoyang" else ()
    if not files:
        return fallback
    documents = []
    for path in files:
        try:
            documents.append(json.loads(path.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            continue
    if not documents:
        return fallback
    documents.sort(key=lambda item: item.get("查询日") or "")
    names = []
    for row in documents[-1].get("小区") or []:
        if isinstance(row, dict) and isinstance(row.get("小区"), str) and row["小区"].strip():
            names.append(row["小区"].strip())
    return tuple(names) if names else fallback


def _write_plate_document(root: Path, plate: Plate, document: dict, *, dry_run: bool, log) -> bool:
    rendered = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    log(format_summary(document))
    approved = approved_names(root, slug=plate.slug)
    if approved and not document.get("小区"):
        raise ValueError(
            f"{plate.name}没有可写入的已核小区（前 2 个月为 0，或这次没数到）。"
            "候选在上面的摘要里。不写文件，以免页面丢掉已有的小区信号。"
        )
    if dry_run:
        log(rendered)
        return False
    directory = Path(root) / "data" / "listings"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{plate.slug}-{document['查询日']}.json"
    path.write_text(rendered, encoding="utf-8")
    log(str(path))
    return True


def crawl_plates(
    root: Path,
    source,
    plates: list[Plate],
    *,
    policy: WaitPolicy,
    query_date: str,
    dry_run: bool = False,
    log=print,
) -> tuple[int, bool]:
    """Crawl and write plate documents with an already started source."""
    failed = False
    wrote_caoyang = False

    if plates and hasattr(source, "request_human_query"):
        source.set_plate(plates[0])
        source.request_human_query("1个月")
        waiter = getattr(source, "wait_human_submitted", None)
        if callable(waiter):
            waiter(policy)

    for index, plate in enumerate(plates):
        try:
            source.set_plate(plate)
            one_month = collect_query(source, "1个月", policy, log=log)
            policy.sleep(2.0)
            three_month = collect_query(source, "3个月", policy, log=log)
            document = build_signal(
                one_month,
                three_month,
                query_date=query_date,
                plate=plate,
                approved=approved_names(root, slug=plate.slug),
            )
            wrote = _write_plate_document(root, plate, document, dry_run=dry_run, log=log)
            if wrote and plate.slug == "caoyang":
                wrote_caoyang = True
        except SourceBlocked:
            raise
        except (PrefixError, ValueError, SourceError) as exc:
            failed = True
            log(f"{plate.name}: {exc}")
        if index + 1 < len(plates):
            policy.sleep(2.0)

    if dry_run:
        log("dry-run: no files written")
    if hasattr(source, "human_queries"):
        log(f"本次人工验证码 {int(getattr(source, 'human_queries') or 0)} 次")
    return (1 if failed else 0), wrote_caoyang


def run_listings(
    root: Path,
    *,
    browser: bool = False,
    dry_run: bool = False,
    now: dt.date | None = None,
    fixture_1m: Path | None = None,
    fixture_3m: Path | None = None,
    captcha: str = "wait",
    captcha_timeout: float = 600,
    port: int = 9222,
    profile: Path | None = None,
    launch_browser: bool = True,
    policy: WaitPolicy | None = None,
    plates: str = REGION_CAOYANG_PLATE,
    source_factory=None,
    log=print,
) -> int:
    root = Path(root).resolve()
    if captcha not in {"wait", "exit"}:
        raise ValueError("captcha 只能是 wait 或 exit")
    if (fixture_1m is None) ^ (fixture_3m is None):
        raise ValueError("回放需要同时给出 --fixture-1m 和 --fixture-3m")
    if fixture_1m is not None and browser:
        raise ValueError("不要同时使用 --browser 和 fixture")

    targets = resolve_plates(plates)

    if fixture_1m is not None and fixture_3m is not None:
        if len(targets) != 1:
            raise ValueError("fixture 回放只支持一个板块（默认曹杨）")
        one_month = load_rows(fixture_1m)
        three_month = load_rows(fixture_3m)
        query_date = (now or dt.datetime.now(SHANGHAI).date()).isoformat()
        plate = targets[0]
        document = build_signal(
            one_month,
            three_month,
            query_date=query_date,
            plate=plate,
            approved=approved_names(root, slug=plate.slug),
        )
        wrote = _write_plate_document(root, plate, document, dry_run=dry_run, log=log)
        if not dry_run and wrote and plate.slug == "caoyang":
            from huchai.volume import write_volume_artifacts

            data_path, report_path = write_volume_artifacts(root)
            log(str(data_path))
            log(str(report_path))
            log(str(root / "samples" / "m2" / "listing_backtest.md"))
        elif dry_run:
            log("dry-run: no files written")
        return 0

    if not browser:
        raise ValueError(
            "加 --browser 在本机 Chrome 里读挂牌，或用 --fixture-1m 和 --fixture-3m 回放已保存的页面。"
        )

    refuse_in_ci()
    require_visible_desktop()
    chosen = policy or WaitPolicy(mode=captcha, timeout=captcha_timeout)
    if chosen.mode != captcha or chosen.timeout != captcha_timeout:
        chosen = replace(chosen, mode=captcha, timeout=captcha_timeout)

    maker = source_factory or (lambda: ChromeListingSource(port=port, profile=profile, launch_browser=launch_browser))
    source = maker()
    query_date = (now or dt.datetime.now(SHANGHAI).date()).isoformat()
    code = 0
    wrote_caoyang = False
    try:
        source.start(chosen)
        code, wrote_caoyang = crawl_plates(
            root,
            source,
            targets,
            policy=chosen,
            query_date=query_date,
            dry_run=dry_run,
            log=log,
        )
    except SourceBlocked:
        source.leave_open = True
        raise
    finally:
        if not getattr(source, "leave_open", False):
            source.close()

    if not dry_run and wrote_caoyang:
        from huchai.volume import write_volume_artifacts

        data_path, report_path = write_volume_artifacts(root)
        log(str(data_path))
        log(str(report_path))
        log(str(root / "samples" / "m2" / "listing_backtest.md"))
    return code


__all__ = [
    "APPROVED",
    "CAPTCHA_WAITING",
    "DISTRICT_PUTUO",
    "REGION_CAOYANG_PLATE",
    "PUTUO_PLATES",
    "Plate",
    "classify_response",
    "crawl_plates",
    "resolve_plates",
    "run_listings",
]
