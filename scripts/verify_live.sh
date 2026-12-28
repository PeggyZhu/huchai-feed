#!/usr/bin/env bash
# Read-only checkouts. All writes are confined to a new temporary directory.
set -euo pipefail
if [ "$#" -ne 4 ]; then
  echo 'Usage: bash scripts/verify_live.sh SOURCE LIVE NET YYYY-MM-DD' >&2
  exit 2
fi
source_dir=$(cd "$1" && pwd -P)
live=$(cd "$2" && pwd -P)
net=$(cd "$3" && pwd -P)
day=$4
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
temp=$(mktemp -d)
echo "Local preview directory: $temp"
mkdir "$temp/candidate"
for f in fangdi.json snapshots data daily; do cp -R "$live/$f" "$temp/candidate/"; done
python3 -m huchai.live check --live "$live"
python3 -m huchai.live export --strict --live "$temp/candidate" --source "$source_dir" --net "$net" --day "$day"
python3 -m huchai.live build --live "$temp/candidate" --previous "$live" --out "$temp/site"
python3 - "$temp/site" "$day" <<'PY'
from pathlib import Path
import json, sys
root = Path(sys.argv[1])
report = json.loads((root / 'daily/data.json').read_text())['reports'][-1]
if report['date'] != sys.argv[2]:
    raise SystemExit("日报不是指定日期")
for p in report['plates']:
    last = p['windows'].get('last')
    print(p['slug'], "已采集" if p["ready"] else "缺测",
          f"相隔 {last['gap']} 天，新增 {last['added']}，消失 {last['gone']}" if last else "无对照")
if any(root.rglob("*.tsv")) or any(root.rglob("daily-trial")):
    raise SystemExit("发布目录包含不应公开的文件")
if not all(p['ready'] for p in report['plates']):
    raise SystemExit("部分板块缺测，请核对输入存档")
PY
