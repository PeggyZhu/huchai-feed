"""Sourced overrides that win over a stale snapshot row.

``fangdi.json`` is rebuilt from ``snapshots/*.json``. A crawl that recorded
the wrong calendar day therefore comes back on every rebuild unless a
correction record is applied after the union. These records live in
``data/netsign/corrections.json`` and are written by ``huchai correct``,
never by editing ``fangdi.json``.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

from huchai.snapshot import atomic_write, dump, load_json

CORRECTIONS_RELATIVE = Path("data") / "netsign" / "corrections.json"
MOVE_FIELDS = ("area", "amountYuan")


def corrections_path(root: Path) -> Path:
    return root / CORRECTIONS_RELATIVE


def load_corrections(root: Path) -> list[dict]:
    path = corrections_path(root)
    if not path.is_file():
        return []
    document = load_json(path)
    rows = document.get("corrections")
    if not isinstance(rows, list):
        raise ValueError(f"{CORRECTIONS_RELATIVE.as_posix()} 缺少 corrections 数组")
    found = []
    for index, row in enumerate(rows, start=1):
        found.append(_validated(row, index=index))
    return found


def apply_corrections(document: dict, corrections: list[dict], sources: list[dict] | None = None) -> dict:
    """Return a copy of ``document`` with each correction winning for its date."""

    if not corrections:
        return document
    merged = copy.deepcopy(document)
    daily = {row["key"]: row for row in merged["daily"]}
    archives = sources or [document]
    for item in corrections:
        key = item["key"]
        stale = daily.get(key)
        moved = _fields_to_move(item, stale, archives)
        target_key = item.get("moveFieldsTo")
        if target_key and moved:
            target = daily.get(target_key)
            if target is not None:
                for field, value in moved.items():
                    if field not in target:
                        target[field] = value
        row = {
            "key": key,
            "deals": item["deals"],
            "sourced": True,
            "origin": item.get("origin") or "sourced",
            "note": item["note"],
        }
        if item.get("sourceUrl"):
            row["sourceUrl"] = item["sourceUrl"]
        daily[key] = row
    merged["daily"] = [daily[key] for key in sorted(daily)]
    return merged


def upsert_correction(root: Path, record: dict) -> list[dict]:
    """Insert or replace one correction and write the corrections file."""

    validated = _validated(record, index=1)
    existing = load_corrections(root)
    kept = [row for row in existing if row["key"] != validated["key"]]
    kept.append(validated)
    kept.sort(key=lambda row: row["key"])
    path = corrections_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, dump({"corrections": kept}))
    return kept


def run_correct(
    root: Path,
    *,
    trade_date: str,
    deals: int,
    note: str,
    source_url: str,
    move_fields_to: str | None = None,
    replaces_deals: int | None = None,
    dry_run: bool = False,
) -> int:
    from huchai.series import rebuild_latest, run_rebuild
    from huchai.snapshot import validate_snapshot

    root = root.resolve()
    record = {
        "key": trade_date,
        "deals": deals,
        "note": note,
        "sourceUrl": source_url,
        "origin": "sourced",
    }
    if move_fields_to:
        record["moveFieldsTo"] = move_fields_to
        record["moveFields"] = list(MOVE_FIELDS)
    if replaces_deals is not None:
        record["replacesDeals"] = replaces_deals
    print(f"correct {trade_date} deals={deals}")
    if dry_run:
        current = rebuild_latest(root)
        preview = apply_corrections(current, [_validated(record, index=1)], sources=[current])
        print(dump(preview))
        print("dry-run: no files written")
        return 0
    upsert_correction(root, record)
    rebuilt = rebuild_latest(root)
    validate_snapshot(rebuilt)
    return run_rebuild(root)


def _fields_to_move(item: dict, stale: dict | None, sources: list[dict]) -> dict:
    fields = tuple(item.get("moveFields") or MOVE_FIELDS)
    wanted_deals = item.get("replacesDeals")
    donor = None
    if stale is not None and (wanted_deals is None or int(stale["deals"]) == int(wanted_deals)):
        if any(field in stale for field in fields):
            donor = stale
    if donor is None:
        donor = _stale_archive_row(sources, item["key"], wanted_deals, fields)
    if donor is None:
        return {}
    return {field: donor[field] for field in fields if field in donor}


def _stale_archive_row(sources: list[dict], key: str, wanted_deals: int | None, fields: tuple[str, ...]) -> dict | None:
    for document in sources:
        for row in document.get("daily") or []:
            if row.get("key") != key:
                continue
            if wanted_deals is not None and int(row["deals"]) != int(wanted_deals):
                continue
            if any(field in row for field in fields):
                return row
    return None


def _validated(row: object, *, index: int) -> dict:
    if not isinstance(row, dict):
        raise ValueError(f"第 {index} 条更正不是 JSON 对象")
    key = row.get("key") or row.get("date")
    if not isinstance(key, str):
        raise ValueError(f"第 {index} 条更正没有成交日")
    try:
        dt.date.fromisoformat(key)
    except ValueError as exc:
        raise ValueError(f"第 {index} 条更正的成交日无效：{key}") from exc
    deals = row.get("deals")
    if not isinstance(deals, int) or isinstance(deals, bool) or deals < 1:
        raise ValueError(f"第 {index} 条更正的套数必须是正整数")
    note = (row.get("note") or "").strip()
    if not note:
        raise ValueError(f"第 {index} 条更正必须写明注记和来源")
    source_url = (row.get("sourceUrl") or row.get("source_url") or "").strip()
    if not source_url:
        raise ValueError(f"第 {index} 条更正必须给出 sourceUrl")
    cleaned = {
        "key": key,
        "deals": deals,
        "note": note,
        "sourceUrl": source_url,
        "origin": row.get("origin") or "sourced",
    }
    if row.get("moveFieldsTo"):
        target = row["moveFieldsTo"]
        try:
            dt.date.fromisoformat(target)
        except ValueError as exc:
            raise ValueError(f"第 {index} 条更正的 moveFieldsTo 无效：{target}") from exc
        cleaned["moveFieldsTo"] = target
        cleaned["moveFields"] = list(row.get("moveFields") or MOVE_FIELDS)
    if row.get("replacesDeals") is not None:
        replaces = row["replacesDeals"]
        if not isinstance(replaces, int) or isinstance(replaces, bool) or replaces < 1:
            raise ValueError(f"第 {index} 条更正的 replacesDeals 必须是正整数")
        cleaned["replacesDeals"] = replaces
    return cleaned


def read_correction_file(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"更正文件不是合法 JSON：{path.name}") from exc
    if isinstance(payload, dict) and "corrections" in payload:
        rows = payload["corrections"]
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError("一次只写入一条更正")
        payload = rows[0]
    return _validated(payload, index=1)
