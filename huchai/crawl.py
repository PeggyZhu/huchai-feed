"""Crawl one observation and publish it only when the payload is complete."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from huchai.client import UrllibTransport
from huchai.merge import merge_observation
from huchai.parse import parse_observation, payload_has_explicit_date
from huchai.series import rebuild_latest
from huchai.snapshot import assert_preserves, dump, publish_latest, validate_snapshot

SHANGHAI = ZoneInfo("Asia/Shanghai")
# fangdi's yesterday-sell figures refresh around 06:00. Before that, a
# payload with no date is still the previous calendar day's total.
FANGDI_UPDATE_HOUR = 6


def refuse_stale_yesterday(payload: object, clock: dt.datetime | None) -> None:
    """Refuse a dateless 「昨日」 figure before the morning update.

    When the payload names the trade date, that date is used and the clock
    is ignored. Date-only ``--now`` values used by tests skip the clock.
    """

    if clock is None or payload_has_explicit_date(payload):
        return
    local = clock.astimezone(SHANGHAI) if clock.tzinfo else clock.replace(tzinfo=SHANGHAI)
    if local.hour >= FANGDI_UPDATE_HOUR:
        return
    raise ValueError(
        "网上房地产的昨日网签约在每天 06:00（Asia/Shanghai）更新。"
        f"现在是 {local.strftime('%Y-%m-%d %H:%M')}，接口没有给出成交日，"
        "读到的「昨日」仍可能是前天的数字，拒绝写入。"
        "请等页面更新后再抓，或改用 huchai import 录入已核对的日期和套数。"
    )


def crawl_clock(now: dt.date | dt.datetime | None) -> tuple[dt.date, dt.datetime | None]:
    """Return ``(trade calendar day, clock or None)``.

    A live crawl uses the Shanghai clock. A date-only ``now`` is a test
    stand-in and does not trigger the pre-update guard.
    """

    if now is None:
        clock = dt.datetime.now(SHANGHAI)
        return clock.date(), clock
    if isinstance(now, dt.datetime):
        clock = now if now.tzinfo else now.replace(tzinfo=SHANGHAI)
        clock = clock.astimezone(SHANGHAI)
        return clock.date(), clock
    return now, None


def run_crawl(
    root: Path,
    *,
    dry_run: bool = False,
    fixture: Path | None = None,
    now: dt.date | dt.datetime | None = None,
    transport=None,
) -> int:
    root = root.resolve()
    current = rebuild_latest(root)
    validate_snapshot(current)
    today, clock = crawl_clock(now)

    if fixture is not None:
        payload = json.loads(fixture.read_text(encoding="utf-8"))
        print(f"fixture {fixture}")
    else:
        client = transport or UrllibTransport()
        payload = client.fetch_yesterday()

    refuse_stale_yesterday(payload, clock)
    observation = parse_observation(payload, today=today)
    area = "—" if observation.area is None else observation.area
    print(f"observation {observation.date} deals={observation.deals} area={area}")

    merged, changed = merge_observation(current, observation, updated=today.isoformat())
    if not changed:
        print("unchanged")
        return 0
    assert_preserves(current, merged)
    validate_snapshot(merged)
    print(f"changed asOf {current['asOf']} → {merged['asOf']}")
    if dry_run:
        print(dump(merged))
        print("dry-run: no files written")
        return 0

    publish_latest(root, merged)
    print(f"wrote fangdi.json and snapshots/{merged['updated']}.json")
    return 0
