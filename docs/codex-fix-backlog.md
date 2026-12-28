# Codex 待修问题清单（huchai-feed）

最后更新：2026-12-27（Asia/Shanghai）
说明：本清单汇总网签调度器故障、12-25 日频试跑暴露的历史问题，以及 12-27 新增静安区彭浦板块、虹口区曲阳板块试跑过程中发现的报错与限制，供后续统一交给 Codex 修复。

## 本地修复及复验说明（2026-12-27）

- 第 1 项，仓库内 Chrome 启动器已加入 Linux 显示器预检及本机残留锁检查。外部 scheduler.py、ffmpeg 不在仓库，需在云机复验。原记录为故障发生时状态，main 已在 5d94939 补录 12-26 数据，避免重复导入。
- 第 2、3、8 项，日频快照、TSV、检查点和报告独立存放。旧版带 daily_trial 标记的文件也不进入正式信号。按查询日间隔确认和回落，已核名单保护 14 天，后续每隔至少 7 天凭实际有效快照计一次。
- 第 4 项，五板块配置已随 529da6f 提交。旧版带试跑标记的完整同日 JSON/TSV 可继续跳过，跨区校验按所属区执行。
- 第 5、6 项，小区和片区核验动作按所属区生成，统一使用区名加板块名。
- 第 7 项，日频默认光新、真如、曹杨、彭浦、曲阳。all 保留普陀九板块，all-known 包含全部十一个。正式默认仍为曹杨。

### 云机验证

先备份工作区未提交产物，在干净工作区快进更新。不要把 TSV、浏览器配置或本机报告提交到 Git。调度器可在仓库根目录运行下列命令，使用相同环境启动 Chrome 和截图进程：

```bash
export HUCHAI_DISPLAYS=:3,:1
chosen=$(python3 -m huchai.desktop) || exit 1
export DISPLAY="$chosen"
python3 -m huchai crawl --browser --login-timeout 30 --dry-run
```

需要 xdpyinfo 或 xset。优先使用可连接的 DISPLAY，失效后依指定顺序检查，未指定候选时仅探测本用户 Xvfb。只清理本机已退出 PID 且没有同配置进程的锁。不会启动新的 X 服务。单独运行抓取时，自动切换只对 Chrome 子进程生效，截图进程仍应使用上面的预检结果。

用 `python3 -m huchai listings-daily --now 2026-12-27 --plates guangxin,zhenru,caoyang,pengpu,quyang` 离线复算。3/7/14 天只比较准确日期，缺测不补零。

以下保留原始问题记录。

---

## 1. 网签自动调度器启动 Chrome 失败（2026-12-27）

- **发生时间**：2026-12-27 13:03:40（Asia/Shanghai）
- **位置 / 进程**：`/home/box/shared/huchai-wangqian/scheduler.py`（PID 20332）
- **执行命令**：`python3 -m huchai crawl --browser --login-timeout 30 --dry-run`（环境变量 `DISPLAY=:2`）
- **退出码**：`1`
- **直接报错**：
  - Chrome 启动失败：`Missing X server or $DISPLAY`（`ozone_platform_x11.cc:257`、`aura/env.cc:253`）
  - 截图失败（ffmpeg）：`Cannot open display :2`
  - 残留锁文件：`/home/box/.huchai/chrome-profile/SingletonLock`（指向已退出进程 PID `308675`）
- **影响**：`origin/main` 未新增 2026-12-26 网签数据，最新记录停留在 2026-12-26 10:14 录入的 2026-12-25 网签（`c1d486a`）。
- **根因与修复方向**：
  - 当前宿主机可用 Xvfb 为 `:1`（PID 1144）与 `:3`（PID 306839），`:2` 不存在。
  - 调度器应检查目标 `DISPLAY` 是否可用（或自启/切换可用 Xvfb），并在确认无存活 Chrome 进程后清理残留 `SingletonLock`，再执行抓取。

---

## 2. `--daily-trial` 试跑会重写站点与回测文件（2026-12-25 试跑暴露）

- **位置**：`huchai/listings_crawl.py`（`run_listings` -> `_regenerate_site_data`）
- **现象**：`--daily-trial` 跑完后自动调用 `_regenerate_site_data()`，顺带重写 `site/tiers/data.json` 和 `samples/m2/listing_backtest.md`（以及 `samples/m2/volume_backtest.md`），导致：
  1. 页面出现“部分板块是新日期、其余板块是旧日期”的混合状态；
  2. 工作区留下未提交的站点和报告改动。
- **修复方向**：`--daily-trial` 模式下默认不重写 `site/tiers/data.json` 与 `samples/m2/*.md`（或提供独立参数控制），只落盘板块 JSON 快照与本机逐套 TSV。

---

## 3. 预警的连续确认与回落仍按“抓取次数”而非“自然日”计算（2026-12-25 试跑暴露）

- **位置**：`huchai/listings_alerts.py`（及 `huchai/listings_prune.py` 相关历史窗口逻辑）
- **现象**：预警的连续确认（升强）和降温/回落判定目前按历史快照的“抓取次数”计，而不是按自然日间隔计。改为日频抓取后，多抓一次就会加速触发升强或回落（12-25 试跑中宜川三村、宁川路139弄、桃浦路2055弄即因此从观察中变为回落）。
- **修复方向**：将连续确认、观察期和回落判定改为基于快照 `查询日` 的自然日口径，避免抓取频率提高导致信号抖动。

---

## 4. 2026-12-27 五板块日频试跑结果（光新、真如、曹杨 + 新增静安区彭浦、虹口区曲阳）

- **命令**：`DISPLAY=:3 python3 -u -m huchai listings --browser --daily-trial --now 2026-12-27 --port 9223 --profile /home/box/.huchai/chrome-profile-trial --captcha exit --plates guangxin,zhenru,caoyang,pengpu,quyang`
- **日志**：`/workspace/huchai-codex-audit/manual-daily-trial-2026-12-27.log`
- **时间**：2026-12-27 13:23:43 → 14:30:51（Asia/Shanghai），共 67 分 08 秒；**退出码 0**。
- **结果**：5/5 板块完成，日志中**没有 Traceback、报错或抓取失败**；自动重开查询页 0 次，人工验证码 0 次；`本次写入校验：JSON 5/5，逐套 TSV 5/5`；`跳过已核小区自动复核，不写 approved.json`。

| 板块 | 时间 | 耗时 | 页数（1个月+3个月） | 行数（1个月/3个月） | JSON/TSV |
|---|---|---|---|---|---|
| 光新 | 13:23:52–13:48:28 | 24 分 36 秒 | 73+198 = 271 | 728 / 1975 | 通过 / 通过 |
| 真如 | 13:48:30–14:02:56 | 14 分 26 秒 | 43+113 = 156 | 430 / 1123 | 通过 / 通过 |
| 曹杨 | 14:02:58–14:08:05 | 5 分 07 秒 | 15+39 = 54 | 144 / 389 | 通过 / 通过 |
| 彭浦（静安） | 14:08:07–14:24:02 | 15 分 55 秒 | 46+123 = 169 | 453 / 1223 | 通过 / 通过 |
| 曲阳（虹口） | 14:24:04–14:30:51 | 6 分 47 秒 | 23+52 = 75 | 228 / 512 | 通过 / 通过 |

- 新增板块的快照正确写入了所属区：`pengpu-2026-12-27.json` 的 `板块` 为 `静安区 彭浦板块`，`quyang-2026-12-27.json` 为 `虹口区 曲阳板块`，说明按板块所属区查询生效。
- 新增板块的配置只在本地 `codex` 工作区、尚未提交：`huchai/listings_crawl.py` 增加 `DISTRICT_JINGAN`、`DISTRICT_HONGKOU`、`EXTRA_PLATES`，`Plate` 增加 `district_id` / `district_name`，`--plates` 支持 slug。
- 抓取本身没有报错，但下游生成暴露了下面第 5–7 项与普陀区写死有关的问题；第 2、3 项在本轮再次复现。

---

## 5. 新板块的待核验动作写死为“查普陀区政府网”（2026-12-27 新增板块暴露）

- **位置**：`huchai/listings_alerts.py:679`
  ```python
  REVIEW_ACTION = "查普陀区政府网（意愿征询、旧改、成套改造、征收范围）和贝壳成交；确认后由人工写入 approved.json。"
  ```
- **现象**：`site/tiers/data.json` 的 `挂牌预警.待核验` 中，静安区彭浦、虹口区曲阳的条目（如曲阳 广中三村、辉河路40弄、广中片；彭浦 长临路沿线、闻喜路沿线）的 `动作` 都让人去查**普陀区**政府网，核验指引指向了错误的区。
- **修复方向**：按板块所属区生成核验动作（静安区 → 静安区政府网，虹口区 → 虹口区政府网），区名从板块配置（`Plate.district_name`）或快照 `板块` 字段的区前缀取得；补一条针对 pengpu / quyang 的测试。

---

## 6. 板块显示名只去掉“普陀区 ”前缀，新区板块名带区、普陀板块不带区（2026-12-27 新增板块暴露）

- **位置**：
  - `huchai/listings_alerts.py:699`：`plate_name = (latest.get("板块") or slug).replace("普陀区 ", "")`
  - `huchai/listings_prune.py:481`：`labels[slug] = (docs[-1].get("板块") or slug).replace("普陀区 ", "")`
- **现象**：预警条目、板块概览、片区、待核验、回落观察里，普陀板块显示为 `光新板块`、`真如板块`，而新板块显示为 `静安区 彭浦板块`、`虹口区 曲阳板块`，命名不一致；页面上也无法区分同名板块属于哪个区。
- **修复方向**：统一命名规则——要么所有板块都去掉任意“xx区 ”前缀，要么所有板块都保留“区 + 板块”（建议统一为“区 + 板块”，因为以后会跨区）。两处共用同一个函数，并补测试。

---

## 7. 默认板块范围和帮助文字仍只覆盖普陀 9 个板块（2026-12-27 新增板块暴露）

- **位置**：`huchai/listings_crawl.py` `resolve_plates()`
  - `daily_trial` 且未给 `--plates` 时只返回 `guangxin, zhenru, caoyang`；
  - `--plates all` 只返回 `PUTUO_PLATES`（普陀 9 个板块），不含 pengpu、quyang。
- **位置**：`huchai/cli.py:156` 附近 `--plates` 帮助文字：“默认曹杨，日频试跑默认光新、真如、曹杨。可指定逗号分隔的板块 id、all（9 个板块）或 district（全区一次查询）”。
- **现象**：本轮是显式传 `--plates guangxin,zhenru,caoyang,pengpu,quyang` 才抓到新板块；以后若直接跑 `--daily-trial` 或 `--plates all`，会漏掉彭浦和曲阳。
- **修复方向**：先和 Bo 确认日频试跑默认是否应包含 5 个板块；`all` 的含义（普陀全区 9 个，还是全部已知板块）需要明确，并同步更新帮助文字。可考虑新增 `--plates all-known` 以免改变现有 `all` 的行为。
- **附带（低优先级，仅文字）**：`huchai/listings.py:23` `LISTING_SOURCE` 写死“普陀区 曹杨板块”；`huchai/cli.py:130` 帮助文字“读普陀板块挂牌增速”；`huchai/listings_crawl.py:1` 模块说明“Read 普陀板块”。不影响结果，可顺手改成通用表述。

---

## 8. 第 2、3 项在 12-27 试跑中再次复现

- **第 2 项复现**：`--daily-trial` 结束后仍重写了 `site/tiers/data.json` 和 `samples/m2/listing_backtest.md`。现在工作区里这两个文件是未提交改动，板块日期混杂：光新、真如、曹杨、彭浦、曲阳为 12-27，其余普陀板块仍为 12-23。
- **第 3 项复现**：回落观察仍按抓取次数计。12-25 → 12-27 只隔 2 个自然日、多了 1 次抓取，光新 南泉苑、延长小区 和 真如 真光九街坊 就从“观察中”变成“回落”（未触发次数 2 → 3）。

---

## 9. 云机复验 989a507 新发现（2026-12-27 14:55，Asia/Shanghai）

- **测试套件在云机上失败 1 条**：`python3 -m unittest discover -s tests` → `Ran 322 tests ... FAILED (failures=1, skipped=1)`；基线 529da6f 为 `Ran 311 tests ... OK`。
- **失败用例**：`test_listings_recovery.LaunchDiagnosticsTests.test_lock_from_another_machine_is_pointed_out_but_kept`，断言 `'爬虫不会自动删除' not found`。
- **原因**：该用例的“另一台机器”锁写成 `grok-bot-vm-413870565-151345`，而这台云机的主机名正好是 `grok-bot-vm-413870565`，PID 151345 已退出。新加的 `clear_dead_lock()` 把它当成本机残留锁删掉，启动失败信息里不再带锁提示。GitHub Actions 的主机名不同，所以那边能通过。
- **性质**：产品行为符合预期（本机已退出 PID 的锁应清理）；问题在测试依赖主机名，且 `stale_profile_lock()` 的说明仍写“爬虫不会自动删除”，与现在会自动清理本机残留锁不一致。
- **修复方向**：用例改用一个保证不等于当前主机名的名字（例如 `other-host-151345`）；同步更新 `stale_profile_lock()` 的说明文字。

- **网签调度器仍未接入显示器预检（已知范围，复验确认）**：`scheduler.py` 仍 `setdefault("DISPLAY", ":2")`，`crawl_daily.py` 的 `crawl_env()` 和 `screenshot()` 仍用 `DISPLAY` 或 `:2`，没有调用 `python3 -m huchai.desktop`；调度器使用的 `/home/box/shared/huchai-wangqian/huchai-feed` 在 `main` 5d94939，尚无 `huchai/desktop.py`。仓库内 Chrome 子进程会自行切换显示器，但 ffmpeg 截图仍取决于调度器的 `DISPLAY`。目前 `:2` 已于 14:26 重新起来，可连接；若 `:2` 再次消失，截图仍会失败。外部脚本未改动。

### 第 9 项处理进度与云机交接

**仓库端已修。** 异机锁用例基于当前主机名构造不同的锁主，检查原符号链接目标未变。本机死 PID 用例模拟进程已退出。提示分别说明异机锁保留和 Linux 本机锁清理条件。没有改变生产清锁策略。

**外部调度器待 Grok 在云机修改和实测。** 不改 main，不重复写网签。先备份两个外部脚本和原调度配置。生产 checkout 尚无 desktop 模块时，将下面的 HUCHAI_PREFLIGHT_ROOT 指向已验证的 codex 独立检出目录（包含 huchai/desktop.py），不要切换正在运行的生产仓库分支。待 main 合入预检模块后可改回生产目录。

在 crawl_daily.py 中共用一个预检函数。每次任务执行前调用，直接执行脚本和经 scheduler.py 调用都要覆盖。示意代码：

```python
import os
import re
import subprocess
import sys

def checked_env(base_env):
    env = dict(base_env)
    root = env["HUCHAI_PREFLIGHT_ROOT"]
    result = subprocess.run(
        [sys.executable, "-m", "huchai.desktop"],
        cwd=root, env=env, text=True, capture_output=True, timeout=30,
    )
    display = result.stdout.strip()
    if result.returncode or not re.fullmatch(r":\d+(?:\.\d+)?", display):
        raise RuntimeError(f"显示器预检失败 {result.stderr.strip()}")
    env["DISPLAY"] = display
    return env
```

1. scheduler.py 移除固定 :2 的默认值。传递 HUCHAI_PREFLIGHT_ROOT 和候选顺序 HUCHAI_DISPLAYS=:3,:1，保留原 XAUTHORITY。每轮都重新探测，不在常驻进程中永久缓存显示器。
2. crawl_daily.py 移除 crawl_env() 和 screenshot() 的 :2 回退。将 checked_env() 返回的同一份环境传给抓取和 ffmpeg。x11grab 的 -i 也必须从该环境的 DISPLAY 生成，保留原截图偏移，不要重复追加 .0。记录选中显示器、返回码与截图结果，不打印整个环境。
3. 若预检失败，停止本轮，记录错误并按原调度策略重试。若截图时原显示器已失效，记录失败并重新预检后重跑完整只读验证，不以另一块空桌面截图判为成功。检查复用 Chrome 时窗口确实位于截图使用的显示器。
4. 验收时先在 codex 跑全套单测。再走真实调度入口，以 --dry-run 分别测试有效 DISPLAY、无效 :9 配合可用候选，以及 :9 配合全不可用候选。前两项应能读取网签、截图非空且可看到目标窗口；最后一项应明确失败且不启动抓取和截图。不要停掉真实 X 服务来模拟。不要将截图、环境变量或凭据上传仓库。
5. 回传测试结果、选中显示器、网签日期与套数、截图核对结果及未解决项。仅在云端验收通过后标记此项完成。
