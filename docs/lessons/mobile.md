# LESSONS · 手机 app（TickerWing）后端

格式和写法见 [LESSONS.md](../../LESSONS.md)。按日期从早到晚。

---

## 2026-12-04 · 手机账号库：部署后第一次备份卡死，顺带把所有人的 token 判成过期

### 现象

#58/#59 部署后马上手动跑 `deploy/mobile-db-backup.sh`，`python -m app.mobile.store backup` 不退出、
不占 CPU，库目录里留着 `mobile.db-journal`。杀掉以后，tokens 表的 `last_used` 列在，但值全是 NULL——
按新代码，NULL 当 0 处理，**所有已登录的设备下一次请求都会被判闲置过期**。线上当场把 NULL 补成当前时间。

### 机制

- 服务刚重建、还没接过请求，所以老库的迁移（加 `last_used` 列 + 补值）是由备份进程的 `connect()` 做的。
- Python sqlite3 的旧式事务：`ALTER TABLE` 自动提交，`UPDATE` 隐式开事务，要到 `with` 结束才提交。
- 同一个连接接着调 `con.backup()`：源连接自己挂着写事务，`sqlite3_backup_step` 一直返回 SQLITE_LOCKED，
  CPython 遇到 BUSY/LOCKED 无限重试 → 卡死。这期间写锁一直在，服务的写请求等 5 秒报 locked。
- 杀进程 → UPDATE 回滚，但 ALTER 已经提交 → 列在、值空。`user_for_token` 的 `row["last_used"] or 0`
  把 NULL 当成 1970 年。

### 为什么没早发现

- 测试的迁移用例都是「迁移 → 用 token」，没有「迁移和备份在同一个连接里」的组合；备份用例用的是新库，
  根本不走迁移。本地端到端也是新库。
- 「迁移只加列、不改含义」的直觉让人忽略了它是两条语句、跨了一个自动提交的边界。

### 改了什么

- `_migrate`：先只读地看一眼；要迁移时 `BEGIN IMMEDIATE` → 再看一次 → ALTER + UPDATE → 立刻提交，
  一次性完成，不留未提交的写给后面的代码。
- `backup()`：调 `con.backup()` 前先 `con.commit()`。
- `user_for_token`：`last_used` 为 NULL 当作「刚用过」并补写，不当 1970 年。
- 备份脚本里的 `docker compose exec` 加 `timeout 300`，卡住也不会每天积一个进程。

### 可复用的规则

- **迁移要么不做，要么一个事务做完并立即提交**；不能让 DDL（自动提交）和 DML（挂着）分在两个边界上。
- **库的「部署后第一次被打开」也是一条代码路径**：谁先连上谁做迁移，备份、CLI、定时任务都可能是那一个。
- 已固化为：`tests/mobile/test_mobile_admin.py` 的 `test_migration_is_committed_before_the_connection_is_used`、
  `test_backup_of_an_old_database_finishes`、`test_token_with_null_last_used_still_works`（前一条旧代码必挂）。

---

## 2026-12-05 · 「收盘价」标签：最近一份扫描的价不一定是收盘价

### 经过

TODO 里写「公开模式价格只显示扫描时的收盘价」，Copilot 在 #66 指出：开盘扫描用的是盘中价，自选页的
`close` 直接取最近一份扫描的 `tech.close`，开盘扫描之后它就是盘中价，标成「收盘价」会误导。属实，TODO
已改成固定取最近一个已收盘交易日的价，标签带日期。

### 可复用的规则

- **给价格贴「收盘价」之类的标签前，先查这个数在一天里哪些时刻会被谁改写**。同一字段被开盘、尾盘两种
  扫描轮流覆盖时，标签要么跟着来源变，要么固定只认一种来源。

---

## 2026-12-05 · 手机接口逐字段挑数，5 年分位算了却一直没传出去

### 发生了什么

用户问「PE 分位只有 10 年和 3 年，我们不是有 5 年吗」。pe_rank 每天都算 r10 / r5 / r3，网页三列都显示；
手机卡片的 `valuation_from` 手工挑字段时只拿了 r10、r3，app 也就只放了两格。近 3 年 P10/50/90、
30 天修正的 ↓ 标记同样没传。没有任何测试会因为「少传一个字段」失败。

### 改了什么

- `valuation_from` 补上 r5、p3（还原口径优先）、未来 12 个月 PE、EPS 增速、P/S、fy2_down、hg_low；
  `test_valuation_carries_r5_band_ntm_growth_ps` 钉住。
- 同一个 PR 里把网页的列也理了一遍：营业线 5 列合 1 列、本财年 PE 换成未来 12 个月 PE、加 EPS 增速和 P/S。

### 可复用的规则

- **给另一个端做适配层时，测试要对照源数据逐项列出「传 / 不传」**，不传的写明原因。只断言传了什么，
  漏传永远是绿的。
- 已固化为：`tests/services/test_ticker_card_service.py` 的 `test_valuation_carries_r5_band_ntm_growth_ps`。

---

## 2026-12-06 · 红米后台收不到推送：Expo 发的是数据消息，换成 Firebase 直发通知消息

### 发生了什么

MOBILE_PUSH 开了以后，红米 Note 15（HyperOS）在 app 退到后台时收不到通知，打开 app 才一起冒出来。
Expo 回执全是 ok。开自启动、省电不限制、在最近任务里锁住都没用。微信正常、Slack 也有同样的问题。

### 原因

Expo 发到安卓的是**数据消息**，要 app 自己（expo-notifications）处理后弹出；HyperOS 冻住后台的 app，
消息就卡住。另外 Expo 默认 normal 优先级，会被省电压着，要显式 `priority: "high"`。

### 改了什么

- 新版 app 登记时多报一个 Firebase 设备号（tickerwing#12），服务器配了服务账号密钥就直接调
  FCM HTTP v1 发**通知消息**，高优先级、发到高重要性的 `alerts` 渠道（老的 `default` 渠道重要性改不了，不弹横幅）。
- 失败一律退回 Expo；只有 `UNREGISTERED` 才清设备号。同一台手机挂几行只发一次、只退一次；
  Expo 那边临时失败整份重来时，已经直发到的不再发；设备号只留在最新登记它的用户名下（Copilot 提的四个重复 / 串号场景）。
- 密钥只放在 droplet 的 `deploy/secrets/`，`.gitignore` 和 `.dockerignore` 都排除。

### 可复用的规则

- **推送没到，先分清是数据消息还是通知消息**，再看优先级；回执 ok 只说明推送服务收下了，跟手机弹不弹无关。
- **别凭印象说「通知消息由谷歌服务直接显示、不叫醒 app」**：模拟器 logcat 显示它仍然经广播启动 app 进程，
  由 app 里的 Firebase 库弹出（只是不用等 JS）；强行停止的 app 两种都收不到（`result=CANCELLED`）。
  机制要用 logcat 实测再写进文档。
- 一条通知经两条通道发时，重试、去重、换号、换账号都要按「一台手机」而不是「一行记录」想。
- 已固化为：`tests/mobile/test_mobile_fcm.py`（16 个：错误分类、退回、去重、重试不重发、换号重发、换账号摘号）。

---

## 2026-12-07 · 摘要数字核对：`\w` 含汉字、写对的数被判错（#82）

### 现象

给财报速看加「摘要里的每个数都要在原文里找得到」时，第一版正则用 `\b` / `\w` 做边界，
「增长103%」整个被跳过、没核对；自审时又发现「提升1.4个百分点」「10,200 百万美元」这类写对了的数
被判成错数，整段摘要会被删掉。

### 原因

- Python 的 `\w`（因而 `\b`）在 str 上匹配汉字，「长」和「1」之间不算词边界。
- 百分点差是两个百分比相减，原文里不会直接出现；中文量级词（百万 / 千 / 十亿）没进换算表。

### 改了什么

- 边界只看 ASCII：`(?<![A-Za-z0-9.])…(?![A-Za-z0-9])`。
- 量级加 百万 / 千 / 十亿；「个百分点 / pp / bps」对原文写出的 basis points / percentage points，
  或**同一行**两个百分比之差（跨行配对几乎什么差值都凑得出来，不做）。

### 可复用的规则

- 中英混排的正则别用 `\b` / `\w` 当数字边界，写明 ASCII 字符类。
- 校验模型输出时，先列出「写对了但形式不同」的说法（换单位、算差值、换量级），否则校验会把好输出删掉；
  放宽时限定配对范围，别放成什么都能过。
- 已固化为：`tests/services/test_earnings_extract.py` 的 `test_summary_*` 和 `test_percentage_point_diffs_do_not_pair_across_lines`。

---

## 2026-12-25 · 没有人买入，却会推「内部人买入」

**现象**：全仓库审查时把扫描往后模拟出来的，还没在线上发生。两种：最早一笔买入满 180 天滚出窗口，用户收到「近 180 天 1 名
内部人买入」；同一份买入一直在，满 90 天会原样再推一次。

**机制**：内部人汇总是滚动窗口，事件编号用的是窗口里的笔数和人数，变少也是「变了」。推送账本每条只记第一次出现的时间，
留 90 天，而一笔买入会在扫描里挂 180 天，账先被删掉。

**为什么没早发现**：测试只喂相邻一两天的扫描，也只测过笔数变多。账本的保留天数和扫描的窗口天数在两个仓库里，没有放在一起
看过。

**改了什么**：编号改成每一笔买入的「谁、哪天买的、那天第几笔」，有没报过的那一笔才推；修正申报（4/A）换了申报号也认得出是同一笔。
账本每见到一次就刷新时间。换编号后的第一轮先认旧编号，只记不推。

**教训**：给滚动窗口里的东西编号，用里面每一件的身份，不要用汇总数。去重账本的保留期要从「最后一次见到」算起。

已固化为：tests/mobile/test_mobile_push.py、tests/mobile/test_mobile_feed_history.py。

---

## 2026-12-26 · 自己加的票当天的事晚一天才推，动态页里没有

**现象**：全仓库审查时发现。用户加的、默认名单以外的票当天跌破 20 日线、交了 8-K，动态页没有，推送第二天才来。

**机制**：scanner 一次扫描把 `latest-close.json` 写两遍，`generated_et` 相同。第一遍里用户加的票照抄上一份，几分钟后
第二遍才是这次算的。这边拿 `generated_et` 当「这份处理过没有」的依据，看到第一遍就记成处理完了，第二遍被跳过。

**为什么没早发现**：主名单的票第一遍就是新的，看主名单一切正常。两遍写盘只写在 scanner 的注释里，契约文档没有；
这边的测试都是写一遍。

**改了什么**：历史快照同名但内容变了就换掉。推送第一遍只处理主名单，第二遍（有 `extra_meta`）游标多个 `+extra`，
再处理其余的。两遍写盘写进 docs/contracts.md。

**教训**：拿时间戳当文件的身份，要先确认对方不会用同一个时间戳写两次。跨仓库的文件怎么写（写几遍、哪一遍是全的），
和字段一样要写进契约。

已固化为：tests/mobile/test_mobile_push.py `test_own_tickers_wait_for_the_second_pass`、
tests/mobile/test_mobile_feed_history.py `test_second_pass_of_a_scan_replaces_the_first`。

---

## 2026-12-26 · 「没有数据」被当成一个值拿去比

**现象**：同一次审查，三处是同一个毛病。一只票某天没取到日线，推「右侧持仓 → 数据不足」，第二天再推反过来的一条，
中间真跌破价值区下沿反而不推。取价失败一次，刚取到的好价被空值盖掉一分钟。没查过的申报在个股页显示成「没有」。

**机制**：缺数据的那一份照样写进快照、缓存或界面，后面的比较和显示分不出「没有」和「不知道」。

**改了什么**：没取到的沿用上一份（快照一直留到下次取到，报价最多 5 分钟）；申报和内部人的空值分成没查、查失败、
外国发行人、真没有，前三种都写出原因。

**教训**：要拿两次的结果作比较，取不到的那次就不能存进去。界面上的「没有」只能在确实查过之后才写。

已固化为：tests/mobile/test_mobile_push.py `test_day_without_quotes_is_not_a_state_change`、
tests/mobile/test_mobile_quotes.py `test_one_failed_fetch_keeps_the_last_good_price`、
tests/mobile/test_mobile_extras.py `test_card_says_why_filings_are_empty`。
