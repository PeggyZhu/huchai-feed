"""Prepare public aggregates outside the code tree and build a verified release."""
import argparse
import datetime as dt
from pathlib import Path
import re
import shutil
import tempfile

from .build_site import build_site
from .listings_alerts import DEFAULT_ROWS_DIR, guard_rows_dir
from .listings_crawl import SHANGHAI, load_approval, resolve_plates
from .listings_daily import WINDOWS, changes, snapshot
from .listings_prune import protected_names
from .series import rebuild_latest
from .snapshot import assert_preserves, atomic_write, dump, index_document, load_history, load_json

CODE = Path(__file__).resolve().parents[1]
PUBLIC = re.compile(r"fangdi\.json|snapshots/(?:index|\d{4}-\d\d-\d\d)\.json|"
                    r"data/netsign/(?:corrections|backfill-\d{4}-\d\d)\.json|"
                    r"data/listings/(?:approved|[a-z]+-\d{4}-\d\d-\d\d)\.json|daily/\d{4}-\d\d-\d\d\.json")
TAGS = {"新挂集中", "集中消失待核"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def aggregate(root, rows, day, plates):
    rows = guard_rows_dir(rows, root)
    protected = protected_names(load_approval(root))
    report = {"date": day.isoformat(), "plates": []}
    for plate in dict.fromkeys(plates):
        current = snapshot(root, rows, plate, day)
        entry = {"slug": plate.slug, "ready": current is not None, "windows": {}}
        report["plates"].append(entry)
        if not current:
            continue
        for gap in range(1, 15):
            if gap not in WINDOWS and "last" in entry["windows"]:
                continue
            old = snapshot(root, rows, plate, day - dt.timedelta(days=gap))
            if not old:
                continue
            diff = changes(old, current, protected.get(plate.slug, set()))
            alerts = [item for item in diff["明细"] if item["预警"]]
            window = {"gap": gap, "added": diff["新增"], "gone": diff["消失"], "alerts": alerts}
            entry["windows"].setdefault("last", window)
            if gap in WINDOWS:
                entry["windows"][str(gap)] = window
    validate_report(report)
    return report


def validate_report(report):
    require(set(report) == {"date", "plates"}, "日报字段不符")
    date = dt.date.fromisoformat(report["date"])
    require(date.isoformat() == report["date"] and date <= dt.datetime.now(SHANGHAI).date(), "日报日期非法或在未来")
    known = {p.slug for p in resolve_plates("all-known")}
    seen = set()
    def count(n):
        return type(n) is int and 0 <= n <= 1000000
    for plate in report["plates"]:
        require(set(plate) == {"slug", "ready", "windows"} and type(plate["ready"]) is bool, "板块格式错误")
        slug = plate["slug"]
        require(slug in known and slug not in seen, "重复或未知板块")
        seen.add(slug)
        windows = plate["windows"]
        require(isinstance(windows, dict) and (not windows or (plate["ready"] and "last" in windows)), "窗口缺少快照")
        for k, w in windows.items():
            require(set(w) == {"gap", "added", "gone", "alerts"} and count(w["added"]) and count(w["gone"]), "汇总格式错误")
            gap = w["gap"]
            require(type(gap) is int and 1 <= gap <= 14 and (k == "last" or (gap in WINDOWS and str(gap) == k)), "窗口长度错误")
            require(gap >= windows["last"]["gap"] and isinstance(w["alerts"], list), "对照日不一致")
            for item in w["alerts"]:
                require(set(item) == {"小区", "新增", "消失", "净增", "预警"}, "只允许公开小区汇总")
                require(isinstance(item["小区"], str) and 0 < len(item["小区"]) <= 60 and
                        not re.search(r"[<>|\\\x00-\x1f]|\d{8,}", item["小区"]), "小区名称异常")
                require(count(item["新增"]) and count(item["消失"]) and item["净增"] == item["新增"] - item["消失"], "套数异常")
                require(isinstance(item["预警"], list) and item["预警"] and set(item["预警"]) <= TAGS, "提醒类型异常")
            for field, key in (("新增", "added"), ("消失", "gone")):
                require(sum(x[field] for x in w["alerts"]) <= w[key], "明细超出板块汇总")
    require(any(p["ready"] for p in report["plates"]), "所有板块缺测，保留上一版")


def inventory(root):
    paths = set()
    for path in root.rglob("*"):
        name = path.relative_to(root).as_posix()
        if name.split("/")[0] == ".git":
            continue
        require(not path.is_symlink(), "不接受链接 " + name)
        if path.is_dir():
            continue
        require(PUBLIC.fullmatch(name), "数据分支禁止此文件 " + name)
        paths.add(name)
    return paths


def check(root, previous=None):
    paths = inventory(root)
    current = load_json(root / "fangdi.json")
    history = load_history(root)
    require(load_json(root / "snapshots/index.json") == index_document(history), "网签索引不完整")
    require(current == rebuild_latest(root), "网签与快照不一致")
    require(current["asOf"] <= dt.datetime.now(SHANGHAI).date().isoformat(), "网签日期超前")
    require("data/listings/approved.json" in paths, "缺少正式名单")
    dates = []
    for name in sorted(paths):
        if name.startswith("daily/"):
            report = load_json(root / name)
            validate_report(report)
            require(report["date"] == Path(name).stem, "日报文件日期不一致")
            dates.append(report["date"])
        elif name.startswith("data/listings/"):
            require(not load_json(root / name).get("daily_trial"), "试跑数据不能发布")
    require(dates, "没有日报")
    if previous:
        old = inventory(previous)
        require(old <= paths, "缺少历史文件")
        assert_preserves(load_json(previous / "fangdi.json"), current)
        last = max(x for x in old if x.startswith("daily/"))
        for name in paths - old:
            if name.startswith("daily/"):
                require(name > last, "不允许倒填日报")
        for name in old:
            if name.startswith("daily/"):
                before, after = (load_json(folder / name) for folder in (previous, root))
                require(name == last or before == after, "历史日报被冻结")
                good = lambda r: {p["slug"] for p in r["plates"] if p["ready"]}
                require(good(before) <= good(after), "已完成板块不能丢失")
    print(f"网签 {current['asOf']} · 日报 {dates[-1]} · 共 {len(dates)} 期")
    return dates


def publish(root, previous, out):
    dates = check(root, previous)
    dest = out.resolve()
    for path in (root.resolve(), CODE, previous.resolve() if previous else CODE):
        require(dest != path and dest not in path.parents, "输出目录不能覆盖仓库")
    require(root.resolve() not in dest.parents and not (dest / ".git").exists(), "不能向数据目录或仓库根构建")
    assert_preserves(load_json(CODE / "fangdi.json"), load_json(root / "fangdi.json"))
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        for folder in ("site", "samples", "data/prediction"):
            shutil.copytree(CODE / folder, stage / folder)
        for name in inventory(root):
            if name.startswith("daily/"):
                continue
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, stage / name)
        build_site(stage, out)
    bundle = {"asOf": load_json(root / "fangdi.json")["asOf"],
              "labels": {p.slug: f"{p.district_name} {p.name}" for p in resolve_plates("all-known")},
              "reports": [load_json(root / "daily" / f"{date}.json") for date in dates[-31:]]}
    atomic_write(out / "daily/data.json", dump(bundle))


def export(args):
    report = aggregate(args.source, args.rows_dir, args.day, resolve_plates(args.plates, daily_trial=True))
    root = args.live
    require((root / "fangdi.json").is_file(), "请先检出 data-live")
    with tempfile.TemporaryDirectory() as temp:
        stage = Path(temp)
        for name in inventory(root):
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, stage / name)
        target = f"daily/{args.day}.json"
        (stage / "daily").mkdir(exist_ok=True)
        atomic_write(stage / target, dump(report))
        if args.net:
            for pattern in ("fangdi.json", "snapshots/*.json", "data/netsign/*.json"):
                for path in args.net.glob(pattern):
                    rel = path.relative_to(args.net)
                    require(PUBLIC.fullmatch(rel.as_posix()) and not path.is_symlink(), "网签文件名不合法")
                    (stage / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, stage / rel)
        check(stage, root)
        for name in sorted(inventory(stage)):
            path = root / name
            if not path.exists() or path.read_bytes() != (stage / name).read_bytes():
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(path, (stage / name).read_text(encoding="utf-8"))
                print(name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["export", "check", "build"])
    parser.add_argument("--live", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--out", type=Path, default=Path("dist"))
    parser.add_argument("--net", type=Path)
    parser.add_argument("--source", type=Path, default=CODE)
    parser.add_argument("--rows-dir", type=Path, default=DEFAULT_ROWS_DIR)
    parser.add_argument("--day", type=dt.date.fromisoformat, default=dt.datetime.now(SHANGHAI).date())
    parser.add_argument("--plates")
    args = parser.parse_args()
    if args.mode == "export":
        export(args)
    elif args.mode == "check":
        check(args.live, args.previous)
    else:
        publish(args.live, args.previous, args.out)
