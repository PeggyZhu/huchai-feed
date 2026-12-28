# 沪拆信号

上海二手房网签快照。每次快照相对上一份的成交变化，就是这个站上的「信号」。

征收、动迁带来的换房需求，是阅读这组成交量的背景。网签页只存档和对比公开套数。小区公告和套数分档在单独的一页，见下方「公开页面」。那一页不是投资建议。

## 怎么更新数据

自动抓取目前过不了网上房地产的拦截（HTTP 412），所以每周定时任务会失败，`fangdi.json` 保持上次成功的版本。要更新数字，用下面四种办法里的一种。四种都走同一套合并：先把 `snapshots/*.json` 和现有 `fangdi.json` 合成一份（逐日取最新快照的值），再追加单日、写下 `snapshots/写入日.json` 和 `fangdi.json`。不会覆盖没有 `origin` 的人工收录，也不会改已经标成完整月的数字（例如 2026-10 的 24653）。套数从你自己打开的页面上读，不要猜。

### 在云电脑上用浏览器直接读（不用手输，也不用过验证）

验证码挡的是**没有真实浏览器的请求**。云电脑自带的 Chrome 有显示器，页面自己就跑过了那层挑战——实测新开一个 profile、不点任何东西，页面就能出成交数。所以这条路径在你的机器上不需要你手动做任何验证：

```bash
python3 -m huchai crawl --browser                # 读昨日套数并写快照
python3 -m huchai crawl --browser --dry-run      # 只看数字，不写文件
```

命令启动本机 Chrome，等页面自己加载完，然后在**页面里**发那一次请求，把套数和面积读出来。有变化才写 `fangdi.json` 和 `snapshots/`，合并规则和 `import` 完全一致。

如果哪天页面真的停下来要验证（profile 过期、源站改规则），命令会停下来等你：切到那个 Chrome 窗口做完，它会自己继续。`python3 -m huchai browser-login` 可以只做这一步、先确认会话可用。

注意两点：

- **必须有显示器**（云电脑的 VNC 桌面就是）。没有图形界面时脚本会退回 `--headless=new`，实测这种模式源站返回 HTTP 400，读不到数，那种情况请用下面的 `import`。
- **不在 CI 里跑**。检测到 `CI` / `GITHUB_ACTIONS` 等会直接拒绝——数据中心的新浏览器正是这道墙存在的理由。

### 小区挂牌增速（本机浏览器，默认周频）

这是另一份数据，不写 `fangdi.json`，也不改网签。数字来自二手房**房源查询**，默认筛的是**普陀区 / 曹杨板块**（板块，不是把「曹杨新村」当作小区名去搜）。挂牌时间分别查「1个月」和「3个月」，翻完所有页。

在有显示器的电脑上跑（云电脑的 VNC 即可）。用的是和网签同一份 Chrome profile：`~/.huchai/chrome-profile`（用户 `box` 的机器上就是 `/home/box/.huchai/chrome-profile`）。**不要放进 GitHub Actions。** 检测到 `CI` / `GITHUB_ACTIONS` 会直接拒绝。

```bash
python3 -m huchai listings --browser --dry-run          # 只打印，不写文件
python3 -m huchai listings --browser                    # 写入 data/listings/caoyang-查询日.json，并重新生成小区页
python3 -m huchai listings --browser --captcha exit     # 首次被拒或遇到验证立即停止（默认）
python3 -m huchai listings --browser --daily-trial      # 依次试跑光新、真如、曹杨、静安彭浦、虹口曲阳
```

普通抓取默认曹杨。`--plates` 可传逗号分隔的板块 id 或英文名，如 `pengpu,quyang`。`all` 保持普陀九板块，`all-known` 包含全部十一个，`district` 为普陀全区一次查询。

**日频试跑**只在本机保存，JSON 写入 Git 忽略的 `data/listings/daily-trial/`，逐套 TSV 和检查点分别放在原目录的 `daily-trial/` 子目录。不更新页面、回测报告或 `approved.json`。旧版标有 `daily_trial: true` 的快照也不参与正式发布、预警和名单复核。单用 `--no-prune` 只跳过本次写入，快照仍计入后续复核。

试跑补抓时保留 `--daily-trial` 和原存档目录，跨日加 `--now YYYY-MM-DD` 指定原查询日。JSON 的 `crawled_at` 记录实际抓完的北京时间。试跑只补 JSON 或逐套 TSV 缺失、校验失败的板块。可加 `--plates 板块id` 缩小范围，`--no-resume` 只清除待补板块的检查点。试跑写入或校验失败返回 1，保留检查点。

### 日频挂牌观察

带逐套存档的 `--daily-trial` 在抓取后自动输出本地 HTML 和 JSON。重跑已完成的板块会重新计算报告，补抓时用原板块列表可得到完整汇总。也可离线复算：

```bash
python3 -m huchai listings-daily --now 2026-12-25 --plates all-known
```

默认查询上海今天，使用 `~/.huchai/listings-rows`，如指定过 `--rows-dir`，传同一个上级目录。报告在 `data/listings/daily-trial/reports/`，路径由查询日和板块组成。仅本机查看，不改正式评级、页面和名单，不推送。换机器需同步逐套 TSV 和对应板块 JSON，TSV 不要提交。

- 对照恰好 3、7、14 天前的快照。同日优先试跑存档，缺少试跑文件对时可读旧目录。存档损坏或日期缺失标记缺测，不拿相邻日期或零填充。
- 新增为本次近月中上次三个月未见的去重房源。消失为上次近月中本次三个月未见的房源。仅移入前两个月窗口不算消失。净增为新增减消失，不是成交量，也无法观察两次之间短暂上下架的房源。
- 小区新增至少 3 套，以板块近月新增占比为基线，二项尾概率不高于 5% 时提示新挂集中。消失至少 3 套且达到上次近月一半时提示集中消失待核。已公告和未归入房源只计数量。提醒按小区和窗口分别统计。

**正常情况下不用输验证码。** 查询表单上的图形码只在网页里点「查询」时校验，结果接口本身不要它。程序直接在页面里请求结果接口，所以平时一个码都不用输。

长时间翻页时，偶尔会有一页返回 `HTTP 400`（空白内容）或 `412`。默认 `--captcha exit` 在首次被拒或遇到验证时立即停止，不重试、不等待。仅在显式指定 `--captcha wait` 时，程序会自动重新打开一次查询页，让网站自己的脚本续上 cookie，再重试这一页。每次重开之后分别等 2、10、30 秒，最多试 3 次。终端会打印「会话可能过期。自动重新打开查询页后重试（1/3），不需要验证码」。跑完会打印「本次自动重开查询页 N 次」和「本次人工验证码 N 次」，后者正常应为 0。

在 `--captcha wait` 模式下，页面停在人机验证上或重开 3 次仍被拒时，程序先在终端打出一行

```text
CAPTCHA: waiting for human in Chrome window
```

然后最多等 10 分钟（`--captcha-timeout`，单位秒）。请到那个看得见的 Chrome 窗口里自己做完，命令会继续翻页。爬虫**不会**识别、代点、OCR 或绕过验证码。超时，或者你选了 `--captcha exit`，命令以非 0 退出（验证码是退出码 2），并在报错里给出截图路径，文件在 `~/.huchai/captcha/`。窗口留着，做完再重跑同一条命令。

**中断与续抓。** 每页抓完都写检查点（`~/.huchai/listings-checkpoints/`），重跑同一条命令会接着抓；检查点超过 12 小时会被忽略，终端会说明「已过期，从第 1 页重抓」。浏览器进程中途退出时，程序用同一个 profile 重启 Chrome（每次运行最多 2 次，`--no-launch` 时不重启），从当前页继续；重连或重启失败就保存检查点、停止整个运行，不再逐个把后面的板块标成失败。Chrome 启动即退出时，报错里带 Chrome 自己的输出（完整日志在 `~/.huchai/chrome-profile-chrome.log`），profile 锁像是残留时会提示，但不会自动删除。终端每行带北京时间；一页超过 30 秒没返回会打印「仍在等待」，失败时写明是页面内请求超时、CDP 超时还是浏览器已退出。

同一板块的「1个月」和「3个月」要在一段时间内连续抓完：从 1个月 开始到 3个月 抓完超过 3 小时（例如一个窗口是前一晚的检查点），程序不做前缀校验、不写文件，提示两个窗口一起重抓（确认后用 `--no-resume --plates 板块id`）。

翻页途中网站显示的总条数变了（有人新挂牌或撤牌），只要相对这个窗口第一次看到的总数不超过 5%（含 5%），程序打印变化并继续，按最新总数判断末页；最后收集的条数也要在第一次总数的 5% 以内。变化超过 5% 时，这个窗口停止、不写文件，进度留在检查点里，其他板块照常继续。

跑完后看小区页最上面的「本期预警」，或终端最后一行「本期挂牌预警 N 条（强 X 条）」。任何一个板块写入后都会重生成 `site/tiers/data.json` 和报告。预警（`huchai/listings_alerts.py`）把每个小区和它所在板块的常态比，规则如下：

- 板块基线 `p0 = 去重近1月 ÷（去重近1月 + 去重前2月）`。偶然概率 `q` 是二项分布 `Bin(L+P, p0)` 下近 1 个月至少 L 套的精确概率；前 2 个月为 0（冷启动）时 `q = p0^L`。
- **强**：L ≥ 4 且 q ≤ 5%，或前 2 个月为 0 且 L ≥ 4。**弱**：L ≥ 3 且 q ≤ 15%，或前 2 个月为 0 且 L = 3。
- 中位总楼层 > 7 或中位面积 > 70㎡（非老公房画像）降一级，单栋路号键再降一级。同名序列（宜川 X 村）或同一路名的地址键合成片区，门牌被遮挡的行只算进片区。已公告移除的小区不进预警。
- 旧热度（近 1 个月 ≥ 5 且倍数 ≥ 1.5）只作行内「原热度」标签。板块文件里的「候选」字段照旧保留，但审核入口改为预警表。

预警**不会**自动进对外的小区信号，也不改档位。核过之后仍由人工写进 `data/listings/approved.json`。已核小区（例如曹杨五村、曹杨九村、曹杨二村）会更新数字。弱预警从不自动加入已核小区。

已核小区默认按该板块历次非试跑的挂牌预警走势自动复核（`huchai/listings_prune.py`）。也可以单独重算。

```bash
python3 -m huchai listings-prune --dry-run    # 只打印，不写文件
python3 -m huchai listings-prune             # 写 approved.json 并重生成小区页
```

规则：记下加入日；加入后保护 14 个自然日。从保护期结束算起，每隔至少 7 天有有效正式快照才确认一次，缺测不补计。每天抓取也最早在加入后第 28 天因无预警移除、第 35 天因无强预警移除。任一期为弱或没有预警，标降温观察，仍留在已核小区。连续 2 次确认完全没有预警，或连续 3 次确认没有强预警，自动移出，写入自动移除（原因「预警消退」）。任一期强预警清零计数并取消降温观察。有正式征收/旧改公告（核验状态已公告，或已公告移除）的不自动移除。板块抓取失败或不完整、或该小区当天没有可计算的预警行，这一期中性。自动移除后即使再出现强预警也不自动加回。已核小区某一天没有可写入的倍数行时，板块文件照常写入，不再因此拒写。

确认 `data/listings/`、`site/tiers/data.json` 和 `samples/m2/listing_backtest.md` 的变化后，自己提交。不要手改 `fangdi.json`。

**逐套存档只在本机。** `--browser` 每写一个板块，就把这一期的逐套房源存到 `~/.huchai/listings-rows/<板块>-<查询日>.tsv`（`--rows-dir` 可以改目录，但不能放在仓库里）。下一次运行会和本机上一期比较：新出现的房源集中在某个小区，记「新挂集中」；上一期近 1 个月的房源大半消失，标「异动待核」，不升级。比较结果只把每个小区的套数写进板块文件的「跨快照」，逐套 TSV 不提交。本机没有上一期存档（第一次运行、换了机器、CI）时只用单次快照的规则，不报错。正式快照连续触发满 7 天，本期的弱升为强（持续）。中途未触发则重新确认。自最后触发日起，每隔至少 7 天有一次实际未触发记录才计一次，连续 3 次记回落，缺测不补计，最后一次触发超过 8 周就移出。这些用的是仓库里历次的板块文件。

建议每周在这台有桌面的机器上跑一次，和网签那次手动更新放在一起做。定时任务仍然只试网签接口，不会跑这条命令。

### 在 GitHub 上录入

合并进 `main`，并且 Actions 有写权限之后：

1. 用普通浏览器打开 <https://www.fangdi.com.cn/old_house/old_house.html>，记下昨日成交套数和它对应的日期。页面打不开就停，不要填一个估计值。
2. 打开本仓库的 **Actions** → **refresh** → **Run workflow**。
3. **成交套数**填整数，**成交日**填 `YYYY-MM-DD`（是昨天，不是点击当天）。面积可以空着。
4. 套数和 JSON 只填一种。要贴 JSON 时放进 **JSON** 框，并且整段只有一行，例如 `{"deals":697,"date":"2026-11-13"}`。多日写成一行数组：`[{"deals":697,"date":"2026-11-13"},{"deals":710,"date":"2026-11-14"}]`。一份带 `daily` 数组的快照太长，用下面的 `--file`，不要塞进这个输入框。
5. 运行。测试通过、数字有变化时，`github-actions[bot]` 会把 `fangdi.json` 和 `snapshots/` 提交到 `main`。随后 `pages` 会更新页面。
6. 四个输入都空着，等于再试一次在线抓取。源站仍返回 412 时这次运行失败，仓库保持原样。

每周一 10:00（北京时间）仍会自动试一次抓取。源站继续拦截时，这次定时运行会失败。要用上面的手动录入来更新。不要执行挑战脚本，也不要改请求去绕过拦截。

### 在自己的电脑上录入

```bash
python3 -m huchai import --deals 697 --date 2026-11-13
python3 -m huchai import --deals 697 --date 2026-11-13 --area 54928.77
python3 -m huchai import --file day.json
python3 -m huchai import --deals 697 --date 2026-11-13 --dry-run
python3 -m huchai import --month 2026-11 --deals 26499 --yoy 15.5 --note "含商业全月。媒体引网上房地产……"
python3 -m huchai import --file data/netsign/backfill-2026-12.json
python3 -m huchai correct --date 2026-12-21 --deals 647 --source-url URL --note "……" --move-fields-to 2026-12-20 --replaces-deals 920
```

`day.json` 可以是单日对象、对象数组，或带 `daily` / `days` / `observations` 数组的快照。快照里用每天的 `key` 和 `deals`。成交日必须写在文件里，命令不会把缺日期的记录当成昨天。`--dry-run` 只打印，不写文件。

媒体回补的单日在 JSON 里写 `note` 和 `sourceUrl`。有这两项时 origin 记为 `sourced`，注记按文件原文保存，例如「今日房产/搜狐引网上房地产，含商办、车位」。没有注记的录入仍是 `manual`。

抓错日期、又不能改旧快照字节时，用 `huchai correct` 写入 `data/netsign/corrections.json`。重建 `fangdi.json` 时这条更正覆盖同一天的快照值，所以再跑 `rebuild` 也不会把错日数字带回来。`--move-fields-to` 把旧行上的面积、金额改记到真正的成交日。

`--month YYYY-MM` 用来录入**已公布的完整月**（`sourced`，有同比和注记，不加 `partial`），例如 2026-09 的 23581、2026-10 的 24653。必须同时给 `--deals` 和 `--note`（写明口径和来源），不能和 `--date` / `--area` / `--file` 混用。这条路径不会补单日，也不会用月合计去填缺日。完整月写入后，若 `asOf` 仍落在该月，月内累计会改成该月全月套数，并去掉 `partial`。已经标成完整月的数字不能用不同套数覆盖。

确认 `fangdi.json` 和 `snapshots/` 的变化后，自己提交并推送到 `main`。

### 从快照重建 `fangdi.json`

`fangdi.json` 只是所有快照合在一起的结果，**不要手改**。2026-12 两次手改（12-14、12-21）只留下几行单日，之后的抓取又以它为底稿，12-01 到 12-11 就从最新文件里消失了。现在抓取、录入和站点构建都先从 `snapshots/` 重建，写入前还会检查：任何一份快照里有的单日，新文件里都必须有。

```bash
python3 -m huchai rebuild            # 重新生成 fangdi.json 和 snapshots/index.json
python3 -m huchai rebuild --check    # 只检查，不一致退出 1（CI 会跑）
python3 -m huchai rebuild --dry-run  # 只打印
```

重建规则：单日按日期取并集，同一天以 `updated` 最新的快照为准；然后应用 `data/netsign/corrections.json` 里的有来源更正（更正覆盖同一天的快照值）；完整月不会被未完月覆盖；`mtd`、当月未完月和 `dailyCoverage` 都按下面「一份快照里」的规则重算。旧快照字节不动。

同一天的数字填错了，可以再导一次正确的套数。已经带 `origin`（`manual`、`fangdi` 或 `sourced`）的那一天会被改掉。没有 `origin` 的人工收录（现在这几条历史单日）不能改。若旧快照必须保持原字节，用上面的 `huchai correct`。

### 在能正常打开源站的电脑上抓取

如果这台电脑用普通请求就能拿到 JSON（页面没有要求你去过验证，请求也没有被改造成绕过拦截）：

```bash
python3 -m huchai crawl
```

有变化再提交 `fangdi.json` 和 `snapshots/` 并推送。GitHub 上的定时任务用的是同一条命令；那边现在会被 412 拦住，失败是预期结果。

接口通常不给成交日，程序就把套数记成「昨天」。网上房地产大约每天 06:00（北京时间）才换成新的昨日数字。若在这之前抓取，读到的仍是前天的套数，却会被记到昨天。所以实时抓取在上海时间 06:00 前、且返回里没有成交日时，会拒绝写入。返回里若带了日期，按那个日期记。`--now YYYY-MM-DD` 只表示日历日，测试里不按钟点拒绝；要复现凌晨抓取，写成 `--now 2026-12-22T01:25`。

## 数据来源

[网上房地产](https://www.fangdi.com.cn/old_house/old_house.html)（上海市房地产交易中心）二手房频道的昨日成交：

`POST https://www.fangdi.com.cn/oldhouse/getSHYesterdaySell.action`

先打开频道页，再请求这个接口。官方套数**含商业和车位**，所以套数偏高、不能直接当成纯住宅。一手房首页的「今日签约」是另一套滚动数字，不混进这个文件。

仓库里已经核对过的锚点都落在这套二手房口径上，例如 2026-09 全月 23581 套、2026-10-11 的 1615 套、2026-11-01 的 1071 套。2026-10 全月在快照里记的是媒体转引的 **24653** 套；它已经标成完整月，爬虫不会用残缺的日数据把它改掉。

这个接口只公布「昨日」一天，不提供可回补的历史序列。每周跑一次，就只可能多出抓取日前一天的那一个数。

**能不能查过去某天？** 不能。2026-12 按仓库里的抓取代码和公开的采集说明核对过（没有为此访问源站）：这个接口用空的 POST 请求体调用，返回里只有一组昨日数字（`sellcount`、`sellarea` 等），代码和公开的采集说明里都没有日期参数。频道页也只展示昨日。网上房地产的二手房房源查询（`huchai listings` 用的那个）查的是挂牌，不是逐日网签套数。所以漏抓的那几天，正常的 `crawl --browser` 补不回来。要补，只能由维护者从引用网上房地产的公开报道里读到当天套数，再用 `huchai import` 录入，并写上 `note` 和 `sourceUrl`。GitHub 上有第三方每日存档（例如 ahbencat/shanghai_fangdi_data），可以拿来核对，但不是官方来源，不自动导入。查不到就保留「缺失」，不要插值。

## 仓库里有什么

| 路径 | 作用 |
| --- | --- |
| `fangdi.json` | 最新快照。页面和 `https://peggyzhu.github.io/huchai-feed/fangdi.json` 都用它 |
| `snapshots/YYYY-MM-DD.json` | 按快照日留下的历史。现有五份来自原来的提交，字节原样保留 |
| `snapshots/index.json` | 历史目录 |
| `site/` | 静态页的源文件 |
| `site/tiers/` | 小区信号页。`data.json` 由 `python3 -m huchai volume` 生成 |
| `data/listings/` | 上海各区板块挂牌。每个板块每个查询日一份 JSON，由本机 `huchai listings --browser` 写入或手工录入。已核小区进挂牌信号；挂牌异动预警读每个板块的全部历次文件。逐套房源不在这里，只在本机 `~/.huchai/listings-rows/` |
| `data/netsign/` | 网签回补用的媒体录入稿，以及 `corrections.json` 里有来源的单日更正。重建时更正覆盖快照里的错日数字 |
| `huchai/` | 爬虫、录入、合并、信号和站点构建。只用 Python 标准库 |

一份快照里：

- `updated`：写入日期
- `asOf`：数据覆盖到哪一天
- 网签页的全月预估仅供展示。累计完整且尚未到月底时，用累计套数 ÷ 截至日天数 × 当月天数，四舍五入到套。预计环比只比较上一个自然月的完整值。预估不写入快照或信号。
- `mtd`：月内累计，每次写入都重算。底数优先用已公布的官方累计（`anchor`，例如 12-16 的 12787），没有时才用从 1 号起连续的单日合计（至少两天）。底数之后收录到的单日照加。中间缺日时 `complete: false`，`missingDays` 列出缺的日子，`deals` 是下限，`confirmed` 给出连续无缺的那一段。一个底数都没有时 `deals` 为 `null`，零散几天不加总成月累计
- `dailyCoverage`：从 2026-12-01（开始逐日抓取）到 `asOf`，哪些天没有任何快照收录，标成 `missing`。页面在单日表和图上显示「缺失」，不插值
- `monthly`：月份。`partial: true` 表示未完月
- `daily`：已经收录的单日，不是一条不缺日的日序列

`snapshots/` 里 2026-10-18 到 2026-11-09 这五份是从 git 历史迁出来的人工快照。爬虫或录入写新文件时会加上 `"writer": "huchai-feed"`。录入还会加上 `"ingest": "import"`，页面据此说明这份快照不是自动抓取。两种写入都拒绝覆盖没有 `writer` 的归档。

## 自动更新

`.github/workflows/crawl.yml`

- 每周一 02:00 UTC（北京时间周一 10:00）自动抓取一次
- 也可以在 Actions 里手动跑 `refresh`。填了成交套数和成交日，或贴了一行 JSON，就按录入更新，不访问源站。四个输入都空着才抓取
- 先跑测试，再录入或抓取
- 只有快照真的变了才提交并推送
- 源站返回拦截页、空数据或残缺数据时，进程以非 0 退出，**不改** `fangdi.json`

请求很少：频道页一次，接口一次，中间停 1.5 秒。User-Agent 是 `huchai-feed/1.0`，不伪装成浏览器。网络错误和 HTTP 5xx 会退避重试；HTTP 412/403 这类挑战页不会重试，也不会去解脚本。

源站目前对数据中心的请求直接返回瑞数（Ruishu）挑战页，见下面「源站拦截」。挑战不解除的话，每周这次运行会失败，这是故意让失败看得见。失败不会把好数据盖掉。

接口一旦能正常返回 JSON，可以把 cron 从 `0 2 * * 1` 改成 `0 2 * * *`（每天北京时间 10:00，仍然只有两次请求），否则两次抓取之间的那些「昨日」就补不回来。

## 本地运行

需要 Python 3.11 或更高，没有第三方包，也没有密钥。

```bash
python3 -m unittest discover -s tests -v
python3 -m huchai import --deals 697 --date 2026-11-13 --dry-run
python3 -m huchai crawl --dry-run
python3 -m huchai crawl --fixture tests/fixtures/sell_ok.json --now 2026-11-14 --dry-run
python3 -m huchai crawl --browser --dry-run
python3 -m huchai browser-login
python3 -m huchai build --out dist
python3 -m huchai preview
python3 -m huchai volume
```

`--dry-run` 只打印将要写入的快照。`--fixture` 用本地 JSON 代替网络，方便不访问源站做检查。真正写入时去掉 `--dry-run`。`python3 -m huchai volume` 用贝壳套数和 M2 样本重写 `site/tiers/data.json` 与 `samples/m2/volume_backtest.md`，顺带重写 `samples/m2/listing_backtest.md`。

`--browser` 走的是本机 Chrome 的调试接口（`huchai/cdp.py` 里一个只用标准库的小客户端），所以也不装第三方包。它需要本机有 Chrome 或 Chromium，并且有可用的显示器——云电脑的 VNC 桌面就行。没有 `DISPLAY` 时会自动加 `--headless=new`，但实测 headless 下源站返回 HTTP 400，读不到数，那种情况请继续用 `import`。`tests/test_browser_smoke.py` 会用真 Chrome 跑一遍本地假页面，CI 里自动跳过。

预览地址是 `http://127.0.0.1:8765/`。页面里的 JSON 和样式都是相对路径，放在 `/huchai-feed/` 子路径下也同样能打开。

## 公开页面

构建结果由 `.github/workflows/pages.yml` 用 `actions/deploy-pages` 发布。

- 页面：https://peggyzhu.github.io/huchai-feed/
- 小区信号：https://peggyzhu.github.io/huchai-feed/tiers/
- 小区数据：https://peggyzhu.github.io/huchai-feed/tiers/data.json
- 最新 JSON：https://peggyzhu.github.io/huchai-feed/fangdi.json
- 信号：https://peggyzhu.github.io/huchai-feed/signals.json
- 目录：https://peggyzhu.github.io/huchai-feed/snapshots/index.json

页面是静态的，没有后端。网签页展示最新快照、月度和已收录单日的走势，以及相对上一份快照的变化。历史快照可以逐份打开。小区页列出公告匹配到的小区、程序证据和贝壳成交套数，按 2026-11-28 的套数规则给出档位或「未分档」。小区页最上面是「本期预警」：网上房地产各板块查询日仍挂着的挂牌，每个小区和自己板块的常态比，按强、弱、异动待核排序，下面依次是待核验清单、片区视图和默认折叠的板块概览。首页横幅有「本期挂牌预警 N 条（强 X 条）」直达这一块。挂牌存量不是成交，所以单独成块，不写进成交字段，也不改档位。已核小区的挂牌增速、结论和档位卡片在预警下面，档位卡片默认折叠。`fangdi.json` 和 `site/tiers/data.json` 都在仓库里，合并后也可以用 jsDelivr 按仓库文件取，例如 `https://cdn.jsdelivr.net/gh/PeggyZhu/huchai-feed@main/site/tiers/data.json`。页面本身不依赖这个 CDN，构建结果里用的是相对路径。

## 源站拦截（2026-11-14）

从这台环境访问 `https://www.fangdi.com.cn/`、二手房频道页和昨日成交接口，TLS 能连上，但响应都是 **HTTP 412**。响应体是瑞数挑战页（含 `$_ts` 脚本，并下发 cookie `UA1L1zGonajvO`），不是成交 JSON。爬虫发现这种响应就退出，不去执行挑战脚本，也不伪造浏览器指纹。

GitHub 托管的 Actions 跑在数据中心，很大概率遇到同一堵墙。那时候 workflow 会红，仓库里的数字保持上次成功的版本。不要为了让 CI 变绿去绕过这道拦截。

所以「不想再手输」这件事在云电脑上直接就能解决，见上面「在云电脑上用浏览器直接读」：有显示器的 Chrome 自己就能过那层挑战，`crawl --browser` 读到的就是同一份公开数字。它不碰挑战脚本，也不进 CI。

## 合并后要做的一次设置

这些开关在仓库设置里，合并 PR 本身不会打开它们。

1. **Actions 写权限。** Settings → Actions → General → Workflow permissions，选 **Read and write permissions**。爬虫要把新快照推回 `main`。如果 `main` 有分支保护，需要允许 `github-actions[bot]` 推送，否则抓取成功后的 `git push` 会失败。
2. **Pages。** Settings → Pages → Build and deployment → Source 选 **GitHub Actions**，保存。
3. 合并到 `main` 后，`pages` workflow 会部署。也可以在 Actions 里手动跑一次 `pages`。
4. 打开 https://peggyzhu.github.io/huchai-feed/ 核对页面。原始 JSON 在上面的固定地址。
5. 源站仍返回 412 时，每周的自动抓取会失败，数据不会被空文件覆盖。更新数字用上面的「怎么更新数据」：在 Actions 的 **refresh** 里填套数和成交日，或在本机运行 `python3 -m huchai import`。

没有自定义域名，也没有付费托管或付费接口。

## 每日异动

[数据分支与发布说明](docs/live-release.md) · 试运行期间保留原生产数据源。
