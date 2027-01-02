# LESSONS —— 事故与教训

出了会影响结论的问题就往这里记一条。格式固定四段：**现象 / 机制 / 为什么没早发现 / 改了什么**。
「为什么没早发现」是重点——机制层面的 bug 修一次就没了，检测盲区不写下来会一犯再犯。

条目按领域分在 `docs/lessons/` 下，这里是总目录（按日期）。新条目写进对应领域的文件末尾，再在下表加一行：

| 领域 | 文件 |
|---|---|
| 估值、PE 带、Watchlist PE 批量表的口径 | [docs/lessons/valuation.md](docs/lessons/valuation.md) |
| SEC 数据和网页财务图表 | [docs/lessons/data.md](docs/lessons/data.md) |
| 手机 app（TickerWing）后端 | [docs/lessons/mobile.md](docs/lessons/mobile.md) |
| 测试、重构、工程流程 | [docs/lessons/engineering.md](docs/lessons/engineering.md) |

| 日期 · 标题 | 领域 |
|---|---|
| 2026-08-17 · 历史 PE 带止于 10 个月前，四个消费面一个都没说 | [valuation](docs/lessons/valuation.md) |
| 2026-08-17（续）· 修披露的那次改动，自己写错了口径 | [valuation](docs/lessons/valuation.md) |
| 2026-09-19 · 「重估收益污染了 ETR」是个想当然——税注里根本没这条 | [valuation](docs/lessons/valuation.md) |
| 2026-09-19（续）· 同一个盲区的一整族：能用 XBRL 算的比率，解释在附注里 | [valuation](docs/lessons/valuation.md) |
| 2026-09-19（三）· 关键词特异性 >> 预算：覆盖率和内容质量是两个方向相反的指标 | [valuation](docs/lessons/valuation.md) |
| 2026-09-19（四）· 阈值探测器被自己的数据否决；必填字段第一次做成可执行的 | [valuation](docs/lessons/valuation.md) |
| 2026-09-19（五）· 为了验证带子的滞后，我重写了一遍带子，撞上了它防的那个东西 | [valuation](docs/lessons/valuation.md) |
| 2026-09-25 · 战略持股：一块价值掉在三条腿的缝里，而加回来的每条路都可能重复计算 | [valuation](docs/lessons/valuation.md) |
| 2026-09-29 · MCD 的股数少了六个零，四道护栏各自"正确地"把它藏了起来 | [valuation](docs/lessons/valuation.md) |
| 2026-09-30 · ENIC：同一道量纲校正，地板在错的货币里判 | [valuation](docs/lessons/valuation.md) |
| 2026-09-30 · ADR 比例：数字认不出的，要读封面；封面也会错 | [valuation](docs/lessons/valuation.md) |
| 2026-10-02 · NaN 收盘：pe_band 早就防住了，pe_rank 拿同一份数据又踩了一次 | [valuation](docs/lessons/valuation.md) |
| 2026-10-02 · 一次性项：「双侧」守卫实际只有一侧，而我的第一版修法又拿两种口径相比 | [valuation](docs/lessons/valuation.md) |
| 2026-10-12 · Yahoo PEG 删掉；GOOG 的 tPE 17.5 没算错，错在口径 | [valuation](docs/lessons/valuation.md) |
| 2026-10-19 · 增发 patch：pytest 1028 条全绿，财务图表页一行 JS 都没跑 | [engineering](docs/lessons/engineering.md) |
| 2026-11-17 ~ 19 · 外国发行人 TTM PE 兜底：每过一道核对，Yahoo 就再露一个坑 | [valuation](docs/lessons/valuation.md) |
| 2026-11-30 · 外国发行人财务图表：一句「没有季度营收数据」背后是三种情况 | [data](docs/lessons/data.md) |
| 2026-11-30 · SEC companyfacts 漏收年报：数据接口不等于申报本身 | [data](docs/lessons/data.md) |
| 2026-12-04 · 手机账号库：部署后第一次备份卡死，顺带把所有人的 token 判成过期 | [mobile](docs/lessons/mobile.md) |
| 2026-12-04 · ETF 合成 PE：Yahoo 预期 EPS 的币种看 earningsCurrency，不看 financialCurrency | [valuation](docs/lessons/valuation.md) |
| 2026-12-04 · QQQ 持仓：发行商接口一断，只有缓存兜底等于在等调仓那天出错 | [valuation](docs/lessons/valuation.md) |
| 2026-12-05 · 「收盘价」标签：最近一份扫描的价不一定是收盘价 | [mobile](docs/lessons/mobile.md) |
| 2026-12-05 · 手机接口逐字段挑数，5 年分位算了却一直没传出去 | [mobile](docs/lessons/mobile.md) |
| 2026-12-05 · ⇡ 在线上漏标：date 和 ISO 字符串比较，测试只喂了字符串 | [valuation](docs/lessons/valuation.md) |
| 2026-12-06 · 红米后台收不到推送：Expo 发的是数据消息，换成 Firebase 直发通知消息 | [mobile](docs/lessons/mobile.md) |
| 2026-12-07 · 摘要数字核对：`\w` 含汉字、写对的数被判错（#82） | [mobile](docs/lessons/mobile.md) |
| 2026-12-09 · 拆包时 try 里的延迟导入留着旧路径，测试几乎抓不到 | [engineering](docs/lessons/engineering.md) |
| 2026-12-09（续）· 按语法树拆文件时，`a, b = 0.08, 0.01` 这种常量会被漏掉 | [engineering](docs/lessons/engineering.md) |
| 2026-12-10 · GOOG 两年 PE 样本被「陈旧守卫」整段剔掉：股数的可知日记晚了 | [valuation](docs/lessons/valuation.md) |
| 2026-12-10（续）· 全表复查：同一类「可知日记晚」还有两种形态（COST fp=Q4、MO BasicAndDiluted） | [valuation](docs/lessons/valuation.md) |
| 2026-12-10（再续）· 利润爬升被当成一次性畸变剔掉；本财年预期含一次性项让增速变负 | [valuation](docs/lessons/valuation.md) |
| 2026-12-15 · 战略持股金额只有上限核对；「让模型抄原文」这个直觉修法会误杀对的数 | [valuation](docs/lessons/valuation.md) |
| 2026-12-17 · 首次实跑就露出三个洞：旗全绿不等于判断对 | [valuation](docs/lessons/valuation.md) |
| 2026-12-25 · 分部利润表就在财报里，两个模型却都在猜 | [valuation](docs/lessons/valuation.md) |
| 2026-12-25（续）· 数早就取到了，没人递给判断层（融资租赁、未开始的租约、期后文件正文） | [valuation](docs/lessons/valuation.md) |
| 2026-12-25 · 一只票查不到，整个 PE 任务当场退出：SystemExit 不是 Exception | [engineering](docs/lessons/engineering.md) |
| 2026-12-25（续）· 限制写了，但排在了要防的那件事后面 | [engineering](docs/lessons/engineering.md) |
| 2026-12-25（续二）· 8-K 带 Item 2.02 不等于业绩已公布 | [valuation](docs/lessons/valuation.md) |
| 2026-12-25（续三）· 亏损公司一直显示六年前的 PE | [valuation](docs/lessons/valuation.md) |
| 2026-12-25（续四）· 指数 PE 里外推的那一年，被一只低基数股票带偏 | [valuation](docs/lessons/valuation.md) |
| 2026-12-25 · 没有人买入，却会推「内部人买入」 | [mobile](docs/lessons/mobile.md) |
| 2026-12-26 · 特斯拉的估值约六成会在最后一步失败，因为 EPS 先取了整 | [valuation](docs/lessons/valuation.md) |
| 2026-12-26 · HOOD 的「合计」行被当成一个占 47% 的客户 | [data](docs/lessons/data.md) |
| 2026-12-26 · 同一家公司的数，不等于能加在一起 | [data](docs/lessons/data.md) |
| 2026-12-26 · 合计对得上，明细照样可以全错 | [data](docs/lessons/data.md) |
| 2026-12-26 · 部分失败时，提示、缓存、停手三件事要一起改 | [engineering](docs/lessons/engineering.md) |
| 2026-12-26 · 霍尼韦尔的 P/S 低了四分之一：分拆被当成了拆股 | [valuation](docs/lessons/valuation.md) |
| 2026-12-26 · 两版对比说「69 家完全一样」，其实两边都是空的 | [engineering](docs/lessons/engineering.md) |
| 2026-12-26 · 自己加的票当天的事晚一天才推，动态页里没有 | [mobile](docs/lessons/mobile.md) |
| 2026-12-26 · 「没有数据」被当成一个值拿去比 | [mobile](docs/lessons/mobile.md) |
| 2026-12-26 · SEC 断一下，速看就说「没找到新闻稿附件」 | [mobile](docs/lessons/mobile.md) |
| 2026-12-26 · 数字在原文里找得到，不等于抄对了 | [mobile](docs/lessons/mobile.md) |
| 2026-12-26 · 一条通用的线，把正常赚钱的公司当成快不赚钱的 | [valuation](docs/lessons/valuation.md) |
| 2026-12-26 · 引擎算得再准，也救不了喂错的材料和写错的单位 | [valuation](docs/lessons/valuation.md) |
| 2026-12-26 · 下载页写着「完成」，包里却少了东西 | [data](docs/lessons/data.md) |
| 2026-12-26 · 先扣额度再检查，填错邀请码几次就一小时不能注册 | [mobile](docs/lessons/mobile.md) |
| 2026-12-26 · 每天都写着「已存」，存的是同一份旧库 | [engineering](docs/lessons/engineering.md) |
| 2026-12-29 · 数字都对，「超预期 +14.5%」却会误导 | [mobile](docs/lessons/mobile.md) |
| 2026-12-31 · 数值被程序纠正了，报告文字还是错的 | [valuation](docs/lessons/valuation.md) |
| 2027-01-01 · 模型说红旗解决了，引擎算出来没有 | [valuation](docs/lessons/valuation.md) |
| 2027-01-02 · AMZN 的 578B 在手订单：汇总接口没有，不等于公司没披露 | [data](docs/lessons/data.md) |
