# 跨仓库约定

这个仓库和 watchlist-scanner、ibkr-portfolio、TickerWing（手机 app）之间，靠文件、接口和几段拷贝的代码对接。
这些约定两边都没有类型检查，改了一边，另一边往往不报错、只是悄悄读不到数。所以**改下面任何一项之前，
先看「另一边」那一栏**。

手机 app 调的接口（`/api/m/*`）另见 [mobile-api.md](mobile-api.md)，这里不重复。

## 总览

| 约定 | 谁写 | 谁读 | 怎么找到 |
|---|---|---|---|
| `watchlist.toml` | scanner（人手改） | sec | `SCANNER_DIR` |
| `reports/latest-{open,close}.json` | scanner 每次扫描 | sec | `SCANNER_DIR` |
| `GET /api/m/scan-tickers` | sec | scanner | scanner 的 `SCAN_EXTRA_TICKERS_URL` |
| 持仓快照 `U*.json` | ibkr-portfolio | sec | `IBKR_DIR` |
| `reports/pe_rank/`、`reports/f13/`、`jobs/` | sec 定时任务 | sec 自己 | 仓库根下，线上是 docker 卷 |
| 拷贝的代码 | sec | scanner | 文件头注释写着出处 |

## 1. scanner 的 `watchlist.toml`（sec 只读）

**位置**：`SCANNER_DIR/watchlist.toml`。`SCANNER_DIR` 默认是本仓库旁边的 `../watchlist-scanner`；
线上把 scanner 的整个目录只读挂到容器的 `/watchlist-scanner`。挂目录不挂文件：scanner 那边
`git pull` 会换掉文件的 inode，单文件挂载会一直读旧的。

**用到的键**

| 键 | 用途 |
|---|---|
| `[tickers.<代码>]` 的表名 | 手机的默认名单（顺序按文件里的顺序）；网页 PE 表的票单里没有的，`pe_rank.py` 每日单独算给手机看 |
| `value_zone = [下沿, 上沿]`、`zone_asof` | 默认价值区（用户没填自己的时候用） |
| `near_zone_pct`（票级，缺省取 `[settings].near_zone_pct`） | 「接近价值区」的距离 |
| `kind`（`etf` / `index`） | `pe_rank.py` 跳过这类票（SEC 没有 EPS） |

**谁读**：`app/mobile/context.py` 的 `scanner_config`、`app/services/ticker_card_service.py`、
`valuation/pe_rank.py`（`SCANNER_WATCHLIST`）、`app/mobile/earnings.py`（盯哪些公司）。

**文件读不到或解析失败**：手机接口和单票概况卡当作空名单处理，不报错。所以 scanner 那边把 toml 写坏了，
这两处只会表现为「没有默认名单、没有默认价值区」。

## 2. scanner 的扫描报告 `reports/latest-{open,close}.json`（sec 只读）

**位置**：`SCANNER_DIR/reports/`。正式扫描写 `latest-open.json`、`latest-close.json`；本机手动扫描写
`latest-*-manual.json`，只有一份正式的都没有（本机开发）时才读 manual 的。scanner 每次整个覆盖这两个文件。

**顶层用到的键**

| 键 | 用途 |
|---|---|
| `mode`（`open` / `close`）+ `generated_et` | 这份扫描的身份。推送的游标就是 `mode:generated_et`，动态历史按 `generated_et` 落文件 |
| `manual` | 是不是手动扫描，原样带给 app 显示 |
| `results` | 主名单每只票一行 |
| `extra_results` | 手机用户自己加的票（见第 3 节），一行的结构和 `results` 相同但更轻：没有价值区、期权 |
| `extra_meta` | 有这个键 = 这一份的 `extra_results` 是这次扫描算的（见下面「写两遍」）。只看有没有，不看内容 |
| `regime` | 大盘：`vix`、`vix3m`、`ratio`、`stage` |

**同一次扫描写两遍**：发邮件之前写第一遍，`results` 是新的，`extra_results` 照抄上一份（没有 `extra_meta`）；
邮件之后算完用户加的票，用同一个 `generated_et` 再写一遍，带上 `extra_meta`。中间隔几分钟，两遍都会被这边
看到。所以：动态历史同名的内容变了就换掉；推送第一遍只处理主名单，游标在第二遍多一个 `+extra`，那时才处理
加出来的票。scanner 要是改成只写一遍，保留 `extra_meta` 就行。

**8k / insider 的空值**：`null` = 没查（ETF、指数，或者用户加的票排在 `extras.EVENTS_TOP` = 40 名以后）；
`{"error"}` = 查了没成功；`8k.foreign` = 外国发行人，交的是 6-K。个股卡片按这三种分别说明，不能都写成「没有」。

**每行用到的字段**：`ticker` / `symbol`、`state`、`prev_state`、`state_since`、`state_label`、`zone`、
`zone_dist_pct`、`below_floor`、`near_zone_pct`、`earnings`、`exdiv`、`insider`、`8k`，以及
`tech.{close, change_pct, as_of, vs_sma20_pct, vs_sma200_pct, from_52w_high_pct, vp}`。`insider` 里用
`summary` 和 `buys[].{owner_key, date, filed}`：后者用来认出哪一笔是新报上来的。

**谁读**：`app/services/ticker_card_service.py`（取较新的那份）、`app/mobile/context.py` 的 `Shared`
（每个手机请求）、`app/mobile/history.py`（每两分钟看一眼，新的一份落一个精简副本到
`jobs/mobile/feed-history/`）、`app/mobile/push.py`（每分钟看有没有新扫描要推）。

**写到一半 / 坏文件**：`generated_et` 解析不出或 `mode` 不对的一律跳过，下一轮再看，不记成「看过了」。

**改字段名之前**：在本仓库里 `grep` 这个字段名（`app/mobile/`、`app/services/ticker_card_service.py`），
还有 TickerWing 的界面会不会直接显示它。

## 3. `GET /api/m/scan-tickers`（sec 提供，scanner 调用）

scanner 每次扫描发完邮件后来取手机用户们加的、默认名单以外的票，给它们算一份轻量结果写进
`extra_results`。

| 项 | 约定 |
|---|---|
| 认证 | `Authorization: Bearer <密钥>`。sec 的 `MOBILE_SCANNER_KEY` 和 scanner 的 `SCAN_EXTRA_TICKERS_KEY` 是同一串。sec 没配密钥时接口回 404 |
| 返回 | `{"tickers": ["XYZ", ...]}`，只有代码，不带是谁加的 |
| 顺序 | 手机默认名单里 scanner 没有的在最前；其余按加的人数从多到少 |
| 不含 | `watchlist.toml` 里已有的票 |
| 上限 | `SCAN_TICKERS_MAX = 200`（`app/mobile/routes/data.py`），必须和 scanner `extras.py` 的 `MAX_EXTRA` 一致 |

scanner 那边取不到名单时沿用上一份的 `extra_results`；细节见 scanner 的 docs/manual.zh-CN.md「手机 app 用户自己加的票」。

## 4. ibkr-portfolio 的持仓快照 `U*.json`（sec 只读）

**位置**：`IBKR_DIR` 目录下所有 `U*.json`（一个账户一个文件，几个文件的持仓加总）。本机开发默认找旁边的
ibkr-portfolio 数据目录；线上把 ibkr 的数据卷只读挂到容器的 `/ibkr`。没配或目录里没有文件时，
单票概况卡只是不出持仓块。

**用到的字段**

| 字段 | 用途 |
|---|---|
| `stocks[].symbol`、`quantity`、`cost_basis` | 正股股数和成本 |
| `options[].underlying`、`expiry`、`strike`、`right`、`quantity` | 这只票上的期权 |
| `statement.Period`、`nav_history[].date` | 报表覆盖到哪天：有 `nav_history` 取最后一天，没有再看 `Period` 的结束日。都没有就写「未知」，不拿文件时间代替 |

代码比较不分写法：IBKR 写 `BRK B`，网页输入 `BRK.B`，都对得上。

**谁读**：只有 `app/services/ticker_card_service.py`，只在网页的单票概况卡里出现。网页在反向代理的
basic auth 后面，和 IBKR 面板同一层。

**手机接口绝不回持仓**：`tests/mobile/test_mobile_service.py::test_option_tickets_and_holdings_never_leave`
钉住这一条。

**改字段名之前**：ibkr-portfolio 的 `parser/` 是写这些字段的地方，两边一起改。

## 5. 本仓库自己写、自己读的文件

这些不跨仓库，但写的是定时任务、读的是服务，路径和格式一样是约定。线上 `reports/`、`jobs/` 是 docker 卷，
重建容器不丢。

| 文件 | 谁写 | 谁读 |
|---|---|---|
| `reports/pe_rank/pe_rank_YYYY-MM-DD.{json,csv,md}` | `valuation/pe_rank.py`（每日定时）或网页的刷新按钮 | `app/services/pe_rank_service.py`（网页 Watchlist PE）、手机接口的 PE 列 |
| `reports/pe_rank/pe_rank_extra_YYYY-MM-DD.json` | 每日定时任务：手机默认名单和用户自己加的、网页票单以外的票（最多 80 只） | 手机接口；网页只从里面找刚加进票单的票 |
| `reports/pe_rank/pe_rank_ondemand.json` | `pe_rank.py --ondemand`（手机或网页加票时现算） | 同上，排在主表和 extra 之后 |
| `reports/pe_rank/watchlist.txt` | 手工改（网页只读默认名单，个人增删存在浏览器里） | `pe_rank.py`、网页。没有这个文件就读仓库里的 `valuation/watchlist.txt` |
| `reports/pe_rank/pe_rank_*-manual.*` | `pe_rank.py --tickers` 的部分表 | 没人读，也不覆盖当天整表 |
| `reports/pe_rank/etf_pe.json` | `valuation/etf_pe.py`（主表写完之后跑） | 网页和手机接口：盖住主表里 SPY/QQQ 的占位行 |
| `reports/pe_rank/.pe_rank.lock` | `pe_rank.py` 跑整表时锁住，内容为空 | `pe_rank.py` 自己：同一时间只跑一份整表 |
| `reports/f13/latest.json` | `python -m app.mobile.f13`（每日定时） | `/api/m/13f/{ticker}` |
| `jobs/f13/`（`filings/`、`cusip_map.json`） | 同上，读过的申报和代码对照表 | 同上；删了会重新取 |
| `jobs/mobile/`（账号库、`feed-history/`） | 服务本身 | 服务本身；`python -m app.mobile.store backup` 每日备份 |
| `jobs/earnings/` | 财报速看的轮询 | 同上 |

PE 表（前三个文件）里一行除了读数，还可能有这几个键：`skip`（没有读数，值是原因）、`nodata`（SEC 本来就没有
这只票的数，不用重试）、`carried` + `asof`（最近一次没取到，这一行是 `asof` 那天算的，`carried` 是原因；
SPY/QQQ 的合成比主表旧时，读的时候也会补上这两个键）。
`gaap`、`op`、`ps` 三组读数里：`fresh` 为假 = 停在 `date` 那天，不是现在的数；`loss_end` = 最近四季（截至那天）
合计亏损，这时 `pe` 和分位都是空的，`date` 是上一次有 PE 的日子。
一只个股都没取到时 `pe_rank.py` 不写新文件、退出码非 0，读的一方继续用上一份。
另一份整表（或线上的一份估值报告）正在跑时它等前一份跑完（最多 60 分钟，等不到退出码非 0）；带 `--no-wait`（网页的刷新按钮）当场退出。
`--ondemand` 和 `--tickers` 不等。

定时任务的命令写在 [手册](manual.zh-CN.md)「部署到 droplet」一节。改上面的文件名或命令时，droplet 上的 crontab 要一起改。

## 6. 拷贝到 scanner 的代码

两个仓库不互相 import，有几段逻辑是照抄过去的。改了这边，要决定 scanner 那份要不要跟着改。

| 本仓库 | scanner | 关系 |
|---|---|---|
| `app/services/offering_cover.py` | `offering_cover.py` | 原样拷贝；scanner 文件头记着拷贝时的提交 |
| `valuation/ref_table.py` 的 `one_time_warning` | `revisions.py` 的一次性项判据 | 阈值照抄 |
| `app/mobile/routes/data.py` 的 `SCAN_TICKERS_MAX` | `extras.py` 的 `MAX_EXTRA` | 数值必须相等 |
