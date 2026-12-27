# 每日异动发布与回退

## 试运行

云机和 Mac 分别以独立目录检出 codex-local 和 data-live。不要切换运行中的抓取工作区。用 Python 3.11 及以上，在 codex-local 根目录执行以下命令。SOURCE 是含试跑 JSON 的仓库，NET 是含正式网签和快照的仓库。逐套 TSV 默认从当前用户的 ~/.huchai/listings-rows 读取。试跑 JSON 需与 TSV 对应，优先读取各自的 daily-trial 子目录。旧目录中的试跑文件也可读取。

```bash
python3 -m unittest discover -s tests
node tests/month_estimate.test.js
bash scripts/verify_live.sh "$SOURCE" "$LIVE" "$NET" 2026-12-27
```

最后一条只写临时副本。连续两到三天使用对应查询日平行比较，确认日频工作区、正式站点和已核名单没有变化。不得向公开仓库上传 TSV、原始试跑 JSON、凭据、检查点或调试日志。

## 切换条件

先确认调度器指向独立的、已验证的生产代码和最新的正式网签目录。合并前将 main 新增数据同步入 data-live，核对没有倒退。正式切换前不要开启仓库变量 HUCHAI_LIVE，不要改云机现有写入目标。合并本身不会切换数据源。

获准上线后，停止原先直接推送 main 的网签任务，保留本机抓取，避免双写。新调度器在任一任务结束后即可串行发布，两个来源不得并发写同一检出。LIVE 是只含公开汇总的独立 data-live checkout，代码和私有存档均不在该目录。使用同一个查询日完成跨午夜补抓；五板块计划固定为光新、真如、曹杨、彭浦、曲阳。--plates 只选择本次读取的板块，未完成的计划板块仍计入分母。额外板块加入当日计划。

网签单独完成时加 `--net-only --net "$NET"`，只发挂牌时省略 `--net "$NET"`。联合导出有一个来源失败时会在标准错误输出警告，保留该来源旧数据并允许另一个来源发布。全部失败则非零退出、不写入。调度器应记录警告并补跑。验收脚本用 `--strict`，任一来源失败即停止。

同日补抓保留已完成的板块、3/7/14 天窗口及已有对照。较上次可以改用更近的对照日。同一窗口数值或预警冲突时，拒绝本次挂牌更新，核实原始存档后通过独立的纠错审查处理，不自动覆盖。

```bash
set -eu
test "$(git -C "$LIVE" symbolic-ref --short HEAD)" = data-live
test -z "$(git -C "$LIVE" status --porcelain)"
git -C "$LIVE" pull --ff-only origin data-live
python3 -m huchai.live export --source "$SOURCE" --net "$NET" --live "$LIVE" --day "$DAY"
python3 -m huchai.live build --live "$LIVE" --out "$(mktemp -d)/site"
git -C "$LIVE" add -- fangdi.json snapshots data/netsign
if test -f "$LIVE/daily/$DAY.json"; then
  git -C "$LIVE" add -- "daily/$DAY.json"
fi
if ! git -C "$LIVE" diff --cached --quiet; then
  git -C "$LIVE" commit -m "发布 $DAY 日频汇总和网签"
  git -C "$LIVE" push origin HEAD:data-live
fi
```

正式板块快照和 approved.json 延续人工审核，单独更新 data-live 下的 data/listings。日频导出不会复制或更改它们。只授予调度器工作所需权限。禁止强推。冲突或校验错误应保留现场、通知维护人，不自动清空目录。

确认数据和代码版本后，将 GitHub Actions 仓库变量 HUCHAI_LIVE 设为 true，手动从 main 触发 pages 首次构建。开启后旧 refresh 工作流不再运行，Pages 在北京时间 11:17、15:17、23:17 计划读取数据，也可手动触发。GitHub 排队可能造成延迟。数据分支自身不携带工作流，部署仅使用 main 的代码。未开启时仍使用 main 自带数据。

## 监控和回退

核对 /daily/ 的最新查询日、已采集及可比较板块，/tiers/ 的正式评级以及首页网签日期。较上次采用最近 14 天内的可用快照，固定窗口不插值。超过一天未更新页面显示提醒；没有离线主动推送。提醒按小区统计，无法仅凭挂牌变化判断征收。

构建失败不会部署。数据有误时先停止自动写入，通过新提交纠正并重建。紧急切回 main 需先核对 main 数据日期，停掉新调度写入，关闭 HUCHAI_LIVE 后手工重跑 pages，注意旧 refresh 将恢复运行。若两种数据源均不可靠，保持上一次成功部署。
