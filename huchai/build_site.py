"""Assemble the static site into a directory GitHub Pages can publish."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from huchai.series import rebuild_latest
from huchai.signals import signals_document
from huchai.snapshot import dump, history_paths, index_document, load_history, validate_snapshot
from huchai.volume import build_document, dump_text

SITE_FILES = ("index.html", "app.js", "styles.css")


def build_site(root: Path, out: Path) -> Path:
    root = root.resolve()
    out = out.resolve()
    if out == root or out in root.parents:
        raise ValueError(f"refusing to build into {out}")
    latest = rebuild_latest(root)
    validate_snapshot(latest)
    latest_text = dump(latest)
    if (root / "fangdi.json").read_text(encoding="utf-8") != latest_text:
        print(
            "warning: fangdi.json 与 snapshots/ 重建结果不一致，站点使用重建结果。"
            "请运行 python3 -m huchai rebuild 并提交。",
            file=sys.stderr,
        )
    snapshots = load_history(root)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    site = root / "site"
    for name in SITE_FILES:
        shutil.copyfile(site / name, out / name)
    (out / "fangdi.json").write_text(latest_text, encoding="utf-8")
    # Keep the archived bytes exactly, including the latest hand snapshot.
    snapshot_dir = out / "snapshots"
    snapshot_dir.mkdir()
    for path in history_paths(root):
        shutil.copyfile(path, snapshot_dir / path.name)
    (snapshot_dir / "index.json").write_text(dump(index_document(snapshots)), encoding="utf-8")
    (out / "signals.json").write_text(dump(signals_document(snapshots)), encoding="utf-8")
    tiers = out / "tiers"
    tiers.mkdir()
    shutil.copyfile(site / "tiers" / "index.html", tiers / "index.html")
    (tiers / "data.json").write_text(dump_text(build_document(root)), encoding="utf-8")
    if (site / "daily/index.html").exists():
        daily = out / "daily"
        daily.mkdir()
        shutil.copyfile(site / "daily/index.html", daily / "index.html")
        _assert_relative_assets(daily / "index.html")
        (daily / "data.json").write_text(dump({"reports": []}), encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    _assert_relative_assets(out / "index.html")
    _assert_relative_assets(tiers / "index.html")
    return out


def _assert_relative_assets(index_html: Path) -> None:
    text = index_html.read_text(encoding="utf-8")
    for token in ('src="/', "href=\"/", "src='/", "href='/"):
        if token in text:
            raise ValueError(f"{index_html} uses a root-absolute asset path ({token})")
