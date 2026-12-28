"""Read Shanghai listing rows through a real Chrome window and score 挂牌增速.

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
import math
import os
import re
import sys
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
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
from huchai.cdp import CdpConnection, CdpError, CdpTimeout, page_websocket
from huchai.errors import SourceBlocked, SourceError
from huchai.listings import LISTINGS_DIR, ratio_of, ratio_text
from huchai.listings_alerts import (
    DEFAULT_ROWS_DIR,
    alert_summary_line,
    archive_path,
    archive_records,
    attach_history,
    enrich_document,
    guard_rows_dir,
    read_row_archive,
    write_row_archive,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")

ENTRY_URL = "https://www.fangdi.com.cn/old_house/old_house.html"
LIST_PAGE = "https://www.fangdi.com.cn/old_house/old_house_list.html"
SELECT_URL = "https://www.fangdi.com.cn/oldhouse/selectOldHouse.action"

# 普陀区 / 静安区 / 虹口区
DISTRICT_PUTUO = "9999a061b2bf2968"
DISTRICT_JINGAN = "3e9d0ed5cf865b9b"
DISTRICT_HONGKOU = "e153da3d0ca1946e"
KNOWN_DISTRICT_IDS = {DISTRICT_PUTUO, DISTRICT_JINGAN, DISTRICT_HONGKOU}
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
PAGE_INTERVAL = 1.0
# A 400 with a blank body (or a 412 / $_ts page) from selectOldHouse means the
# 瑞数 cookie went stale, not that the server wants the image code. Reopening the
# entry page lets the site's own script renew it. Seconds to wait after each reopen.
REFRESH_BACKOFFS = (2.0, 10.0, 30.0)
REFRESH_TIMEOUT = 60.0
REFRESH_SETTLE = 2.0
REFRESH_CHALLENGE_GRACE = 15.0
# The in-page fetch aborts itself before the CDP socket (CDP_TIMEOUT) gives up,
# so a slow server and a dead DevTools connection leave different messages.
FETCH_TIMEOUT = 45.0
CDP_TIMEOUT = 60.0
HEARTBEAT = 30.0
# Restarts of a Chrome that exited mid-run, per run. Then the run stops.
MAX_RELAUNCHES = 2
# Longest time from the first 1-month page to the last 3-month page that still
# counts as one sitting. A normal plate takes well under an hour.
MAX_WINDOW_SPAN = dt.timedelta(hours=3)
# Largest change of the stated total within one window, relative to the first
# total seen, that paging tolerates (inclusive). Beyond it the window stops.
TOTAL_DRIFT_PERCENT = 5
DEFAULT_CHECKPOINT_DIR = (Path.home() / ".huchai" / "listings-checkpoints").expanduser()
WINDOW_MARK = "【爬虫窗口】"

_COMMUNITY = re.compile(
    r"曹杨[一二三四五六七八九]村"
    r"|[\u4e00-\u9fff]{2,12}(?:新村|小区|公寓|大楼|花园)"
    r"|[\u4e00-\u9fff]{2,10}(?:苑|园|坊)"
)
# Fallback recogniser (used only when the original patterns above find nothing).
_NON_ROAD = "(?![路街弄号巷道])"
_VILLAGE_NUM = re.compile(rf"(?:{_NON_ROAD}[\u4e00-\u9fff]){{2}}[一二三四五六七八九十]村")
_BIG_BUILDING = re.compile(rf"(?:{_NON_ROAD}[\u4e00-\u9fff]){{2,4}}大厦")
# Named estates seen in 2026-12-05 光新/长征/长寿 listings. Matched only at the start
# of the 坐落 or right after a "-", and phase suffixes (一期, 二期…) fold into the estate.
NAMED_ESTATES = (
    "祥和名邸",
    "阳光世家",
    "象源丽都",
    "中星海上名庭",
    "上河湾",
    "华侨城",
    "河滨围城",
    "世纪之门",
    "浅水湾恺悦名城",
    "上海香溢花城",
    "中海臻如府",
    "中远两湾城",
    "品尊国际",
    "宝华城市之星",
    "汪家井",
    "龚家宅",
    "申兴华庭",
    "月亮湾",
    "中宁别墅",
)
_NAMED_ESTATE = re.compile("(?:^|-)(" + "|".join(re.escape(name) for name in NAMED_ESTATES) + ")")
_ROAD_LANE = re.compile(r"((?:(?![路街弄号巷道])[\u4e00-\u9fff0-9]){1,12}?(?:路|街|大道|公路))(\d+(?:-\d+)?)弄")
_ROAD_NO = re.compile(r"((?:(?![路街弄号巷道])[\u4e00-\u9fff0-9]){1,12}?(?:路|街|大道|公路))(\d+(?:-\d+)?)号")
# The list page writes the count as 显示记录共<i>200</i>条.
_TOTAL = re.compile(r"共\s*(?:<[^<>]*>\s*)*(\d+)\s*(?:<[^<>]*>\s*)*条")
_FLOOR_ONLY = re.compile(r"^(?:共)?(\d+)层?$")
_FLOOR_OF = re.compile(r"共(\d+)层")
_FLOOR_PAIR = re.compile(r"^\d+/(\d+)$")


class PrefixError(ValueError):
    """The 3-month rows are not the 1-month rows followed by older listings."""


class CrawlInterrupted(SourceError):
    """Progress has been saved. Re-run the same command to resume."""


class BrowserLost(CrawlInterrupted):
    """The browser is gone and could not be reconnected or restarted. Stops the whole run."""


class PageFetchTimeout(TimeoutError):
    """The in-page fetch of selectOldHouse was aborted by its own time limit."""


class WindowsOutOfSync(ValueError):
    """The 1-month and 3-month windows were read too far apart to compare."""


class FetchFailed(Exception):
    pass


@dataclass(frozen=True)
class Plate:
    id: str
    name: str
    slug: str
    district_id: str = DISTRICT_PUTUO
    district_name: str = "普陀区"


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
EXTRA_PLATES: tuple[Plate, ...] = (
    Plate("aa8d986653325b8b", "彭浦板块", "pengpu", DISTRICT_JINGAN, "静安区"),
    Plate("2fd050bb0e567fdf", "曲阳板块", "quyang", DISTRICT_HONGKOU, "虹口区"),
)
ALL_PLATES: tuple[Plate, ...] = PUTUO_PLATES + EXTRA_PLATES
DISTRICT_PLATE = Plate("", "普陀区（全区）", "putuo")
_CA0 = next(plate for plate in PUTUO_PLATES if plate.id == REGION_CAOYANG_PLATE)
PLATES_BY_ID = {plate.id: plate for plate in ALL_PLATES}
PLATES_BY_SLUG = {plate.slug: plate for plate in ALL_PLATES}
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


def resolve_plates(spec: str | None = None, *, daily_trial: bool = False) -> list[Plate]:
    text = (spec or "").strip()
    if not text:
        if daily_trial:
            return [PLATES_BY_SLUG[s] for s in ("guangxin", "zhenru", "caoyang", "pengpu", "quyang")]
        text = REGION_CAOYANG_PLATE
    if text == "all-known":
        return list(ALL_PLATES)
    if text == "all":
        return list(PUTUO_PLATES)
    if text == "district":
        return [DISTRICT_PLATE]
    ids = [item.strip() for item in text.split(",") if item.strip()]
    if not ids:
        raise ValueError("plates 不能为空")
    resolved: list[Plate] = []
    for item in ids:
        if item in PLATES_BY_ID:
            resolved.append(PLATES_BY_ID[item])
        elif item in PLATES_BY_SLUG:
            resolved.append(PLATES_BY_SLUG[item])
        else:
            raise ValueError(f"未知板块 id: {item}")
    return resolved


def _prompt(message: str) -> None:
    print(message, flush=True)


@dataclass(frozen=True)
class WaitPolicy:
    mode: str = "exit"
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


def _fallback_community(text: str) -> str | None:
    """Second pass for text the original patterns could not name.

    1. 地名+一…十+村 (宜川三村, 甘泉一村 …), also when the rest is masked.
    2. A listed estate name; phases fold into the estate.
    3. A named 大厦.
    4. A complete 路+弄 or 路+号 becomes a pseudo-小区 key such as 长寿路800弄.
    A road alone, a road with a masked number, and truncated names stay unassigned.
    """
    match = _VILLAGE_NUM.search(text)
    if match:
        return match.group(0)
    match = _NAMED_ESTATE.search(text)
    if match:
        return match.group(1)
    match = _BIG_BUILDING.search(text)
    if match:
        return match.group(0)
    match = _ROAD_LANE.search(text)
    if match:
        return f"{match.group(1)}{match.group(2)}弄"
    match = _ROAD_NO.search(text)
    if match:
        return f"{match.group(1)}{match.group(2)}号"
    return None


def key_kind(name: str) -> str:
    """名称 for a recognised 小区 name, 路弄 / 路号 for a pseudo key."""
    if re.search(r"(?:路|街|大道|公路)\d+(?:-\d+)?弄$", name):
        return "路弄"
    if re.search(r"(?:路|街|大道|公路)\d+(?:-\d+)?号$", name):
        return "路号"
    return "名称"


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
        return _fallback_community(text)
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
        if not name or name.lower() == "check_input":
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
        if KNOWN_DISTRICT_IDS.intersection(texts):
            shape = replace(shape, district_key=name)
        if PLATES_BY_ID.keys() & texts.keys():
            label = texts.get(REGION_CAOYANG_PLATE)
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
        chosen.district_key: selected.district_id,
        chosen.region_key: region_value,
        chosen.time_key: chosen.time_value(time_label),
        chosen.page_key: str(page),
    }
    if "曹杨新村" in params.values() or "blockName" in params:
        raise ValueError("查询条件不能把曹杨新村当作小区，也不能带 blockName。")
    if params[chosen.district_key] not in KNOWN_DISTRICT_IDS:
        raise ValueError(f"区县条件必须是已知区县编号，收到 {params[chosen.district_key]!r}。")
    region = params[chosen.region_key]
    if region not in ("", *KNOWN_REGION_IDS):
        raise ValueError("区域条件必须是空（普陀全区）或已知板块编号。")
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
    announced: tuple[str, ...] = (),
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
    announced_set = set(announced) - approved_set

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
            "键类型": key_kind(name),
            "倍数": ratio_text(record["近1个月"], record["前2个月"]),
            "状态": "待人工确认" if hot else "未达热度",
        }
        if name in announced_set:
            # Already announced > 3 months ago: keep it visible, never a 候选.
            extra["状态"] = "已公告拆迁"
            others.append(extra)
        elif hot:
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
        f"查询用的是{selected.district_name}和{selected.name}编号，不是把曹杨新村当作小区名称去搜。",
    ]
    if selected.slug == "caoyang":
        limits.insert(
            2,
            "曹杨新村公告日是 2026-08-26，正好压在 3 个月窗口的边上。这里看到的是公告之后挂牌是否加速，不是公告前后的成交对比。",
        )
    if any(key_kind(name) != "名称" for name in names):
        limits.append(
            "键类型为「路弄」「路号」的小区名是用地址里完整的「路+弄」或「路+号」推定的伪小区键（例如 长寿路800弄），"
            "不是网站给出的小区名；只有路名、或路名后的门牌被遮挡的行仍然留在未归入。"
        )
    if skipped:
        limits.append(
            "、".join(skipped)
            + " 这次没有可算的前 2 个月去重套数（没有数到，或前 2 个月为 0）。不写入小区信号，也不编倍数。"
        )

    three_count = len(three_month)
    title = "曹杨板块挂牌增速" if selected.slug == "caoyang" else f"{selected.name}挂牌增速"
    source_line = f"上海市网上房地产 二手房 挂牌（{selected.name}，按挂牌时间筛选）"

    document = {
        "标题": title,
        "口径": "挂牌存量",
        "查询日": query_date,
        "板块": f"{selected.district_name} {selected.name}",
        "来源": source_line,
        "来源URL": ENTRY_URL,
        "方法": [
            (
                f"查询日 {query_date}（Asia/Shanghai），{selected.district_name} / {selected.name} / 挂牌时间筛选。"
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
    return enrich_document(document, last_rows, prev_rows)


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
    kind = classify()
    for _ in range(policy.settle_polls):
        if kind == "ready" or (policy.mode == "exit" and kind != "pending"):
            break
        policy.sleep(policy.settle)
        kind = classify()
    started = policy.clock()
    announced = False
    while kind != "ready":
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
        kind = classify()


def fetch_with_retry(
    source,
    time_label: str,
    page: int,
    policy: WaitPolicy,
    *,
    tries: int = 3,
    backoffs: tuple[float, ...] = (2.0, 6.0),
    log=print,
    heartbeat: float = HEARTBEAT,
) -> tuple[int, str]:
    """Fetch one page, retrying transport failures after a reconnect.

    A reconnect that fails (the browser is gone and cannot be restarted) stops the
    whole run with ``BrowserLost`` instead of failing each remaining plate in turn.
    """
    last_retryable: Exception | None = None
    for attempt in range(1, tries + 1):
        try:
            return _with_heartbeat(
                lambda: source.fetch(time_label, page),
                heartbeat,
                f"仍在等待 {time_label} 第 {page} 页",
                log,
            )
        except SourceError:
            raise
        except (CdpError, TimeoutError, OSError) as exc:
            last_retryable = exc
            log(f"{time_label} 第 {page} 页第 {attempt}/{tries} 次请求失败（{describe_failure(source, exc)}）：{exc}")
            if attempt >= tries:
                raise FetchFailed(exc) from exc
            delay = backoffs[min(attempt - 1, len(backoffs) - 1)] if backoffs else 0.0
            if delay > 0:
                policy.sleep(delay)
            reconn = getattr(source, "reconnect", None)
            if callable(reconn):
                try:
                    reconn()
                except (CrawlInterrupted, SourceBlocked):
                    raise
                except Exception as reconn_exc:
                    log(f"重连失败：{reconn_exc}")
                    raise BrowserLost(
                        f"{time_label} 第 {page} 页：浏览器连接断了，重连失败（{reconn_exc}）。"
                        "进度已存，整个运行停止，不再逐个跑后面的板块。检查浏览器后重跑同一条命令会接着抓。"
                    ) from reconn_exc
    if last_retryable is None:
        raise FetchFailed(RuntimeError("未知抓取失败"))
    raise FetchFailed(last_retryable)


def describe_failure(source, exc: BaseException) -> str:
    """Name the kind of failure, so a stall in the log says what it was."""
    if isinstance(exc, PageFetchTimeout):
        return "页面内请求超时"
    alive = getattr(source, "browser_alive", None)
    if callable(alive):
        try:
            if not alive():
                return "浏览器进程已退出"
        except Exception:
            pass
    if isinstance(exc, CdpTimeout):
        return "CDP 调用超时"
    if isinstance(exc, CdpError):
        return "CDP 连接出错"
    if isinstance(exc, TimeoutError):
        return "超时"
    if isinstance(exc, ConnectionError):
        return "连接被拒或被重置"
    return "网络或系统错误"


def _with_heartbeat(call, interval: float, message: str, log):
    """Run ``call``; while it blocks, log ``message`` every ``interval`` seconds."""
    if not interval or interval <= 0:
        return call()
    done = threading.Event()
    started = time.monotonic()

    def beat() -> None:
        while not done.wait(interval):
            log(f"{message}，已等 {int(time.monotonic() - started)} 秒")

    thread = threading.Thread(target=beat, name="huchai-heartbeat", daemon=True)
    thread.start()
    try:
        return call()
    finally:
        done.set()
        thread.join(timeout=1)


def fetch_clear(
    source,
    time_label: str,
    page: int,
    policy: WaitPolicy,
    *,
    log=print,
    refreshes: tuple[float, ...] = REFRESH_BACKOFFS,
) -> str:
    """POST one result page.

    Stop on the first rejection by default. Only wait mode may reopen the
    entry page and retry before asking for help in Chrome.
    """
    slot: dict[str, object] = {"body": "", "kind": "verify", "status": None}

    def classify() -> str:
        try:
            status, body = fetch_with_retry(source, time_label, page, policy, log=log)
        except FetchFailed as exc:
            checker = getattr(source, "page_blocked", None)
            if callable(checker):
                try:
                    if bool(checker()):
                        slot["kind"] = "captcha"
                        slot["status"] = None
                        return "captcha"
                except Exception:
                    pass
            raise CrawlInterrupted(
                f"{time_label} 第 {page} 页连续 3 次失败：{exc}。进度已存，重跑同一条命令会接着抓。"
            ) from exc
        slot["body"] = body
        slot["status"] = status
        kind = classify_response(status, body)
        slot["kind"] = kind
        return kind

    if classify() == "ready":
        return str(slot["body"])

    refresher = getattr(source, "refresh_session", None)
    if policy.mode == "wait" and callable(refresher) and refreshes:
        for attempt, delay in enumerate(refreshes, start=1):
            status = slot["status"]
            shown = f"HTTP {status}" if status is not None else "页面无响应"
            log(
                f"{time_label} 第 {page} 页被拒（{shown}），会话可能过期。"
                f"自动重新打开查询页后重试（{attempt}/{len(refreshes)}），不需要验证码。"
            )
            if not refresher(policy):
                log("重新打开的查询页本身要求人机验证，交给人工。")
                break
            if delay:
                policy.sleep(delay)
            if classify() == "ready":
                return str(slot["body"])

    def on_gate() -> None:
        handler = getattr(source, "request_human_query", None)
        waiter = getattr(source, "wait_human_submitted", None)
        if callable(handler):
            handler(time_label)
            if callable(waiter):
                waiter(policy)
            return
        source.reveal(time_label, page)

    pending = [str(slot["kind"])]

    def classify_after_known() -> str:
        if pending:
            return pending.pop()
        return classify()

    wait_until_ready(
        classify_after_known,
        replace(policy, settle=0, settle_polls=0),
        on_captcha=on_gate,
        on_fail=source.screenshot,
    )
    body = slot["body"]
    if not isinstance(body, str):
        raise SourceError("挂牌结果为空")
    return body


class Checkpoint:
    def __init__(
        self,
        directory: Path,
        *,
        query_date: str,
        plate: Plate,
        time_label: str,
        now=None,
    ) -> None:
        self.directory = Path(directory)
        self.query_date = query_date
        self.plate = plate
        self.time_label = time_label
        self.now = now or (lambda: dt.datetime.now(SHANGHAI))
        self.path = self.directory / f"{query_date}-{plate.slug}-{time_label}.json"
        # When this window's first page was requested, and when it was last saved.
        self.started_at: dt.datetime | None = None
        self.saved_at: dt.datetime | None = None
        # Why the last load() ignored an existing file, for the log.
        self.skipped: str | None = None

    def _current(self) -> dt.datetime:
        current = self.now()
        if isinstance(current, dt.date) and not isinstance(current, dt.datetime):
            current = dt.datetime.combine(current, dt.time.min, tzinfo=SHANGHAI)
        if current.tzinfo is None:
            current = current.replace(tzinfo=SHANGHAI)
        return current

    def begin(self) -> None:
        self.started_at = self._current()

    def load(self, max_age_hours: float = 12) -> dict | None:
        self.skipped = None
        if not self.path.is_file():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self.skipped = f"检查点 {self.path} 读不出来，忽略，从第 1 页重抓。"
            return None
        if not isinstance(raw, dict):
            return None
        if raw.get("version") != 1:
            return None
        if raw.get("query_date") != self.query_date:
            return None
        if raw.get("plate_id") != self.plate.id:
            return None
        if raw.get("time_label") != self.time_label:
            return None
        stamp = _parse_stamp(raw.get("saved_at"))
        if stamp is None:
            return None
        current = self._current()
        if (current - stamp).total_seconds() > max_age_hours * 3600:
            self.skipped = (
                f"检查点 {self.path.name} 保存于 {stamp.isoformat(timespec='seconds')}，"
                f"超过 {max_age_hours:g} 小时，已过期，忽略，从第 1 页重抓。"
            )
            return None
        rows_raw = raw.get("rows")
        if not isinstance(rows_raw, list):
            return None
        try:
            rows = [ListingRow(**item) for item in rows_raw if isinstance(item, dict)]
        except Exception:
            return None
        total = raw.get("total")
        next_page = raw.get("next_page")
        complete = bool(raw.get("complete"))
        if total is not None and not isinstance(total, int):
            return None
        if not isinstance(next_page, int) or next_page < 1:
            return None
        initial_total = raw.get("initial_total", total)
        if initial_total is not None and not isinstance(initial_total, int):
            return None
        self.saved_at = stamp
        self.started_at = _parse_stamp(raw.get("started_at"))
        return {
            "rows": rows,
            "total": total,
            "initial_total": initial_total,
            "next_page": next_page,
            "complete": complete,
        }

    def save(
        self,
        rows: list[ListingRow],
        total: int | None,
        next_page: int,
        complete: bool,
        *,
        initial_total: int | None = None,
    ) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        now = self._current().astimezone(SHANGHAI)
        if self.started_at is None:
            self.started_at = now
        payload = {
            "version": 1,
            "query_date": self.query_date,
            "plate_id": self.plate.id,
            "time_label": self.time_label,
            "total": total,
            "initial_total": initial_total if initial_total is not None else total,
            "next_page": next_page,
            "complete": bool(complete),
            "started_at": self.started_at.astimezone(SHANGHAI).isoformat(),
            "saved_at": now.isoformat(),
            "rows": [asdict(row) for row in rows],
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
        self.saved_at = now

    def discard(self) -> None:
        self.started_at = None
        self.saved_at = None
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _parse_stamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=SHANGHAI)
    return stamp


def _repeat_means_last_page(
    source,
    time_label: str,
    page: int,
    previous: list[tuple],
    rows: list[ListingRow],
    total: int | None,
    policy: WaitPolicy,
    *,
    page_interval: float,
    log,
    tag: str,
) -> bool:
    """True when page ``page`` repeating page ``page - 1`` is the site answering past the end.

    Only when the site gave no total, every page so far was full, and at least two
    distinct full pages were seen (so the page parameter demonstrably works). One more
    page is requested: past the end the site keeps answering with the last page, while
    a stuck or flaky pager gives something else. Anything else stays an error.
    """
    if total is not None or len(rows) < 2 * PAGE_SIZE or len(rows) % PAGE_SIZE:
        return False
    if page_interval:
        policy.sleep(page_interval)
    body = fetch_clear(source, time_label, page + 1, policy, log=log)
    batch, page_total = parse_listing_document(body)
    if [row.identity() for row in batch] != previous:
        log(f"{tag}{time_label} 第 {page} 页重复上一页，但第 {page + 1} 页又不同，翻页不稳定。")
        return False
    if page_total is not None and page_total != len(rows):
        return False
    log(
        f"{tag}{time_label} 第 {page}、{page + 1} 页都与第 {page - 1} 页相同；网站没有给出总条数，"
        f"累计 {len(rows)} 行正好是每页 {PAGE_SIZE} 行的整数倍，按「末页正好 {PAGE_SIZE} 行、再往后重复末页」结束。"
    )
    return True


def collect_query(
    source,
    time_label: str,
    policy: WaitPolicy,
    *,
    page_interval: float = PAGE_INTERVAL,
    log=print,
    plate_name: str = "",
    checkpoint: Checkpoint | None = None,
) -> list[ListingRow]:
    """Read every page. Stop at a short page or at the stated total."""
    tag = f"[{plate_name}] " if plate_name else ""
    log(f"{tag}{time_label} 开始")

    start_page = 1
    rows: list[ListingRow] = []
    # ``total`` is the latest stated count and decides the last page;
    # ``initial_total`` is the first one seen in this window and bounds the drift.
    total: int | None = None
    initial_total: int | None = None
    resumed = False
    saved_total: int | None = None
    if checkpoint is not None:
        loaded = checkpoint.load()
        if loaded:
            loaded_rows = loaded.get("rows") or []
            if loaded.get("complete"):
                log(f"{tag}{time_label} 从检查点读取 {len(loaded_rows)} 行（已完整）")
                return list(loaded_rows)
            rows = list(loaded_rows)
            total = loaded.get("total")
            initial_total = loaded.get("initial_total", total)
            saved_total = total
            start_page = int(loaded.get("next_page") or 1)
            resumed = start_page > 1 or bool(rows)
            log(f"{tag}{time_label} 从检查点续抓：已有 {len(rows)} 行，从第 {start_page} 页开始")
        else:
            if checkpoint.skipped:
                log(f"{tag}{time_label} {checkpoint.skipped}")
            checkpoint.begin()

    while True:
        # A resumed run compares its first page with the last page in the checkpoint.
        previous: list[tuple] | None = [row.identity() for row in rows[-PAGE_SIZE:]] or None
        restarted = False
        first_after_resume = resumed
        for page in range(start_page, MAX_PAGES + 1):
            if page > start_page and page_interval:
                policy.sleep(page_interval)
            body = fetch_clear(source, time_label, page, policy, log=log)
            batch, page_total = parse_listing_document(body)
            if first_after_resume:
                first_after_resume = False
                if saved_total is not None and page_total is not None and page_total != saved_total:
                    log(
                        f"{tag}{time_label} 检查点总条数 {saved_total} 与当前 {page_total} 不一致，"
                        "从第 1 页重抓。"
                    )
                    rows = []
                    total = None
                    initial_total = None
                    saved_total = None
                    resumed = False
                    start_page = 1
                    if checkpoint is not None:
                        checkpoint.discard()
                        checkpoint.begin()
                    restarted = True
                    break
            if page_total is not None:
                if total is None:
                    total = page_total
                    if initial_total is None:
                        initial_total = page_total
                elif page_total != total:
                    base = initial_total if initial_total is not None else total
                    shown = _drift_text(base, page_total)
                    if not total_drift_ok(base, page_total):
                        raise SourceError(
                            f"{time_label} 第 {page} 页总条数从 {base} 变成 {page_total}（{shown}，超过 "
                            f"{TOTAL_DRIFT_PERCENT}%），停止且不写文件。"
                        )
                    log(
                        f"{tag}{time_label} 第 {page} 页总条数从 {total} 变成 {page_total}"
                        f"（相对本窗口最初的 {base} 条{shown}，不超过 {TOTAL_DRIFT_PERCENT}%），"
                        "继续翻页，按最新总数判断末页。"
                    )
                    total = page_total
            identities = [row.identity() for row in batch]
            if previous is not None and identities == previous and identities:
                if _repeat_means_last_page(
                    source, time_label, page, previous, rows, total, policy,
                    page_interval=page_interval, log=log, tag=tag,
                ):
                    break
                raise SourceError(f"{time_label} 第 {page} 页与上一页相同，翻页没有前进。不写文件。")
            previous = identities
            if not batch:
                if not _count_ok(len(rows), total, initial_total):
                    raise SourceError(
                        f"{time_label} 第 {page} 页是空的，但总条数是 {total}，已收集 {len(rows)}。不写文件。"
                    )
                if checkpoint is not None:
                    checkpoint.save(
                        rows, total, page, total is not None, initial_total=initial_total,
                    )
                break
            rows.extend(batch)
            if total is not None:
                pages_total = max(1, math.ceil(total / PAGE_SIZE))
                log(
                    f"{tag}{time_label} 第 {page}/{pages_total} 页 {len(batch)} 行（累计 {len(rows)}/{total}）"
                )
            else:
                log(f"{tag}{time_label} 第 {page} 页 {len(batch)} 行（累计 {len(rows)}）")
            if checkpoint is not None:
                checkpoint.save(rows, total, page + 1, False, initial_total=initial_total)
            if total is not None and len(rows) >= total:
                if not _count_ok(len(rows), total, initial_total):
                    raise SourceError(
                        f"{time_label} 已收集 {len(rows)} 行，超过页面说的 {total} 条。不写文件。"
                    )
                break
            if len(batch) < PAGE_SIZE:
                if not _count_ok(len(rows), total, initial_total):
                    raise SourceError(
                        f"{time_label} 页面显示共 {total} 条，实际收集 {len(rows)} 条。不写文件。"
                    )
                break
        else:
            raise SourceError(f"{time_label} 翻过 {MAX_PAGES} 页仍未收齐，不写文件。")
        if restarted:
            continue
        break
    if not _count_ok(len(rows), total, initial_total):
        raise SourceError(f"{time_label} 页面显示共 {total} 条，实际收集 {len(rows)} 条。不写文件。")
    if total is not None and initial_total is not None and initial_total != total:
        log(
            f"{tag}{time_label} 抓取中总条数变过（{initial_total} → {total}），实际收集 {len(rows)} 条，"
            f"相对最初的 {initial_total} 条{_drift_text(initial_total, len(rows))}，不超过 {TOTAL_DRIFT_PERCENT}%。"
        )
    if checkpoint is not None:
        checkpoint.save(
            rows, total, (math.ceil(len(rows) / PAGE_SIZE) + 1) if rows else 1, True,
            initial_total=initial_total,
        )
    log(f"{tag}{time_label} 共 {len(rows)} 条")
    return rows


def total_drift_ok(initial: int, current: int) -> bool:
    """True when ``current`` is within TOTAL_DRIFT_PERCENT of ``initial``, edge inclusive.

    Exact integer arithmetic, so 200 → 210 (exactly 5%) passes and 200 → 211 does not.
    A window that started at 0 tolerates no change.
    """
    if current == initial:
        return True
    if initial <= 0:
        return False
    return abs(current - initial) * 100 <= initial * TOTAL_DRIFT_PERCENT


def _count_ok(count: int, total: int | None, initial_total: int | None) -> bool:
    """Collected rows agree with the stated total.

    Exact while the total never changed. After it drifted, rows added or withdrawn
    while paging shift what each page shows, so the count has to be within the same
    tolerance of the window's first total instead.
    """
    if total is None or count == total:
        return True
    if initial_total is None or initial_total == total:
        return False
    return total_drift_ok(initial_total, count)


def _drift_text(initial: int, current: int) -> str:
    if initial <= 0:
        return f"变化 {current - initial:+d} 条"
    return f"变化 {current - initial:+d} 条，{(current - initial) * 100 / initial:+.2f}%"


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
  const queryNames = """ + json.dumps(("district", "region", "time", "listTime", *PAGE_KEYS)) + """;
  const fields = [];
  for (const el of document.querySelectorAll("select, input")) {
    const name = el.name || el.id || "";
    if ([el.name, el.id].some(key => /check_input|captcha|verify/i.test(key || ""))) continue;
    if (!queryNames.includes(name)) continue;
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


def _post_expression(params: dict[str, str], timeout: float = FETCH_TIMEOUT) -> str:
    form = json.dumps(params, ensure_ascii=False)
    url = json.dumps(SELECT_URL)
    limit_ms = int(timeout * 1000)
    return f"""(async () => {{
  const form = {form};
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), {limit_ms});
  let response, text;
  try {{
    response = await fetch({url}, {{
      method: "POST",
      credentials: "include",
      signal: controller.signal,
      headers: {{
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest"
      }},
      body: new URLSearchParams(form).toString()
    }});
    text = await response.text();
  }} catch (error) {{
    if (error && error.name === "AbortError") {{
      return JSON.stringify({{timeout: true}});
    }}
    throw error;
  }} finally {{
    clearTimeout(timer);
  }}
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
  function pick(selectEl, value) {{
    if (!selectEl || value == null) return false;
    const target = String(value);
    selectEl.value = target;
    let clicked = false;
    const wrap = selectEl.nextElementSibling;
    if (wrap) {{
      const dd = wrap.querySelector(`dd[lay-value="${{CSS.escape(target)}}"]`);
      if (dd) {{
        dd.click();
        clicked = true;
      }}
    }}
    if (!clicked) {{
      selectEl.dispatchEvent(new Event("change", {{bubbles: true}}));
    }}
    return String(selectEl.value || "") === target;
  }}

  const districtSel = document.querySelector("#district") || document.querySelector("select[name='district']");
  const districtOk = pick(districtSel, cfg.district);

  let regionSel = null;
  for (let i = 0; i < 40; i += 1) {{
    regionSel = document.querySelector("#region select[name='region']") || document.querySelector("#region select");
    if (regionSel && regionSel.options && regionSel.options.length > 1) break;
    await new Promise((r) => setTimeout(r, 200));
  }}
  let regionOk = false;
  if (!cfg.region) {{
    regionOk = true;
  }} else {{
    regionOk = pick(regionSel, cfg.region);
  }}

  const timeSel = document.querySelector("select[name='time']");
  const timeOk = pick(timeSel, cfg.time);

  return JSON.stringify({{
    district: districtOk && districtSel && String(districtSel.value || "") === String(cfg.district),
    region: regionOk && (!cfg.region || (regionSel && String(regionSel.value || "") === String(cfg.region))),
    time: timeOk && timeSel && String(timeSel.value || "") === String(cfg.time)
  }});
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
        self.auto_refreshes = 0
        self.relaunches = 0
        self.max_relaunches = MAX_RELAUNCHES
        self.log = print
        self._navigated = False
        self._navigated_for_gate = False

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
        self._attach()
        self._open_entry(policy)

    def _attach(self) -> None:
        self.connection = CdpConnection(
            page_websocket(self.port, new_tab_url=ENTRY_URL, prefer_host="fangdi.com.cn"),
            timeout=CDP_TIMEOUT,
        )

    def _open_entry(self, policy: WaitPolicy) -> None:
        self._ensure_entry_once()
        self._wait_entry(policy)
        self._mark_window()
        self.shape = self._read_form()

    def _evaluate(self, expression: str, *, await_promise: bool = True) -> object:
        if self.connection is None:
            raise BrowserLost("浏览器连接已断开，重连没有成功。进度已存，重跑同一条命令会接着抓。")
        return self.connection.evaluate(expression, await_promise=await_promise)

    def browser_alive(self) -> bool:
        if self.process is not None and self.process.poll() is not None:
            return False
        return browser_running(self.port)

    def _document(self) -> tuple[str, str]:
        try:
            raw = self._evaluate(_DOC_JS, await_promise=False)
        except CdpError:
            return "", ""
        if not isinstance(raw, str):
            return "", ""
        payload = json.loads(raw)
        return str(payload.get("url") or ""), str(payload.get("html") or "")

    def _is_old_house_url(self, url: str) -> bool:
        return "www.fangdi.com.cn/old_house/" in (url or "")

    def _is_entry_url(self, url: str) -> bool:
        return "/old_house/old_house.html" in (url or "")

    def _ensure_entry_once(self) -> None:
        if self.connection is None:
            return
        url, _html = self._document()
        if self._is_old_house_url(url):
            return
        if self._navigated:
            return
        self.connection.call("Page.navigate", {"url": ENTRY_URL})
        self._navigated = True

    def _mark_window(self) -> None:
        try:
            self._evaluate(
                "document.title = document.title && document.title.startsWith('【爬虫窗口】') "
                "? document.title : '【爬虫窗口】' + (document.title || '')",
                await_promise=False,
            )
        except CdpError:
            pass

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
        if payload.get("timeout"):
            raise PageFetchTimeout(
                f"页面内请求 selectOldHouse 超过 {FETCH_TIMEOUT:g} 秒没有返回，已中止（浏览器还在，是网站没响应）"
            )
        if payload.get("truncated"):
            raise SourceError("结果页超出读取上限，没有截断后继续。不写文件。")
        status = payload.get("status")
        if not isinstance(status, int):
            raise SourceError("挂牌请求没有 HTTP 状态")
        return status, payload.get("body") or ""

    def refresh_session(self, policy: WaitPolicy | None = None) -> bool:
        """Reopen the entry page and let the site's own script renew its cookies.

        True once the search form is back. False when the reopened page is a
        challenge only a person can clear, or it never loads. Never touches the
        image code.
        """
        if self.connection is None:
            return False
        chosen = policy or self.wait_policy
        self.auto_refreshes += 1
        try:
            self.connection.call("Page.navigate", {"url": ENTRY_URL})
        except CdpError:
            try:
                self.reconnect()
                self.connection.call("Page.navigate", {"url": ENTRY_URL})
            except (CrawlInterrupted, SourceBlocked):
                raise
            except Exception:
                return False
        self._navigated = True
        self._navigated_for_gate = False
        started = chosen.clock()
        challenged_at = None
        while chosen.clock() - started < REFRESH_TIMEOUT:
            chosen.sleep(1.0)
            kind = self._classify_entry()
            if kind == "ready":
                # Give the page's own request hook a moment to install.
                chosen.sleep(REFRESH_SETTLE)
                self._mark_window()
                return True
            if kind == "captcha":
                if chosen.mode == "exit":
                    return False
                # The $_ts interstitial clears itself in a real browser; only a
                # challenge that stays is one for a person.
                if challenged_at is None:
                    challenged_at = chosen.clock()
                elif chosen.clock() - challenged_at >= REFRESH_CHALLENGE_GRACE:
                    return False
            else:
                challenged_at = None
        return False

    def request_human_query(self, time_label: str) -> None:
        if self.wait_policy.mode != "wait":
            return
        self.human_queries += 1
        if self.connection is None:
            return
        self._mark_window()
        url, _html = self._document()
        if not self._is_entry_url(url) and not self._navigated_for_gate:
            try:
                self.connection.call("Page.navigate", {"url": ENTRY_URL})
                self._navigated_for_gate = True
            except CdpError:
                pass
        for _ in range(60):
            try:
                ready = self._evaluate(
                    "(() => { const s = document.querySelector('#district') || "
                    "document.querySelector(\"select[name='district']\"); "
                    "return !!(s && s.options && s.options.length > 1); })()",
                    await_promise=False,
                )
                if bool(ready):
                    break
            except CdpError:
                pass
            self.wait_policy.sleep(0.5)
        expr = _prepare_query_expression(
            self.plate.district_id,
            self.plate.id,
            self.shape.time_value(time_label),
        )
        try:
            raw = self._evaluate(expr, await_promise=True)
            info = {"district": False, "region": False, "time": False}
            if isinstance(raw, str):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    info.update({k: bool(parsed.get(k)) for k in ("district", "region", "time")})
            self.log(
                f"预填：区域={'✓' if info['district'] else '✗'} 板块={'✓' if info['region'] else '✗'} "
                f"时间={'✓' if info['time'] else '✗'}"
            )
        except (CdpError, json.JSONDecodeError):
            pass
        self.log("请在 Chrome 里输入验证码并点「查询」，结果出来后这里自动继续翻页。")

    def wait_human_submitted(self, policy: WaitPolicy) -> None:
        def classify() -> str:
            try:
                self._mark_window()
            except Exception:
                pass
            url, html = self._document()
            if "/old_house/old_house_list.html" in url and has_listing_table_header(html):
                return "ready"
            return "captcha"

        try:
            wait_until_ready(
                classify,
                replace(policy, settle=0, settle_polls=0),
                on_captcha=lambda: None,
                on_fail=self.screenshot,
            )
        finally:
            self._navigated_for_gate = False

    def reveal(self, time_label: str, page: int) -> None:
        """Show the search entry page in the visible tab. Once per wait."""
        if self.connection is None:
            return
        url, _html = self._document()
        if self._is_old_house_url(url) or self._navigated_for_gate:
            return
        target = ENTRY_URL
        try:
            self.connection.call("Page.navigate", {"url": target})
            self._navigated_for_gate = True
        except CdpError as exc:
            self.log(f"无法自动打开查询页，请在 Chrome 里打开：{target}（{exc}）")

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

    def reconnect(self) -> None:
        """Reattach to the same Chrome, or restart it with the same profile if it exited.

        Raises ``BrowserLost`` when Chrome exited and may not or could not be restarted.
        A restarted Chrome opens the entry page and waits like ``start`` does: a
        challenge there is left to the person (or stops under ``--captcha exit``).
        """
        old, self.connection = self.connection, None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        if browser_running(self.port):
            self._attach()
            return
        self._relaunch()
        self._attach()
        self._open_entry(self.wait_policy)

    def _relaunch(self) -> None:
        process = self.process
        code = process.poll() if process is not None else None
        exited = f"（退出码 {code}）" if code is not None else ""
        if not self.launch_browser:
            raise BrowserLost(
                f"浏览器已经退出{exited}，{self.port} 端口没有调试接口；--no-launch 时不自动重启。"
                "进度已存，启动 Chrome 后重跑同一条命令会接着抓。"
            )
        if self.relaunches >= self.max_relaunches:
            raise BrowserLost(
                f"浏览器已经退出{exited}，本次已经重启过 {self.relaunches} 次，不再重启。"
                "进度已存，重跑同一条命令会接着抓。"
            )
        self.relaunches += 1
        self.log(
            f"浏览器进程已退出{exited}，用同一个 profile 重启（{self.relaunches}/{self.max_relaunches}），"
            "然后从当前页继续。"
        )
        self.process = None
        self._navigated = False
        self._navigated_for_gate = False
        try:
            self.process = launch(self.port, self.profile, url=ENTRY_URL, headless=False)
        except SourceError as exc:
            raise BrowserLost(f"浏览器重启失败：{exc}\n进度已存，重跑同一条命令会接着抓。") from exc

    def page_blocked(self) -> bool:
        try:
            url, html = self._document()
            return classify_document(url, html) == "captcha"
        except Exception:
            return False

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


APPROVAL_FILE = "approved.json"


def load_approval(root: Path) -> dict:
    """data/listings/approved.json: 已核小区 per plate, 核验 notes, 已公告移除 list.

    Returns {} when the file is absent or unreadable, so older checkouts keep
    the previous rule (小区 in the newest plate file, 曹杨 falls back to APPROVED).
    """
    path = Path(root) / "data" / "listings" / APPROVAL_FILE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return raw if isinstance(raw, dict) else {}


def _name_list(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())


def announced_names(root: Path, slug: str) -> tuple[str, ...]:
    """小区 already announced for demolition (removed from 已核, never a 候选)."""
    names = []
    for item in load_approval(root).get("已公告移除") or []:
        if isinstance(item, dict) and item.get("板块") == slug and isinstance(item.get("小区"), str):
            names.append(item["小区"].strip())
    return tuple(names)


def approved_names(root: Path, slug: str = "caoyang") -> tuple[str, ...]:
    """已核小区 for this plate: approved.json first, else the newest plate file."""
    configured = (load_approval(root).get("已核小区") or {})
    if isinstance(configured, dict) and slug in configured:
        return _name_list(configured[slug])
    directory = Path(root) / "data" / "listings"
    pattern = f"{slug}-*.json"
    files = sorted(path for path in directory.glob(pattern) if path.is_file()) if directory.is_dir() else []
    fallback: tuple[str, ...] = APPROVED if slug == "caoyang" else ()
    if not files:
        return fallback
    documents = []
    for path in files:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if isinstance(doc, dict) and not doc.get("daily_trial"):
            documents.append(doc)
    if not documents:
        return fallback
    documents.sort(key=lambda item: item.get("查询日") or "")
    names = []
    for row in documents[-1].get("小区") or []:
        if isinstance(row, dict) and isinstance(row.get("小区"), str) and row["小区"].strip():
            names.append(row["小区"].strip())
    return tuple(names) if names else fallback


def _plate_path(root: Path, plate: Plate, query_date: str, *, trial: bool) -> Path:
    directory = root / LISTINGS_DIR
    if trial:
        directory /= "daily-trial"
    return directory / f"{plate.slug}-{query_date}.json"


def _already_complete(root: Path, plate: Plate, query_date: str, rows_dir: Path | None, log) -> bool:
    """Check the final files independently of the short-lived page checkpoints."""
    from huchai.listings_prune import crawl_incomplete

    path = _plate_path(root, plate, query_date, trial=True)
    if not path.is_file():
        # Before isolation, trials shared the formal folder. Only accept marked trials.
        if rows_dir is not None and archive_path(rows_dir, plate.slug, query_date).exists():
            return False
        path = _plate_path(root, plate, query_date, trial=False)
        if not path.is_file():
            return False
        if rows_dir is not None:
            rows_dir = rows_dir.parent
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and not doc.get("daily_trial"):
            return False
        if crawl_incomplete(doc) or doc["查询日"] != query_date or doc.get("板块") != f"{plate.district_name} {plate.name}":
            raise ValueError("JSON 不完整或板块、查询日不符")
        if rows_dir is not None:
            records = read_row_archive(archive_path(rows_dir, plate.slug, query_date))
            counts = Counter(row["窗口"] for row in records)
            expected = Counter({key: doc["板块层"].get(key) for key in ("近1个月", "前2个月")})
            if not counts["前2个月"] or counts != expected:
                raise ValueError("TSV 窗口行数与 JSON 不符")
    except (OSError, ValueError) as exc:
        log(f"{plate.name} {query_date} 产出不完整，补抓（{exc}）。")
        return False
    files = "JSON 和逐套 TSV" if rows_dir is not None else "JSON"
    log(f"{plate.name} {query_date} {files} 已校验，跳过。")
    return True


def _write_plate_document(root: Path, plate: Plate, document: dict, *, dry_run: bool, log) -> bool:
    rendered = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    log(format_summary(document))
    # A missing approved row (前 2 个月为 0, or the 小区 was not counted) is
    # neutral for later 预警复核. Still write the plate file so the crawl is saved.
    if dry_run:
        log(rendered)
        return False
    path = _plate_path(root, plate, document["查询日"], trial=bool(document.get("daily_trial")))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(rendered, encoding="utf-8")
        tmp.replace(path)
        if path.read_text(encoding="utf-8") != rendered:
            raise ValueError("回读内容不一致")
    except (OSError, ValueError) as exc:
        raise ValueError(f"JSON 写入或校验失败，未写逐套 TSV（{path}）：{exc}") from exc
    log(f"{plate.name} JSON 已写入并校验：{path}")
    return True


def _stamp_text(stamp: dt.datetime | None) -> str:
    if stamp is None:
        return "未知"
    return stamp.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def window_timing(cp_1m: Checkpoint | None, cp_3m: Checkpoint | None) -> str | None:
    """Both windows' start and save times, for messages. None without checkpoints."""
    if cp_1m is None or cp_3m is None or cp_1m.saved_at is None or cp_3m.saved_at is None:
        return None
    return (
        f"1个月 开始 {_stamp_text(cp_1m.started_at)}、保存 {_stamp_text(cp_1m.saved_at)}；"
        f"3个月 开始 {_stamp_text(cp_3m.started_at)}、保存 {_stamp_text(cp_3m.saved_at)}"
    )


def check_window_span(plate: Plate, cp_1m: Checkpoint | None, cp_3m: Checkpoint | None) -> None:
    """Refuse a 1-month / 3-month pair that was not read in one sitting.

    The prefix check assumes both windows show the same moment. Listings added or
    withdrawn between them make it fail (万里 2026-12-13: 12 hours apart) or, worse,
    pass on a shifted boundary. The check itself is never loosened; the pair has to
    be read again together.
    """
    timing = window_timing(cp_1m, cp_3m)
    if timing is None:
        return
    first = cp_1m.started_at or cp_1m.saved_at
    last = cp_3m.saved_at
    span = last - first
    if span <= MAX_WINDOW_SPAN:
        return
    hours = span.total_seconds() / 3600
    limit = MAX_WINDOW_SPAN.total_seconds() / 3600
    raise WindowsOutOfSync(
        f"1个月 和 3个月 不是同一段时间抓的：{timing}，前后跨 {hours:.1f} 小时，超过 {limit:g} 小时。"
        "这期间挂牌会新增或下架，两个窗口对不上，不做前缀校验，也不写文件。"
        f"需要两个窗口一起重抓：保留原查询日和运行模式，用 --no-resume --plates {plate.id or 'district'} 重跑这个板块。"
    )


def _write_with_history(
    root: Path,
    plate: Plate,
    document: dict,
    one_month: list[ListingRow],
    three_month: list[ListingRow],
    query_date: str,
    rows_dir: Path | None,
    *,
    dry_run: bool,
    daily_trial: bool,
    log,
) -> tuple[bool, bool]:
    """Return whether JSON was written and whether the requested archive succeeded."""
    if daily_trial:
        document["daily_trial"] = True
    last_rows, prev_rows = split_by_prefix(one_month, three_month)
    if rows_dir is not None:
        attach_history(document, rows_dir, plate.slug, query_date, last_rows, prev_rows,
                       log=log, snapshot_dir=None if daily_trial else root / LISTINGS_DIR)
        if "跨快照" not in document:
            log(f"{plate.name}：本机没有更早的逐套存档，只用单次快照的规则。")
    wrote = _write_plate_document(root, plate, document, dry_run=dry_run, log=log)
    if wrote and rows_dir is not None:
        path = archive_path(rows_dir, plate.slug, query_date)
        try:
            write_row_archive(rows_dir, plate.slug, query_date, last_rows, prev_rows)
            if read_row_archive(path) != archive_records(last_rows, prev_rows):
                raise ValueError("回读内容不一致")
            log(f"{plate.name} 逐套 TSV 已写入并校验（只在本机）：{path}")
        except (OSError, ValueError) as exc:
            log(f"{plate.name} 逐套 TSV 写入或校验失败（{path}：{exc}），JSON 已写入，逐套存档不完整。")
            return wrote, False
    return wrote, True


def crawl_plates(
    root: Path,
    source,
    plates: list[Plate],
    *,
    policy: WaitPolicy,
    query_date: str,
    dry_run: bool = False,
    daily_trial: bool = False,
    checkpoint_dir: Path | None = None,
    no_resume: bool = False,
    page_interval: float = PAGE_INTERVAL,
    rows_dir: Path | None = None,
    log=print,
) -> tuple[int, bool]:
    """Crawl and write plate documents with an already started source.

    The second value is True when any plate file was written. With rows_dir,
    each written plate also gets a local per-listing archive there.
    """
    failed = False
    written = archived = 0
    checkpoints: dict[tuple[str, str], Checkpoint] = {}
    if checkpoint_dir is not None:
        Path(checkpoint_dir).mkdir(parents=True, exist_ok=True)

    if len(plates) > 1:
        log(f"计划：{len(plates)} 个板块 × (1个月, 3个月)；全部板块逐个按 region=板块id 查询（不是一次全区查询）")
    elif plates and plates[0].id == "":
        log("全区查询（region 为空），本地按小区分组")

    # No eager human gate: the first request tells us whether the session is
    # still verified (a resumed run may need no code at all). A 400/verify answer
    # opens the human gate inside fetch_clear.

    for index, plate in enumerate(plates, start=1):
        log(f"== 板块 {index}/{len(plates)} {plate.name}（region={plate.id or '空'}）==")
        cp_1m = None
        cp_3m = None
        if checkpoint_dir is not None:
            cp_1m = Checkpoint(Path(checkpoint_dir), query_date=query_date, plate=plate, time_label="1个月")
            cp_3m = Checkpoint(Path(checkpoint_dir), query_date=query_date, plate=plate, time_label="3个月")
            checkpoints[(plate.slug, "1个月")] = cp_1m
            checkpoints[(plate.slug, "3个月")] = cp_3m
            if no_resume:
                cp_1m.discard()
                cp_3m.discard()
        try:
            source.set_plate(plate)
            one_month = collect_query(
                source,
                "1个月",
                policy,
                page_interval=page_interval,
                log=log,
                plate_name=plate.name,
                checkpoint=cp_1m,
            )
            policy.sleep(2.0)
            three_month = collect_query(
                source,
                "3个月",
                policy,
                page_interval=page_interval,
                log=log,
                plate_name=plate.name,
                checkpoint=cp_3m,
            )
            check_window_span(plate, cp_1m, cp_3m)
            # Replaying two complete checkpoints must retain the original fetch time.
            finished = max(
                (cp.saved_at for cp in (cp_1m, cp_3m) if cp and cp.saved_at),
                default=dt.datetime.now(SHANGHAI),
            )
            try:
                document = build_signal(
                    one_month,
                    three_month,
                    query_date=query_date,
                    plate=plate,
                    approved=approved_names(root, slug=plate.slug),
                    announced=announced_names(root, plate.slug),
                )
            except PrefixError as exc:
                timing = window_timing(cp_1m, cp_3m)
                if timing is None:
                    raise
                raise PrefixError(f"{exc}（{timing}）") from exc
            document["crawled_at"] = finished.astimezone(SHANGHAI).isoformat(timespec="seconds")
            log(f"{plate.name} 查询日 {query_date}，抓取完成 {document['crawled_at']}")
            wrote, archive_ok = _write_with_history(
                root, plate, document, one_month, three_month, query_date, rows_dir,
                dry_run=dry_run, daily_trial=daily_trial, log=log,
            )
            if wrote:
                written += 1
                if rows_dir is not None and archive_ok:
                    archived += 1
            if daily_trial and not archive_ok:
                failed = True
            elif wrote:
                if cp_1m is not None:
                    cp_1m.discard()
                if cp_3m is not None:
                    cp_3m.discard()
        except CrawlInterrupted as exc:
            log(f"{plate.name}: {exc}")
            if checkpoint_dir is not None:
                log(f"进度检查点目录：{Path(checkpoint_dir)}")
            rest = [item.name for item in plates[index:]]
            if rest:
                log(f"整个运行停止，后面 {len(rest)} 个板块没有开始：{'、'.join(rest)}。")
            raise
        except SourceBlocked:
            raise
        except (PrefixError, ValueError, SourceError) as exc:
            failed = True
            log(f"{plate.name}: {exc}")
        if index < len(plates):
            policy.sleep(2.0)

    if dry_run:
        log("dry-run: no files written")
    else:
        summary = f"本次写入校验：JSON {written}/{len(plates)}"
        if rows_dir is not None:
            summary += f"，逐套 TSV {archived}/{len(plates)}"
        log(summary)
    if hasattr(source, "auto_refreshes"):
        log(f"本次自动重开查询页 {int(getattr(source, 'auto_refreshes') or 0)} 次（不需要验证码）")
    if hasattr(source, "human_queries"):
        log(f"本次人工验证码 {int(getattr(source, 'human_queries') or 0)} 次")
    return (1 if failed else 0), written > 0


def _flush_print(message: str) -> None:
    print(message, flush=True)


def timestamped(log=None, now=None):
    """Prefix each logged message with Beijing time, so a stall shows in the log itself."""
    sink = _flush_print if log is None or log is print else log
    clock = now or (lambda: dt.datetime.now(SHANGHAI))

    def emit(message: object) -> None:
        stamp = clock().astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
        sink(f"[{stamp}] {message}")

    return emit


def run_listings(
    root: Path,
    *,
    browser: bool = False,
    dry_run: bool = False,
    now: dt.date | None = None,
    fixture_1m: Path | None = None,
    fixture_3m: Path | None = None,
    captcha: str = "exit",
    captcha_timeout: float = 600,
    port: int = 9222,
    profile: Path | None = None,
    launch_browser: bool = True,
    policy: WaitPolicy | None = None,
    plates: str | None = None,
    daily_trial: bool = False,
    no_prune: bool = False,
    source_factory=None,
    checkpoint_dir: Path | None = DEFAULT_CHECKPOINT_DIR,
    no_resume: bool = False,
    page_interval: float = PAGE_INTERVAL,
    rows_dir: Path | None = None,
    log=print,
) -> int:
    """rows_dir: local per-listing archive. --browser defaults to ~/.huchai/listings-rows;
    fixture replay archives only when rows_dir is given."""
    root = Path(root).resolve()
    if captcha not in {"wait", "exit"}:
        raise ValueError("captcha 只能是 wait 或 exit")
    if (fixture_1m is None) ^ (fixture_3m is None):
        raise ValueError("回放需要同时给出 --fixture-1m 和 --fixture-3m")
    if fixture_1m is not None and browser:
        raise ValueError("不要同时使用 --browser 和 fixture")

    if not browser and fixture_1m is None:
        raise ValueError(
            "加 --browser 在本机 Chrome 里读挂牌，或用 --fixture-1m 和 --fixture-3m 回放已保存的页面。"
        )
    targets = resolve_plates(plates, daily_trial=daily_trial)
    if fixture_1m is not None and len(targets) != 1:
        raise ValueError("fixture 回放只支持一个板块，请用 --plates 指定一个板块 id")
    if browser:
        log = timestamped(log)
        if rows_dir is None:
            rows_dir = DEFAULT_ROWS_DIR
    query_date = (now or dt.datetime.now(SHANGHAI).date()).isoformat()
    archive = guard_rows_dir(rows_dir, root) if rows_dir is not None else None
    requested = list(dict.fromkeys(targets))

    def report_trial():
        if daily_trial and not dry_run and archive is not None:
            from huchai.listings_daily import write_report

            write_report(root, archive.parent, dt.date.fromisoformat(query_date), requested, log)

    if daily_trial:
        if archive is not None:
            archive /= "daily-trial"
        targets = [p for p in dict.fromkeys(targets) if not _already_complete(root, p, query_date, archive, log)]
        if not targets:
            log(f"{query_date} 日频试跑板块均已完成，无需补抓。")
            report_trial()
            return 0

    if fixture_1m is not None and fixture_3m is not None:
        one_month = load_rows(fixture_1m)
        three_month = load_rows(fixture_3m)
        plate = targets[0]
        document = build_signal(
            one_month,
            three_month,
            query_date=query_date,
            plate=plate,
            approved=approved_names(root, slug=plate.slug),
            announced=announced_names(root, plate.slug),
        )
        wrote, archive_ok = _write_with_history(
            root, plate, document, one_month, three_month, query_date, archive,
            dry_run=dry_run, daily_trial=daily_trial, log=log,
        )
        if not dry_run and wrote and not daily_trial:
            _regenerate_site_data(root, log, no_prune=no_prune)
        elif dry_run:
            log("dry-run: no files written")
        if archive_ok:
            report_trial()
        return 1 if daily_trial and not archive_ok else 0

    refuse_in_ci()
    require_visible_desktop()
    chosen = policy or WaitPolicy(mode=captcha, timeout=captcha_timeout)
    if chosen.mode != captcha or chosen.timeout != captcha_timeout:
        chosen = replace(chosen, mode=captcha, timeout=captcha_timeout)
    if chosen.prompt is _prompt:
        chosen = replace(chosen, prompt=log)

    maker = source_factory or (lambda: ChromeListingSource(port=port, profile=profile, launch_browser=launch_browser))
    source = maker()
    if hasattr(source, "log"):
        source.log = log
    code = 0
    wrote_any = False
    try:
        source.start(chosen)
        real_checkpoint_dir = DEFAULT_CHECKPOINT_DIR if checkpoint_dir is None else Path(checkpoint_dir).expanduser()
        if daily_trial:
            real_checkpoint_dir /= "daily-trial"
        code, wrote_any = crawl_plates(
            root,
            source,
            targets,
            policy=chosen,
            query_date=query_date,
            dry_run=dry_run,
            daily_trial=daily_trial,
            checkpoint_dir=real_checkpoint_dir,
            no_resume=no_resume,
            page_interval=page_interval,
            rows_dir=archive,
            log=log,
        )
    except SourceBlocked:
        source.leave_open = True
        raise
    finally:
        if not getattr(source, "leave_open", False):
            source.close()

    report_trial()
    if not dry_run and wrote_any and not daily_trial:
        _regenerate_site_data(root, log, no_prune=no_prune)
    return code


def _regenerate_site_data(root: Path, log, *, no_prune: bool = False) -> None:
    """Any written plate file refreshes site/tiers/data.json and the reports."""
    from huchai.listings_prune import apply_review
    from huchai.volume import write_volume_artifacts

    if no_prune:
        log("跳过已核小区自动复核，不写 approved.json。")
    else:
        apply_review(root, dry_run=False, log=log)
    data_path, report_path = write_volume_artifacts(root)
    log(str(data_path))
    log(str(report_path))
    log(str(root / "samples" / "m2" / "listing_backtest.md"))
    document = json.loads(data_path.read_text(encoding="utf-8"))
    log(alert_summary_line(document.get("挂牌预警") or {}))


__all__ = [
    "APPROVAL_FILE",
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
