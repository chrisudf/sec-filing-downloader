# 📊 EDGAR 财报下载器 (sec-filing-downloader)

输入美股股票代码，自动从 **SEC EDGAR 官方数据库** 查找并批量下载财报文件（10-K / 10-Q / 20-F / 6-K），
按 `代码_表单_报告期` 统一重命名后打包成 zip，作为后续 DCF / PE 估值分析的数据底座。

> 第一阶段目标：**搜索 → 下载 → 重命名**。财务数据提取与估值模型见 [TODO.md](TODO.md)，
> 口径类事故的复盘见 [LESSONS.md](LESSONS.md)。

## ✨ 功能

- 🔍 **代码查询**：ticker → CIK 自动映射（SEC 全量 1 万+ 上市主体，每日缓存）
- 🏢 **公司信息卡**：公司名、交易所、最新年报/季报日期
- 📥 **批量下载**：任选季报（10-Q / 6-K）、年报（10-K / 20-F），支持中概股等外国发行人
- 📌 **快捷模式（默认）**：「最新一份 / 最新两份」——每种选中类型各取最新 N 份；估值场景通常这就够了（一份 10-K 自带 3 年利润表对比）
- 🗓️ **自定义范围**：按「季度 + 年份」起止筛选（按报告期 reportDate 过滤），可勾选"到最新"，用于拉长期历史
- 🏷️ **自动重命名**：`NVDA_10-K_2025-01-26.htm` 这样的可排序文件名，重名自动去重
- 📦 **打包下载**：zip 内附 `manifest.csv`（表单、报告期、提交日、原始 URL 溯源）
- ✅ **SEC 合规**：User-Agent 携带联系邮箱；请求间隔 0.12s（限速 10 req/s 之内）
- 🕵️ **内部人交易卡片**（财务图表页）：SEC Form 4 的买卖点画在股价线上——公开市场买入 /
  私募认购 / 自主卖出 / 10b5-1 计划卖出分开；扣税、行权、授予、赠与、员工购股计划只进明细表
- 📱 **手机页**（`/pwa/`）：读 watchlist-scanner 最近的尾盘 / 开盘 / 盘前报告，可以添加到主屏幕、
  有新动作时推送通知（Web Push），断网时显示上次存下来的内容。见下面「手机页」一节
- ⚡ **财报速报**（`/pwa/#flash`）：watchlist 里的公司业绩 8-K 一到 EDGAR，就取新闻稿、抽出营收 / EPS /
  指引、和事先存好的一致预期比、推到手机。每个数字都要能在原文里逐字找到。见下面「财报速报」一节
- 🚨 **持仓风险提醒**（`/pwa/#portfolio`）：读持仓面板（ibkr-portfolio）算好的红线结论，只在出现
  新的超线条目时推送，一直挂着的不重复提醒。见下面「持仓风险提醒」一节
- 📊 **一键估值报告**：输入代码 → bear/base/bull 三情景 Excel（PE 法 + 十年 FCFF DCF + SOTP +
  反向 DCF + 敏感性），**AI 只定假设并注明财报出处，数字全部由确定性引擎计算并经公式复算验证**

## 🏗️ 架构

```mermaid
flowchart TB
    subgraph Browser["浏览器（static/index.html 单页）"]
        UI["下载 SEC 文件"]
        VB["生成估值报告（进度轮询）"]
    end
    subgraph Server["FastAPI (app/)"]
        M["main.py 路由"]
        E["edgar.py<br/>EDGAR 客户端"]
        VS["valuation_service.py<br/>估值任务管道"]
    end
    subgraph VAL["valuation/ 确定性计算层（零 LLM）"]
        FF["fetch_facts.py<br/>XBRL 取数+TTM"]
        EX["extract_sections.py<br/>财报关键章节定位"]
        EN["engine.py<br/>PE/DCF/SOTP/反向DCF"]
        BR["build_report.py<br/>六表 Excel"]
        VR["verify_report.py<br/>公式复算验证"]
    end
    J["判断层 LLM（claude -p 无头 /<br/>VALUATION_JUDGMENT_CMD 可切 API）<br/>只输出假设 JSON+出处"]
    SEC["SEC 官方接口<br/>tickers / submissions / Archives / XBRL companyfacts"]
    UI -- "POST /api/download" --> M --> E --> SEC
    VB -- "POST /api/valuation" --> VS
    VS --> FF --> SEC
    VS --> E
    VS --> EX --> J
    J -- "假设 config（schema 硬校验）" --> VS
    VS --> EN --> BR --> VR
    VS -- "zip：财报+Excel+假设留档" --> VB
```

**下载数据流**：ticker → `company_tickers.json` 查 CIK → `submissions/CIK##########.json` 拿提交记录
（超出最近 1000 条自动拉分页）→ 按表单类型 + 报告期过滤（6-K 智能挑选 + 自动带 EX-99 附件）→
统一重命名 → zip 返回。全程无数据库，只依赖 SEC 公开接口。

**估值三层分工**（防幻觉的核心设计）：
1. **数据层**（零 LLM）：XBRL companyfacts 结构化取数——多标签合并、Q4 推导、
   TTM（损益=四季加总；现金流=年度+YTD差额）
2. **判断层**（LLM，唯一的 AI 环节）：读代码定位好的财报章节摘录，只输出假设 config
   （增速/利润率/倍数/WACC/FCF路径 + 每条依据与出处）；服务器注入价格/股本等事实并做
   schema 硬校验，不合格自动重试——**LLM 永远不碰算术**
3. **计算层**（确定性 Python）：引擎算出全部数字 → Excel 里所有结果是引用黄色假设格的活公式 →
   `formulas` 包独立复算 16~17 个关键单元格与引擎交叉核对（交易区间块在时多一项），全部一致才交付

## 📁 目录结构

```
sec-filing-downloader/
├── app/
│   ├── main.py                # FastAPI 入口：/api/company、/api/download、静态托管
│   ├── edgar.py               # SEC EDGAR 客户端：查询、过滤、下载、重命名、打包
│   ├── valuation_service.py   # 估值任务管道：/api/valuation 提交/轮询/下载
│   ├── pe_rank_service.py     # Watchlist PE：/api/pe_rank 读最近一份 + 后台刷新
│   ├── offering_service.py    # 最近定价增发 + ATM：/api/offering/{ticker}，财务图表页顶部一行
│   ├── offering_cover.py      # 424B 招股书封面解析（发行价/定价日/前收盘/一二级；ATM 额度/续展/修订）
│   └── atm_sales.py           # 10-Q/10-K 附注 ATM 实际成交（股数/均价，尽力而为）
├── static/
│   ├── index.html             # 深色主题单页前端（原生 JS，无构建步骤）
│   └── watchlist.html/.js     # Watchlist PE 分位页（入口在首页右上角）
├── scripts/
│   └── pe_rank_weekly.ps1     # 注册/删除每周定时任务（Windows 任务计划程序）
├── valuation/                 # 估值确定性计算层 + 判断层提示词
│   ├── fetch_facts.py         # XBRL companyfacts 取数（多标签合并/Q4推导/TTM/SBC/带子/Ro40）
│   ├── pe_band.py             # 历史 PE/P.S/P.TBV 分位带（三口径 + 畸变剔除 + 逆向匹配）
│   ├── pe_rank.py             # watchlist 批量表：当前 PE 的 10/5/3 年分位 + 本/下财年 PE
│   ├── extract_sections.py    # 财报关键章节定位（分部/税率/capex/流动性）
│   ├── judgment_prompt.md     # 判断层提示词（假设 schema + 检查清单）
│   ├── engine.py              # PE 法 / 十年 FCFF DCF / SOTP / 反向 DCF / 交易区间 / 敏感性
│   ├── build_report.py        # 六表 Excel（假设=黄色活格，全表公式联动）
│   ├── verify_report.py       # formulas 包独立复算，16~17 项交叉核对
│   ├── compare.py             # 两次运行对比（基本面/假设漂移/结论变动）
│   ├── vintages.py            # 估值快照归档：按报告期存，同期多次运行=多样本
│   ├── trend.py               # N 期趋势视图：变化 vs 组内采样噪声的显著性对照
│   └── README.md              # 流水线用法与 config schema
├── jobs/                      # 估值任务工作目录（gitignore）
├── reports/                   # 手动生成的报告（gitignore）
├── requirements.txt
├── README.md
├── TODO.md                    # 路线图
└── LESSONS.md                 # 事故与教训（口径类问题必读）
```

## 🚀 快速开始

> **依赖全部声明在 `requirements.txt`**（FastAPI/uvicorn/httpx/openpyxl/formulas/yfinance/beautifulsoup4/lxml），
> 干净 venv 里 `pip install -r requirements.txt` 一次装齐即可。
> 每个估值步骤都是独立子进程运行，务必**用 venv 的 Python 启动服务器**（子进程继承它的解释器）——
> 别用系统/pyenv 的 python 起服务，否则子进程找不到这些包。

### macOS / Linux

```bash
git clone https://github.com/chrisudf/sec-filing-downloader.git
cd sec-filing-downloader
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
# SEC 合规：配置联系邮箱（二选一，推荐用文件——持久且已 gitignore）
echo "you@example.com" > .sec_email          # 项目根目录文件
export SEC_EMAIL="you@example.com"           # 或环境变量（仅当前终端会话有效）
.venv/bin/python -m uvicorn app.main:app --port 8756
# 打开 http://127.0.0.1:8756
```

### Windows (PowerShell)

```powershell
git clone https://github.com/chrisudf/sec-filing-downloader.git
cd sec-filing-downloader
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
# SEC 合规：配置联系邮箱（二选一）
"you@example.com" | Out-File -Encoding ascii .sec_email  # 项目根目录文件（已 gitignore，推荐）
$env:SEC_EMAIL = "you@example.com"                       # 或环境变量（仅当前会话）
.venv\Scripts\python -m uvicorn app.main:app --port 8756
# 打开 http://127.0.0.1:8756
```

> **一键估值报告**额外依赖判断层 LLM：默认调用本机 **Claude Code CLI**（`claude -p` 无头模式），
> 需先装好 `claude` 并 `claude /login` 登录；路径可用 `CLAUDE_CLI_PATH` 覆盖，
> 整个判断层命令可用 `VALUATION_JUDGMENT_CMD` 换成任意"stdin 收 prompt、stdout 出 JSON"的程序。
> 只用"下载财报"功能则**不需要** claude CLI。

## 🔌 API

### `GET /api/company/{ticker}`

```json
{
  "ticker": "NVDA",
  "cik": 1045810,
  "name": "NVIDIA CORP",
  "exchanges": ["Nasdaq"],
  "fiscalYearEnd": "0126",
  "latest": { "10-K": { "filingDate": "...", "reportDate": "..." }, "10-Q": { "..." : "..." } }
}
```

### `GET /api/insider/{ticker}?years=1|2`

财务图表页「内部人交易」卡片的数据：`rows`（已分类的 Form 4 交易，新的在前，带申报日、
是否间接持有、是否修正申报、迟报工作日、原文链接）、`prices`（日收盘，画点用）、`markers`
（同日同类合成一个点）、`summary`（各类笔数/人数/金额、最近一次买入、30 天内是否多人买入）、
`warning`（取不到股价 / 本次有申报没拉到）。

### `GET /api/ticker_card/{ticker}`

单票页顶部的概况卡（`app/ticker_card_service.py`，2026-11-29）：一行状态 + 估值 / 技术面 / 状态 /
日程 / 近 7 天 SEC 申报 / 内部人 / 持仓。只读本机文件、不联网，每块带自己的数据日期，缺一块
只标"没有"：

- 估值：`reports/pe_rank/` 最近一份里这只票那一行（有一次性项时用还原口径，同表）
- 技术面、价值区、财报 / 除息、8-K 与增发、内部人：watchlist-scanner 最近一份开盘/尾盘报告的
  JSON（`latest-open/close.json`，取较新的；本机只有 `-manual` 时退到它并标"手动"），价值区取自
  `watchlist.toml`。目录默认同级 `../watchlist-scanner`，`SCANNER_DIR` 可改
- 筹码峰：同一份 scanner 报告里的 `tech.vp`（3 / 6 / 12 个月成交量分布，scanner 的
  `volprofile.py` 算），卡片画三列小直方图：价值区内实色、POC 加深、◀ = 收盘所在档；
  旧报告没有这个字段就不显示这一行。只描述成交集中在哪——scanner 的回测（watchlist 2011–26 日线）
  显示密集区不挡跌也不挡涨，所以卡片不写支撑 / 阻力，也别拿它选行权价
- 持仓：ibkr-portfolio 的持仓快照 `U*.json`（两户合计），配 `IBKR_DIR` 才读；本机开发默认
  `../ibkr-portfolio/uploads`。线上站点在 Caddy basic_auth 后面（与 IBKR 面板同一层）

顶上一行由模板拼（同一个数只取一个来源）：如 `下财年 PE 21.0x · TTM 28.0x（10 年 P35） ·
价值区上方 +10% · 趋势上方 · 财报 12-10 · 除息 12-01`，有持仓时接着列股数和期权张数。

### `POST /api/download`

```json
{
  "ticker": "NVDA",
  "report_types": ["quarterly", "annual"],
  "mode": "latest",
  "latest_count": 1,
  "start_year": 2023, "start_quarter": 1,
  "to_latest": true,
  "end_year": null, "end_quarter": null
}
```

`mode: "latest"`（默认）时每种类型各取最新 `latest_count` 份，忽略时间范围字段；
`mode: "range"` 时按 `start_*` / `end_*` / `to_latest` 的季度区间过滤。

返回 `application/zip`（响应头 `X-File-Count` 为文件数），zip 内含重命名后的财报 + `manifest.csv`。

### `POST /api/valuation` → `{job_id}`

`{"ticker": "NVDA"}` 提交估值任务（单并发）。
判断层默认走本机 Claude Code（`claude -p --model opus`，需先 `claude /login`；模型可用
`VALUATION_MODEL` 覆盖——默认 opus 因 sonnet 判断层同输入采样全距实测达 25.7%，
路径可用 `CLAUDE_CLI_PATH` 覆盖，整个判断层命令可用 `VALUATION_JUDGMENT_CMD` 替换成
任何"stdin 进 prompt、stdout 出 JSON"的程序）。

假设连续性（v2，2026-07-22 起**默认开启**，仅 standard 模式自动持久化）：每次 gate-clean
（无诊断红旗）的假设留档自动持久化到 `prev_configs/{ticker}.json`，下次运行注入判断层
并要求"无新证据不改数、改数必须留痕"。出现新报告期 / 现价变动 >15% / 语义版本不符时
自动作废重建。`VALUATION_NO_CONTINUITY=1` 关闭；`VALUATION_PREV_CONFIG=<path>` 显式指定基准文件。

### `GET /api/valuation/{job_id}` / `GET /api/valuation/{job_id}/result`

轮询进度（九个步骤逐步显示）；完成后下载 zip（财报原件 + manifest + 估值 Excel + 假设留档 config.json）。

## 📈 跨期跟踪（CLI）

价值投资的实际用法是"新财报出来 → 基本面变没变 → 更新估值"，两个工具覆盖这一步：

```bash
# 两期对比：基本面变化 / 假设漂移 / 结论变动
python valuation/compare.py 旧_valuation.json 新_valuation.json

# N 期趋势：一行一个报告期，看估计值被怎么修正
python valuation/trend.py MSFT
python valuation/trend.py MSFT --ingest 历史bundle里的*_valuation.json   # 回填归档
```

```bash
# 参考表复刻：财年一致预期 EPS × PE 带 -> 价值交易区间 + 中位价 + EPS 修正轨迹
python valuation/ref_table.py AMZN you@example.com
```

`ref_table.py` 复刻「前瞻 EPS × 历史 PE 带」类参考表的公式（区间=PE带×财年EPS，中位价=PE中位×EPS）：
EPS 用 yfinance 免费一致预期（0y/+1y 财年口径 + 90 天修正轨迹，一次性项目污染 GAAP consensus 时自动预警），
带子默认 pe_band 分位数、可在 `ref_table_overrides.json` 钉死手拍带（输出自动给逆向匹配：框住历史的百分之几）。
每次运行快照进 `ref_snapshots/`，攒出参考表「一行一个季度」的修正轨迹。与估值管线的三情景互为对照。

```bash
# watchlist 批量：当前 PE 在近 10/5/3 年的分位 + 本/下财年 PE，一票一行
python valuation/pe_rank.py                    # 票单 = ../watchlist-scanner/watchlist.toml
python valuation/pe_rank.py --tickers MSFT,NVDA   # 部分表写 *-manual.*，网页不读、不盖当天整表
```

`pe_rank.py` 把 pe_band（trailing 口径，GAAP 与营业线两组）和 yfinance 一致预期拼成一张表，
写 `reports/pe_rank/pe_rank_YYYY-MM-DD.{md,csv,json}`。ETF/指数跳过（SEC 无 EPS），外国发行人与
刚转盈的票只出前瞻列。`†` = 当前 TTM 窗口被畸变守卫剔除（AMZN/GOOG 2026Q2 私募重估型），
此时看营业线那组；`⚠` 标在「本财年 PE」格 = 本财年一致预期疑含一次性收益。注意 Yahoo 的
forwardPE 是**下财年**预期，不是 NTM。美股盘中跑会拿到盘中价，报告头与网页都会标出。
「下财年修正(30天)」= Yahoo eps_revisions 近 30 天上调/下调家数 · 一致预期较 30 天前（亏损股报
绝对值）；`↓` 标在「下财年 PE」格 = 30 天下调 ≥5 家、下调多于上调，**且**一致预期确实下降
（分母在被下修，PE 便宜得不实）。门槛看的是下调家数，不是净数：↑4/↓5 也算（净下调只有 1 家）。
只做展示、未经回测；快照只在 watchlist-scanner 存（`data/eps_revisions.csv`）。

**网页**：首页右上角「📋 Watchlist PE」→ `/watchlist.html`，读最近一份 json；「刷新」在后台
重跑（约 5 分钟，逐票进度），可按分位/下财年 PE 排序，点票名开财务图表。

![Watchlist PE 分位页](docs/watchlist.png)

**每周定时**（分母一季度才跳一次，每周一次 + 财报季手动补跑就够）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\pe_rank_weekly.ps1              # 周六 08:00（本机时区）
powershell -ExecutionPolicy Bypass -File scripts\pe_rank_weekly.ps1 -Unregister  # 删除
```

后台静默运行，错过时点（电脑没开）下次可用时补跑，日志追加到 `reports/pe_rank/scheduled.log`。

`trend.py` 与普通趋势表的区别在于**把季度间的变化和同一报告期内的采样噪声放在一起看**。
判断层有运行间噪声（MSFT 实测 base 综合目标价 CV 2.4%，NVDA bear CV≈12%），
所以 vintage 按**报告期**归档、同期多次运行存为多个样本，相邻期用
`|Δ|/SE`（`SE=sqrt(sd1²/n1+sd2²/n2)`）判断变化是否可与噪声区分：
`<1` 噪声内 / `1~2` 弱信号 / `≥2` 显著。这不是统计检验（n=3 时秩检验到不了 p<0.05），
只是把噪声量级摆到变化旁边做量纲对照——**要有意义，每个报告期至少跑 3 次**。

归档在 `vintages/{TICKER}/{report_end}.json`，服务端每次估值完成后自动写入。

## 🕵️ 内部人交易卡片

财务图表页的「内部人交易」卡片，数据直接来自 SEC Form 4（`valuation/fetch_insider.py`），
和 watchlist-scanner 的内部人买入提醒是同一套分类规则：那边只推 ≥$2.5 万的公开市场买入，
这里是研究视图，买卖全列。

![内部人交易卡片（HOOD）](docs/insider.jpg)

分类要点（都是拉真实申报撞出来的，详见 scanner 仓库 lesson.md 2026-10-05）：

- **代码 P 不等于公开市场买入**：员工购股计划（TSM 每月 30 多位高管同日同价代买）和私募 /
  PIPE / 直接向公司买 / IPO 定向配售也记 P，按交易本身的脚注分开；写了 "open market" 的照算买入
- **卖出分两种**：勾了 10b5-1（2023-04 起的勾选框，更早的写在脚注里）= 计划卖出，其余 = 自主卖出
- **公司自己的 Form 4 混在列表里**：公司作为**别家**股东的申报（GOOG 名下的谷歌风投）按 issuerCik 剔掉
- **修正申报 4/A**：按（申报人, 交易日）覆盖它修正的那份，不按数字去重
- **点画在当天收盘价上**：申报价格可能是另一种单位（TSM 台股普通股 vs ADR）或拆股前的旧价，只进 tooltip 和表格

冷取数要逐份下载 Form 4（大票一年 50–250 份，约 10–60 秒），解析结果按 accession 缓存在
`jobs/insider_cache/`，之后秒开；内存缓存 1 小时（Form 4 每个交易日都有新的）。

## 📱 手机页（`/pwa/`）

一个可以添加到主屏幕的网页，给 [watchlist-scanner](https://github.com/chrisudf/watchlist-scanner)
的定时报告当手机入口。三个页签：

- **今日**：尾盘 / 开盘 / 盘前各自最近一份报告。顶上是扫描器给的摘要（哪些是新的、哪些是延续），
  下面是报告全文，按「## 标题」折成几节
- **动态**：每出一份定时报告记一条，新的在前
- **设置**：开关这台设备的通知、选要哪几类、发测试通知

**数据怎么来**：扫描器在宿主机上跑，报告目录只读挂进容器（`deploy/docker-compose.yml` 里本来就有）。
`app/feed_service.py` 每分钟看一眼 `reports/latest-{close,open,premarket}.json` 有没有换，换了就记一条
动态并推送。扫描器那边不用改。手工跑的（`*-manual`）不看。

**什么时候推**：报告的 `quiet` 为真（没有新东西）不推，只进动态；生成超过 6 小时才被看到的
（容器重启、第一次部署）也不推。`subject_summary` / `quiet` 这两个键来自扫描器的「邮件主题摘要」
改动——扫描器没有那个改动时页面照常能用，只是没有摘要、每份报告都推、通知正文是「报告已出」。

**加别的来源**：所有动态都走 `feed_service.publish()` 一个入口（去重 → 落盘 → 按订阅类别推送）。
要加一种新的：在 `TOPICS` 里加一行，然后 `await publish({id, topic, title, body, url})`。
页面和推送不用动，设置页会自动多出一个勾选项。财报速报就是这么接进来的。

### 开通知

```bash
python -m app.webpush gen        # 打印一行 PUSH_VAPID_PRIVATE_KEY=...
```

把这行和一个联系地址写进 `deploy/.env`，然后 `docker compose up -d`：

```
PUSH_VAPID_PRIVATE_KEY=...                  # 上面生成的；换掉它等于所有设备要重新开一次通知
PUSH_VAPID_SUB=mailto:you@example.com       # 推送服务（苹果 / 谷歌）联系你用的地址，会随每条推送发给它们
```

手机上：Safari 打开 `https://你的域名/pwa/` → 分享 → 添加到主屏幕 → **从主屏幕的图标打开** →
设置 → 开启通知 → 发一条测试。iPhone 只给从主屏幕打开的网页开推送（iOS 16.4 起），在 Safari 标签页里
开不了。

推送内容在服务器上用这台设备的公钥加密（RFC 8291），苹果 / 谷歌的推送服务只转发密文。实现在
`app/webpush.py`，只依赖 `cryptography`；`tests/test_webpush.py` 用 RFC 里的官方样例逐字节核对。

### 登录

默认不设应用层登录，和其他页面一样靠 Caddy 的 basic auth。

如果 iPhone 上从主屏幕打开时每次都弹 basic auth 的密码框（iOS 的主屏幕应用不一定记得住 basic auth
的凭据），可以换成口令 + cookie：

1. `deploy/.env` 加 `FEED_TOKEN=一串够长的随机字符`，`docker compose up -d`
2. Caddyfile 里把这三组路径从 basic auth 里放出来（其余页面不变）：

   ```
   @private not path /pwa/* /api/feed/* /api/push/*
   basic_auth @private {
       ...原来的账号行...
   }
   ```

3. 手机上第一次打开输一次口令，之后靠 cookie（有效期 400 天）

配了 `FEED_TOKEN` 后，`/api/feed/*`（含财报速报的接口）和 `/api/push/*` 没有 cookie 一律 401；`/pwa/` 下的静态文件
（页面外壳，不含数据）是公开的。口令连错 5 次锁 5 分钟。

### 环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `PUSH_VAPID_PRIVATE_KEY` / `PUSH_VAPID_SUB` | 空 = 不能开通知 | 见上 |
| `FEED_TOKEN` | 空 = 不设应用层登录 | 见上 |
| `FEED_SCANNER_DIR` | 仓库同级的 `watchlist-scanner/` | 扫描器目录（容器里就是挂进来的 `/watchlist-scanner`） |
| `FEED_POLL_SECONDS` | `60` | 多久看一次报告目录 |
| `FEED_WATCH=0` | 开 | 关掉后台轮询（页面还能看，只是不记动态、不推送） |

状态文件在 `jobs/feed/`（`events.jsonl`、`subscriptions.json`）和 `jobs/flash/`（每份速报一个文件、
每只票的预期快照、见过哪些 8-K），跟着 `jobs` 卷走。

## ⚡ 财报速报

手机页的「财报」页签（电脑上直接开 `/pwa/#flash`）。watchlist 里的公司交了业绩 8-K（条目 2.02），
每份出一张卡片：营收和 EPS 的实际数、预期、差多少、同比，公司给的指引，几个经营要点，一段摘要，
以及每个数字在新闻稿里的原文出处。

### 时间线

| 什么时候 | 做什么 |
|---|---|
| 每个工作日美东中午 | 存一次一致预期（yfinance）。财报一出 Yahoo 就把预期换成下一季的，所以必须提前存 |
| 日历上今天前后一天要出财报的公司 | 盘前 06:00–09:35、盘后 16:00–18:30（美东）每 10 秒读一次它的 SEC 申报列表 |
| 其余公司、其余时段 | 窗口内 5 分钟一次，窗口外 30 分钟一次（兜住日历不准和临时公告） |
| 发现新的业绩 8-K | 取 EX-99.1 → 转文字 → 模型填表 → 程序校验和判定 → 存盘 → 推送 |

窗口是量出来的：watchlist 近 6 季的业绩 8-K，盘后在 16:00–16:41、盘前在 07:02–07:09 到 EDGAR。
电话会一般在新闻稿后 30–60 分钟开始。

### 模型做什么，程序做什么

模型（Claude，`app/flash_service.py` 的 `llm_extract`）只做一件事：读新闻稿，把数字连同它所在的
原文片段填进固定的表（`flash_extract.SCHEMA`）。其余都是程序做的（`app/flash_extract.py`）：

- **每个数字必须在原文里逐字找到**。片段在新闻稿里搜不到、或者数字不在片段里，这个数字就丢掉，
  卡片上会写明丢了哪一项、为什么。
- **EPS 拿哪个口径去比是对出来的**。预期多数是 non-GAAP，但不是每家都是。程序拿新闻稿里的
  GAAP / non-GAAP 去对预期来源的「去年同期 EPS」（差不到一分钱才算对上）；两个都对不上就不比。
- **超没超预期是算出来的**：营收差不到 0.5%、EPS 差不到 1%（或一分钱）算符合预期。
- **对不上就不给判定**。新闻稿的去年同期营收和预期来源的不一样（期间错位，或一边 GAAP 一边调整后）、
  单位看着差了几个数量级、没有财报前存下的预期——这些情况只列实际数和同比，并写明原因。
- **模型写的摘要单独放、单独标注**，不进推送通知。通知里只有程序算出来的那一行。

新闻稿里藏起来的文字（`display:none`）转文字时就丢掉了，不会送给模型。

### 开启

```
ANTHROPIC_API_KEY=sk-ant-...        # 写进 deploy/.env
```

| 变量 | 默认 | 作用 |
|---|---|---|
| `ANTHROPIC_API_KEY` | 空 = 不抽数字 | 没配时照样推「8-K 到了」，带原文链接和存好的预期 |
| `FLASH_MODEL` | `claude-opus-5-5` | 用哪个模型。想省钱可以换 `claude-sonnet-5-5` 或 `claude-haiku-5-5` |
| `FLASH_FALLBACK_MODEL` | `claude-sonnet-5-5` | 首选模型没成功时换它再试一次；设成空 = 不重试 |
| `FLASH_EFFORT` | `medium` | 模型的思考力度（`low` 更快更省） |
| `FLASH_HEARTBEAT_URL` | 空 = 不报 | 带外心跳的地址，见下面「服务器挂了怎么知道」 |
| `FLASH_TICKERS` | 扫描器 `watchlist.toml` 里的个股 | 逗号分隔，整个覆盖要盯的公司 |
| `FLASH_BACKFILL=0` | 开 | 关掉「第一次见到一家公司时补录它最新一份」 |
| `FLASH_WATCH=0` | 开 | 关掉后台轮询 |

**第一次启动**会把每家公司最新的一份业绩 8-K 补出来（不推送）：页面上线就有东西看，也能当场验证
key 和抽取是通的。约十几次模型调用。补录的那几份没有财报前的预期，EPS 的预期用的是 Yahoo 事后
登记的数，营收不比。

**花费**：一份新闻稿转成文字 1–9 万字符。按 `claude-opus-5-5` 的价目估，每份约 3–20 美分；
十几只票一年六七十份。这是按价目表估的，没有实测账单。给这把 key 设一个月度消费上限。

**内存**：SDK 第一次用到时才加载，加载后常驻约 57MB；解析最大的一份新闻稿（1.2MB）瞬时再多 16MB。

### 抽取失败时

首选模型那次没成功（API 报错、被限流、模型拒答、回答被截断或不是合法 JSON），自动换
`FLASH_FALLBACK_MODEL` 再试一次。第二次不只是换模型，还去掉了 beta 参数、走最朴素的请求：
首选那次如果是败在某个参数不被接受，原样再发只会再败一次。卡片上会写明这一份是哪个模型抽的、
前一个为什么没成功。

key 不对、没权限、网络不通这三种不重试——换模型也是一样的结果。

两次都没成功：照样推「8-K 到了」，卡片上有两次的报错和「重新抽取」按钮。

### 服务器挂了怎么知道

上面这些兜底都要服务器活着。服务器断电、容器被杀、进程卡死的时候什么都发不出来，而且
这个页面自己也打不开——所以告警必须来自外面。

做法和扫描器的 `SCAN_HEARTBEAT_URL` 一样，用一个心跳服务（比如 healthchecks.io）：

1. 在心跳服务上建一个 check，周期 5 分钟、宽限 15 分钟，告警发到你的邮箱或手机
2. 把它给的地址写进 `deploy/.env`：`FLASH_HEARTBEAT_URL=https://hc-ping.com/<uuid>`
3. `docker compose up -d`

轮询正常时每 5 分钟 GET 一次这个地址（全天候，周末和半夜也报——那时只是没有公司要读）。
下面几种情况不报，由心跳服务按「超时没收到」来告警：

- 服务器或容器没了，进程卡死
- 轮询本身在抛异常，或者没配 `SEC_EMAIL`
- 连着三轮，该读的公司一家都没读成（SEC 把我们封了、容器断网）

模型调用失败不算在内：那种情况你会收到「抽取失败」的推送，不需要第二条告警。
没配这个变量时，财报页顶上会提醒一句。

### 一份速报只生成一次

按 SEC 的 accession 号存一个文件（`jobs/flash/filings/`）。之后谁来看、从哪台设备看，读的都是它，
不再调模型。只有手动点「重新抽取」（失败或没配 key 的卡片上有按钮）才会重新生成；公司发的更正版
（8-K/A）是新的 accession，当新的一份处理。

### 不处理的

- **6-K**（TSM、ASML 等外国发行人）：公司发布几小时后、EDGAR 早上 6 点开门才到，做不成速报。
- **只在电话会上口头给的指引**：新闻稿里没有就没有。
- **图片版新闻稿**：附件里没有文字时只推链接。
- **持仓影响**：这里不知道你的仓位。

## 🚨 持仓风险提醒

手机页的「持仓」页签。显示持仓面板（[ibkr-portfolio](https://github.com/chrisudf/ibkr-portfolio)）
风险闸门的结论：每个账户红黄绿、一行摘要、每一条超线的说明。

**这里不算任何规则。** 线在哪、哪张 put 到了止损线、断路器跳没跳，都是面板那边
`GET /api/risk/alerts` 的答案（需要面板仓库有这个接口）。这里只做面板做不了的一件事：记住上一次的
答案，比出今天新出现了什么。

| 情况 | 动态 | 推送 |
|---|---|---|
| 出现了上一次没有的条目 | 记一条，正文写这几条（最多 3 条） | 推 |
| put 从预警升到止损、断路器从一级升到二级 | 同上（面板给的是新的 key） | 推 |
| 换了报表日，超线的还是那几条 | 记一条「无新增」 | 不推 |
| 有条目解除了 | 记一条「解除 N 条」 | 不推 |
| 第一次读到 | 记一条「第一次读到」，全部算老的 | 不推 |
| 面板读不到、回答坏了 | 不记，上一次的答案原样留着，页面写明读不到 | 不推 |

最后一行是有意的：面板坏掉的那天不能被读成「全部解除」。

面板的数据是上一份报表的收盘数（自动同步每天一次），所以这是「每天醒来看一条」，不是盘中报警。
通知和页面里只有比值、合约名和百分比，没有净值和美元仓位；账号是打过码的。

### 开启

两个容器在同一个 docker 网络里，直接访问面板容器（服务名 `app`、端口 8000），不经过 Caddy：

```
PORTFOLIO_ALERTS_URL=http://app:8000/api/risk/alerts      # 写进 deploy/.env
```

| 变量 | 默认 | 作用 |
|---|---|---|
| `PORTFOLIO_ALERTS_URL` | 空 = 功能关闭 | 面板风险结论接口的地址 |
| `PORTFOLIO_POLL_SECONDS` | `300` | 多久读一次 |

手机上到「设置」里确认「持仓风险」是勾着的（新订阅默认勾，之前已经订阅的设备要手动勾一次）。
状态文件是 `jobs/feed/portfolio.json`。

## ⚠️ SEC 使用注意

- SEC 要求所有自动化请求的 **User-Agent 包含真实联系方式**——通过环境变量 `SEC_EMAIL` 或项目根目录
  `.sec_email` 文件配置（服务端统一使用，页面无需填写），不配置会返回明确报错，乱填可能被 SEC 403
- 限速 **10 请求/秒**，本项目单线程顺序下载并留 0.12s 间隔，请勿改成高并发
- 单次打包上限 60 个文件（环境变量 `SEC_MAX_FILES` 可改），防止误选超大范围拖垮下载

## 🌐 部署到 droplet

线上只跑财务图表 / Watchlist PE / 内部人交易 / 下载，估值报告关掉——判断层调的是本机已登录的
`claude -p`，droplet 上没有。挂在 ibkr-portfolio 那套 Caddy 后面（同一个 docker 网络 + 同一个
basic auth），一台 1 vCPU / 1GB 的机器。

```bash
git clone https://github.com/chrisudf/sec-filing-downloader /opt/sec-filing-downloader
cd /opt/sec-filing-downloader/deploy
echo 'SEC_EMAIL=you@example.com' > .env
docker compose up -d --build
```

Caddyfile 加一个站点块（`reverse_proxy sec-downloader:8756`，basic_auth 照抄 nomad403.cc 那块），
`docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile`。

线上和本机的差别都在 `deploy/docker-compose.yml` 的环境变量里：

| 变量 | 线上 | 为什么 |
|---|---|---|
| `SEC_DISABLE_VALUATION=1` | 不注册 `/api/valuation*`，首页按 `GET /api/features` 隐藏入口 | 没有 claude CLI |
| `SEC_MAX_FILES=10` | 下载上限 60 → 10 | zip 在内存里打 |
| `TZ=Australia/Brisbane` | pe_rank 文件名日期 | 与本机一致 |

手机页的推送密钥和可选口令、财报速报的 `ANTHROPIC_API_KEY` 都写在 `deploy/.env` 里（见上面两节），不进仓库。

几个坑：

- **内存**：网页进程峰值约 170MB（yfinance/pandas + 大公司 companyfacts），「刷新」PE 表会再起一个
  约 170MB 的子进程。容器限 512MB，超了只杀它自己，不让内核去挑别的服务
- **compose 项目名与服务名**：ibkr 那边的 compose 目录也叫 `deploy/`、服务也叫 `app`。不改的话
  `up` 会把对方容器当孤儿，同一网络上两个 `app` 别名会让 Caddy 在两个容器间轮询
- **watchlist.toml 挂目录不挂文件**：`git pull` 换掉文件 inode 后，单文件 bind mount 会一直读旧版本
- **改 Caddyfile 别用 `sed -i`**：它也是单文件挂载，`sed -i` 换 inode，容器里看不到改动

每周定时搬到 droplet 的 crontab（**这台机器时钟是布里斯班不是 UTC**）：

```
0 10 * * 6 cd /opt/sec-filing-downloader/deploy && docker compose exec -T sec-downloader python valuation/pe_rank.py >> /root/logs/sec-pe-rank.log 2>&1
```

更新：`git pull && docker compose up -d --build`。


概况卡的持仓块要读 ibkr-portfolio 的持仓快照：compose 把 `${IBKR_DATA_DIR:-/var/lib/docker/volumes/deploy_app_data/_data}` 只读挂到 `/ibkr`（`IBKR_DIR=/ibkr`）。路径不对时概况卡照出，只是没有持仓块。
## 📄 License

MIT
