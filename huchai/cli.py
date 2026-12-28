"""Command line for crawling, building, and previewing."""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import http.server
import sys
from pathlib import Path

from huchai.build_site import build_site
from huchai.cdp import CdpError
from huchai.corrections import run_correct
from huchai.crawl import run_crawl
from huchai.errors import SourceBlocked, SourceError
from huchai.ingest import run_import
from huchai.notices.run import run_notices
from huchai.series import run_rebuild
from huchai.volume import write_volume_artifacts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="huchai", description="沪拆信号：上海二手房网签快照")
    sub = parser.add_subparsers(dest="command", required=True)

    crawl = sub.add_parser("crawl", help="抓取昨日二手房网签，有变化才写入快照")
    crawl.add_argument("--root", type=Path, default=Path("."))
    crawl.add_argument("--dry-run", action="store_true", help="请求并打印结果，不写文件")
    crawl.add_argument("--fixture", type=Path, help="用本地 JSON 代替网络请求")
    crawl.add_argument(
        "--now",
        help="抓取时刻，上海日期 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM；默认是现在。只给日期时不按 06:00 拒绝",
    )
    crawl.add_argument(
        "--browser",
        action="store_true",
        help="用本机 Chrome 里已经过验证的会话去读，不在 CI 里跑",
    )
    crawl.add_argument("--port", type=int, default=9222, help="--browser 用的调试端口，默认 9222")
    crawl.add_argument(
        "--profile",
        type=Path,
        default=None,
        help="--browser 用的 Chrome profile 目录，默认 ~/.huchai/chrome-profile",
    )
    crawl.add_argument(
        "--login-timeout",
        type=float,
        default=300,
        help="--browser 等你过验证的秒数，默认 300",
    )
    crawl.add_argument("--no-launch", action="store_true", help="--browser 时不自动启动 Chrome")
    crawl.add_argument(
        "--page-url",
        default=None,
        help="--browser 用的频道页地址，默认是网上房地产官方页；只在自测时改",
    )
    crawl.add_argument(
        "--api-url",
        default=None,
        help="--browser 用的昨日成交接口，默认是网上房地产官方接口；只在自测时改",
    )

    incoming = sub.add_parser("import", help="用维护者录入的套数或 JSON 更新快照，不访问源站")
    incoming.add_argument("--root", type=Path, default=Path("."))
    incoming.add_argument("--dry-run", action="store_true", help="打印将写入的快照，不写文件")
    incoming.add_argument("--now", help="写入日，上海日期 YYYY-MM-DD；默认是今天")
    incoming.add_argument("--deals", type=int, help="成交套数")
    incoming.add_argument("--date", help="成交日 YYYY-MM-DD。和 --deals 一起用，不会默认成昨天")
    incoming.add_argument("--area", type=float, help="成交面积（平方米），可省略")
    incoming.add_argument("--file", type=Path, help="JSON：单日、数组，或带 daily/days/observations 的快照")
    incoming.add_argument("--month", help="完整月 YYYY-MM。和 --deals 一起用，写入 sourced 完整月，不加 partial")
    incoming.add_argument("--yoy", type=float, help="完整月同比（百分比数字，例如 15.5），可省略")
    incoming.add_argument("--note", help="注记：完整月必填；单日媒体回补时写口径和来源")
    incoming.add_argument("--source-url", dest="source_url", help="单日来源链接。和 --note 一起用")
    incoming.add_argument(
        "--origin",
        choices=("manual", "sourced"),
        help="单日 origin。媒体回补用 sourced；默认在带注记或来源链接时为 sourced，否则为 manual",
    )

    correct = sub.add_parser(
        "correct",
        help="写入一条有来源的单日更正。重建时覆盖快照里的旧值，不手改 fangdi.json",
    )
    correct.add_argument("--root", type=Path, default=Path("."))
    correct.add_argument("--dry-run", action="store_true", help="打印将写入的结果，不写文件")
    correct.add_argument("--date", required=True, help="要更正的成交日 YYYY-MM-DD")
    correct.add_argument("--deals", type=int, required=True, help="更正后的套数")
    correct.add_argument("--note", required=True, help="注记，写明错因和来源")
    correct.add_argument("--source-url", dest="source_url", required=True, help="来源链接")
    correct.add_argument(
        "--move-fields-to",
        dest="move_fields_to",
        help="把旧行的面积、金额改记到这一天（错日抓取时用）",
    )
    correct.add_argument(
        "--replaces-deals",
        dest="replaces_deals",
        type=int,
        help="旧行套数。用来从历史快照找回面积和金额",
    )

    rebuild = sub.add_parser("rebuild", help="从 snapshots/*.json 重新生成 fangdi.json（逐日取最新快照），不访问源站")
    rebuild.add_argument("--root", type=Path, default=Path("."))
    rebuild.add_argument("--check", action="store_true", help="只检查 fangdi.json 是否与重建结果一致，不一致退出 1")
    rebuild.add_argument("--dry-run", action="store_true", help="打印重建结果，不写文件")

    build = sub.add_parser("build", help="生成 dist/ 静态站点")
    build.add_argument("--root", type=Path, default=Path("."))
    build.add_argument("--out", type=Path, default=Path("dist"))

    preview = sub.add_parser("preview", help="生成并在本机预览")
    preview.add_argument("--root", type=Path, default=Path("."))
    preview.add_argument("--port", type=int, default=8765)

    notices = sub.add_parser("notices", help="抓取公开征收公告，写出不公开的 M2 样本")
    notices.add_argument("--root", type=Path, default=Path("."))
    notices.add_argument("--out", type=Path, default=Path("samples/m2"))
    notices.add_argument("--since", help="窗口起日 YYYY-MM-DD，默认今天往前 24 个月")
    notices.add_argument("--until", help="窗口止日 YYYY-MM-DD，默认今天")
    notices.add_argument("--interval", type=float, default=1.2, help="请求间隔秒数")

    volume = sub.add_parser("volume", help="从贝壳套数和 M2 样本生成小区页数据与回测")
    volume.add_argument("--root", type=Path, default=Path("."))

    listings = sub.add_parser(
        "listings",
        help="用本机可见 Chrome 读上海各区板块挂牌增速；不在 CI 里跑，不过验证码",
    )
    listings.add_argument("--root", type=Path, default=Path("."))
    listings.add_argument("--dry-run", action="store_true", help="读完并打印，不写文件，也不跑 volume")
    listings.add_argument(
        "--browser",
        action="store_true",
        help="用本机可见 Chrome 读取。和网签共用 profile，不在 CI 里跑",
    )
    listings.add_argument("--now", help="查询日，上海日期 YYYY-MM-DD；默认是今天")
    listings.add_argument("--port", type=int, default=9222, help="--browser 用的调试端口，默认 9222")
    listings.add_argument("--profile", type=Path, default=None, help="Chrome profile，默认 ~/.huchai/chrome-profile")
    listings.add_argument("--no-launch", action="store_true", help="--browser 时不自动启动 Chrome")
    listings.add_argument(
        "--captcha",
        choices=("wait", "exit"),
        default="exit",
        help="exit（默认）首次被拒或遇到人机验证立即停止并截图，不重试；wait 允许自动重开查询页最多 3 次并等待人工验证",
    )
    listings.add_argument(
        "--captcha-timeout",
        type=float,
        default=600,
        help="--captcha wait 最多等多少秒，默认 600。超时后停并留下截图",
    )
    listings.add_argument(
        "--plates",
        help="默认曹杨，日频默认光新、真如、曹杨、彭浦、曲阳。逗号分隔 id 或 slug，all 为普陀 9 个，all-known 为全部 11 个，district 为普陀全区",
    )
    listings.add_argument(
        "--daily-trial", action="store_true",
        help="日频试跑，只补同一查询日未完成的板块。写入 daily-trial 子目录，不更新页面、回测、正式预警或 approved.json",
    )
    listings.add_argument("--no-prune", action="store_true", help="本次跳过已核小区自动复核，不写 approved.json")
    listings.add_argument("--checkpoint-dir", type=Path, default=None, help="检查点目录，默认 ~/.huchai/listings-checkpoints")
    listings.add_argument("--no-resume", action="store_true", help="丢弃检查点重抓，日频试跑仍跳过已完成板块")
    listings.add_argument("--page-interval", type=float, default=1.0, help="翻页间隔秒数，默认 1.0")
    listings.add_argument("--fixture-1m", type=Path, help="已保存的 1 个月 HTML/JSON/TSV，不访问网络")
    listings.add_argument("--fixture-3m", type=Path, help="已保存的 3 个月 HTML/JSON/TSV，不访问网络")
    listings.add_argument(
        "--rows-dir",
        type=Path,
        default=None,
        help="逐套存档目录（只存本机，不能在仓库里）。--browser 默认 ~/.huchai/listings-rows；回放只在给出时存档",
    )

    daily = sub.add_parser("listings-daily", help="从本机逐套存档生成独立的 3/7/14 天挂牌观察报告")
    daily.add_argument("--root", type=Path, default=Path("."))
    daily.add_argument("--rows-dir", type=Path)
    daily.add_argument("--now", help="查询日 YYYY-MM-DD，默认上海今天")
    daily.add_argument("--plates", default="all-known", help="id 或 slug 列表，all 为普陀九板块，默认 all-known 全部十一板块")

    prune = sub.add_parser(
        "listings-prune",
        help="按已保存的挂牌预警走势复核已核小区：降温观察、预警消退自动移除。不访问源站",
    )
    prune.add_argument("--root", type=Path, default=Path("."))
    prune.add_argument("--dry-run", action="store_true", help="只打印复核结果，不写 approved.json，也不重生成小区页")

    browser = sub.add_parser(
        "browser-login",
        help="打开本机 Chrome，过一次验证并把会话留在 profile 里；只在本地用",
    )
    browser.add_argument("--port", type=int, default=9222)
    browser.add_argument("--profile", type=Path, default=None)
    browser.add_argument("--login-timeout", type=float, default=300)

    args = parser.parse_args(argv)
    try:
        if args.command == "crawl":
            today = _parse_now(args.now)
            transport = None
            if args.browser:
                from huchai.browser import DEFAULT_PROFILE, BrowserTransport

                transport = BrowserTransport(
                    port=args.port,
                    profile=args.profile or DEFAULT_PROFILE,
                    login_timeout=args.login_timeout,
                    auto_launch=not args.no_launch,
                    page_url=args.page_url,
                    api_url=args.api_url,
                )
            return run_crawl(
                args.root,
                dry_run=args.dry_run,
                fixture=args.fixture,
                now=today,
                transport=transport,
            )
        if args.command == "import":
            today = dt.date.fromisoformat(args.now) if args.now else None
            return run_import(
                args.root,
                dry_run=args.dry_run,
                now=today,
                deals=args.deals,
                trade_date=args.date,
                area=args.area,
                file=args.file,
                month=args.month,
                yoy=args.yoy,
                note=args.note,
                source_url=args.source_url,
                origin=args.origin,
            )
        if args.command == "correct":
            return run_correct(
                args.root,
                trade_date=args.date,
                deals=args.deals,
                note=args.note,
                source_url=args.source_url,
                move_fields_to=args.move_fields_to,
                replaces_deals=args.replaces_deals,
                dry_run=args.dry_run,
            )
        if args.command == "rebuild":
            return run_rebuild(args.root, check=args.check, dry_run=args.dry_run)
        if args.command == "build":
            print(build_site(args.root, args.out))
            return 0
        if args.command == "notices":
            since = dt.date.fromisoformat(args.since) if args.since else None
            until = dt.date.fromisoformat(args.until) if args.until else None
            return run_notices(args.root, args.out, since=since, until=until, interval=args.interval)
        if args.command == "volume":
            data_path, report_path = write_volume_artifacts(args.root)
            print(data_path)
            print(report_path)
            return 0
        if args.command == "listings-daily":
            from huchai.listings_alerts import DEFAULT_ROWS_DIR, guard_rows_dir
            from huchai.listings_crawl import SHANGHAI, resolve_plates
            from huchai.listings_daily import write_report

            date = dt.date.fromisoformat(args.now) if args.now else dt.datetime.now(SHANGHAI).date()
            rows = guard_rows_dir(args.rows_dir or DEFAULT_ROWS_DIR, args.root)
            write_report(args.root, rows, date, resolve_plates(args.plates))
            return 0
        if args.command == "listings":
            from huchai.listings_crawl import run_listings

            today = dt.date.fromisoformat(args.now) if args.now else None
            return run_listings(
                args.root,
                browser=args.browser,
                dry_run=args.dry_run,
                now=today,
                fixture_1m=args.fixture_1m,
                fixture_3m=args.fixture_3m,
                captcha=args.captcha,
                captcha_timeout=args.captcha_timeout,
                port=args.port,
                profile=args.profile,
                launch_browser=not args.no_launch,
                plates=args.plates,
                daily_trial=args.daily_trial,
                no_prune=args.no_prune,
                checkpoint_dir=args.checkpoint_dir,
                no_resume=args.no_resume,
                page_interval=args.page_interval,
                rows_dir=args.rows_dir,
            )
        if args.command == "listings-prune":
            from huchai.listings_prune import apply_review

            plan = apply_review(args.root, dry_run=args.dry_run)
            if not args.dry_run and plan.get("写入"):
                data_path, report_path = write_volume_artifacts(args.root)
                print(data_path)
                print(report_path)
            return 0
        if args.command == "browser-login":
            from huchai.browser import DEFAULT_PROFILE, login

            return login(
                port=args.port,
                profile=args.profile or DEFAULT_PROFILE,
                timeout=args.login_timeout,
            )
        return _preview(args.root, args.port)
    except SourceBlocked as exc:
        print(exc, file=sys.stderr)
        return 2
    except CdpError as exc:
        print(f"浏览器调试接口出错：{exc}", file=sys.stderr)
        return 1
    except (SourceError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _parse_now(value: str | None) -> dt.date | dt.datetime | None:
    if not value:
        return None
    text = value.strip().replace(" ", "T")
    if "T" in text:
        parsed = dt.datetime.fromisoformat(text)
        return parsed
    return dt.date.fromisoformat(text)


def _preview(root: Path, port: int) -> int:
    out = build_site(root, root / "dist")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(out))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    print(f"http://127.0.0.1:{port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
