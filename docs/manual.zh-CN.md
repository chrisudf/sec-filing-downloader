# sec-filing-downloader 完整手册

[← 返回首页](../README.zh-CN.md) | [English README](../README.md)

首页只讲用途和上手步骤，接口、命令行工具、口径和部署的细节都在这里。代码注释和其他文档里写的「README 某节」，
指的就是本手册里的同名一节。

路线图见 [TODO.md](../TODO.md)，口径类事故的复盘见 [LESSONS.md](../LESSONS.md)。

## 目录

- [功能](#功能)
- [架构](#架构)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [API](#api)
- [命令行工具](#命令行工具)
- [内部人交易卡片](#内部人交易卡片)
- [SEC 使用注意](#sec-使用注意)
- [部署到 droplet](#部署到-droplet)

## 功能

- 🔍 **代码查询**：ticker → CIK 自动映射（SEC 全量 1 万+ 上市主体，每日缓存）
- 🏢 **公司信息卡**：公司名、交易所、最新年报/季报日期
- 📥 **批量下载**：任选季报（10-Q / 6-K）、年报（10-K / 20-F / 40-F），支持中概股等外国发行人
- 📌 **快捷模式（默认）**：「最新一份 / 最新两份」——每种选中类型各取最新 N 份；估值场景通常这就够了（一份 10-K 自带 3 年利润表对比）
- 🗓️ **自定义范围**：按「季度 + 年份」起止筛选（按报告期 reportDate 过滤），可勾选"到最新"，用于拉长期历史
- 🏷️ **自动重命名**：`NVDA_10-K_2025-01-26.htm` 这样的可排序文件名，重名自动去重
- 📦 **打包下载**：zip 内附 `manifest.csv`（表单、报告期、提交日、原始 URL 溯源）
- ✅ **SEC 合规**：User-Agent 携带联系邮箱；请求间隔 0.12s（限速 10 req/s 之内）
- 🕵️ **内部人交易卡片**（财务图表页）：SEC Form 4 的买卖点画在股价线上——公开市场买入 /
  私募认购 / 自主卖出 / 10b5-1 计划卖出分开；扣税、行权、授予、赠与、员工购股计划只进明细表
- 📊 **一键估值报告**：输入代码 → bear/base/bull 三情景 Excel（PE 法 + 十年 FCFF DCF + SOTP +
  反向 DCF + 敏感性），**AI 只定假设并注明财报出处，数字全部由确定性引擎计算并经公式复算验证**

## 架构

```mermaid
flowchart TB
    subgraph Browser["浏览器（static/index.html 单页）"]
        UI["下载 SEC 文件"]
        VB["生成估值报告（进度轮询）"]
    end
    subgraph Server["FastAPI (app/)"]
        M["main.py 路由"]
        E["core/edgar.py<br/>EDGAR 客户端"]
        VS["services/valuation_service.py<br/>估值任务管道"]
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

## 目录结构

```
sec-filing-downloader/
├── app/
│   ├── main.py                # FastAPI 入口：/api/company、/api/download、注册各路由、起后台任务、静态托管
│   ├── core/                  # 网页和手机都用的底层
│   │   ├── edgar.py           # SEC EDGAR 客户端：查询、过滤、下载、重命名、打包
│   │   ├── common.py          # 代码校验、磁盘缓存、并发锁
│   │   ├── llm.py             # 调大模型（财报速看用；Anthropic / OpenAI / 兼容接口）
│   │   ├── symbol_dir.py      # Nasdaq 代码目录（SEC 表里没有的 ETF 名字）
│   │   └── zh_labels.py       # 分部 / 客户名的中文标签
│   ├── services/              # SEC 取数和解析的功能，网页路由也在这里；手机接口复用它们
│   │   ├── valuation_service.py   # 估值任务管道：/api/valuation 提交/轮询/下载，调判断层、跑 valuation/ 脚本
│   │   ├── valuation_online.py    # 线上跑估值：使用者自带 key、和 PE 整表错开
│   │   ├── valuation_checks.py    # 判断层 config 的校验规则（纯函数）
│   │   ├── valuation_prompt.py    # 判断层 prompt 的事实块和 PE 带元信息（纯函数）
│   │   ├── valuation_adr.py       # ADR 比例和股数口径校准（纯函数）
│   │   ├── financials_service.py  # 财务图表：/api/financials
│   │   ├── backlog_service.py     # 在手订单 / 预收款从各期申报补缺：/api/backlog
│   │   ├── segments_service.py    # 分部营收 / 客户集中度：/api/segments
│   │   ├── insider_service.py     # 内部人交易：/api/insider
│   │   ├── offering_service.py    # 最近定价增发 + ATM：/api/offering/{ticker}，财务图表页顶部一行
│   │   ├── offering_cover.py      # 424B 招股书封面解析（发行价/定价日/前收盘/一二级；ATM 额度/续展/修订）
│   │   ├── atm_sales.py           # 10-Q/10-K 附注 ATM 实际成交（股数/均价，尽力而为）
│   │   ├── adr_cover.py           # 年报封面 ADS 比例
│   │   ├── pe_rank_service.py     # Watchlist PE：/api/pe_rank 读最近一份 + 后台刷新
│   │   ├── pe_ondemand.py         # 手机用户新加的票现算 PE
│   │   ├── ticker_card_service.py # 单票概况卡：/api/ticker_card
│   │   └── earnings_extract.py    # 业绩新闻稿转文字、校验模型回答（财报速看）
│   └── mobile/                # 手机 app（TickerWing）的后端，接口前缀 /api/m，见 docs/mobile-api.md
│       ├── api.py             # 把 routes/ 下的四个文件按顺序合成一个 /api/m 路由；文件头是接口一览
│       ├── routes/            # auth（账号）/ admin（管理员）/ watchlist（自选、提醒、设备）/ data（个股数据、实时报价）
│       ├── deps.py            # 登录 / 管理员 / 限流依赖
│       ├── context.py         # Shared + Ctx：扫描结果 × 用户名单和价值区 -> 每行、动态、个股卡片
│       ├── store.py           # SQLite：账号、名单、推送、提醒（python -m app.mobile.store 管理命令）
│       ├── push.py / alerts.py / history.py / earnings.py / stream.py   # 后台轮询和实时报价
│       └── quotes.py / chart.py / logo.py / f13.py / fcm.py / mail.py / google.py / limit.py / view.py / legal.py
├── static/
│   ├── index.html             # 深色主题单页前端（原生 JS，无构建步骤）
│   └── watchlist.html/.js     # Watchlist PE 分位页（入口在首页右上角）
├── scripts/
│   └── pe_rank_daily.ps1      # 注册/删除每日盘后定时任务（Windows 任务计划程序）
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
│   ├── replay.py              # 用现在的引擎重算留档，列出目标价怎么变（改公式前后各跑一遍）
│   ├── trend.py               # N 期趋势视图：变化 vs 组内采样噪声的显著性对照
│   └── README.md              # 流水线用法与 config schema
├── jobs/                      # 估值任务工作目录（gitignore）
├── reports/                   # 手动生成的报告（gitignore）
├── tests/                     # core / services / mobile / valuation 对应代码目录；根下是全仓库检查
│   └── fixtures/              # 录好的 SEC 原文、companyfacts 片段
├── requirements.txt           # 运行时依赖（Docker 只装这个）
├── requirements-dev.txt       # 加上 pytest、ruff
├── README.md                  # 英文首页；中文首页是 README.zh-CN.md
├── docs/
│   ├── manual.zh-CN.md        # 本手册
│   ├── mobile-api.md          # 手机接口文档
│   ├── contracts.md           # 和 scanner / ibkr-portfolio 之间的文件、接口、拷贝代码约定
│   ├── todo/                  # 路线图正文，按 valuation / web / mobile 分
│   └── lessons/               # 事故与教训正文，按 valuation / data / mobile / engineering 分
├── TODO.md                    # 路线图总目录
└── LESSONS.md                 # 事故与教训总目录（口径类问题必读）
```

## 快速开始

> **依赖全部声明在 `requirements.txt`**（FastAPI/uvicorn/httpx/openpyxl/formulas/yfinance/beautifulsoup4/lxml，版本写死），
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
>
> 想用 API 模型：在首页「估值报告」那一行点「⚙️ 设置」，选 Claude、OpenAI、Gemini 或 DeepSeek，填 key、选模型即可
> （key 写进项目根目录的 `.env`，选择写进 `.judge_settings.json`，都已 gitignore；只能在本机打开）。
> 换了模型后，上次的假设不再当连续性基准。
>
> 不用页面、用环境变量指定（优先于页面设置）：把 `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` / `DEEPSEEK_API_KEY` 写进项目根目录的 `.env`（已 gitignore），
> 设 `VALUATION_JUDGMENT_CMD=.venv\Scripts\python valuation/judge_openai_compat.py`、`JUDGE_PROVIDER=anthropic|openai|gemini|deepseek`
> 和 `JUDGE_MODEL`，启动时加 `--env-file .env`。变量说明见该脚本开头。
> 只加载了 `.env` 却没设 `VALUATION_JUDGMENT_CMD` 时，`claude -p` 也会读到 `ANTHROPIC_API_KEY`，改按 API 计费。

### 跑测试

和 CI（`.github/workflows/tests.yml`）一样的四步：

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m ruff check --select F821,F822,F823 app valuation scripts tests conftest.py
.venv/bin/python -m pytest tests/ -q
PYTHONPATH=. .venv/bin/python tests/valuation/test_pure.py      # 独立哨兵脚本，pytest 不收集
PYTHONPATH=. .venv/bin/python tests/valuation/test_engine_band.py
```

Windows 上跑两个哨兵脚本前先设 `$env:PYTHONPATH = "."`、`$env:PYTHONIOENCODING = "utf-8"`。

## API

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

单票页顶部的概况卡（`app/services/ticker_card_service.py`，2026-11-29）：一行状态 + 估值 / 技术面 / 状态 /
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

返回 `application/zip`，zip 内含重命名后的财报 + `manifest.csv`。响应头：`X-Filing-Count` 几份财报、
`X-File-Count` 几个文件（含附件）、`X-Skipped-Count` 几个附件 SEC 列了却取不到、`X-Short` 哪一类没凑够
（`annual=1` = 年报只找到 1 份）。6-K 带附件，40-F 带最大的 4 个附件，10-K 把报表放在 EX-13 里时带上它；
附件取不到（超时、限流）时整个请求报错，不会给一个缺财报的包。

### `POST /api/valuation` → `{job_id}`

`{"ticker": "NVDA"}` 提交估值任务（单并发，只能在运行服务的电脑上用；线上要多带 `provider`、`model`、`api_key`，见「部署到 droplet」）。同一只票正在跑时返回原来的
`job_id`，带 `"resumed": true`；别的票在跑时返回 409。
判断层默认走本机 Claude Code（`claude -p --model opus --safe-mode --tools ""`：不带个人配置和插件，
不给任何工具；需先 `claude /login`；模型可用
`VALUATION_MODEL` 覆盖——默认 opus 因 sonnet 判断层同输入采样全距实测达 25.7%，
路径可用 `CLAUDE_CLI_PATH` 覆盖，整个判断层命令可用 `VALUATION_JUDGMENT_CMD` 替换成
任何"stdin 进 prompt、stdout 出 JSON"的程序）。

假设连续性（v2，2026-07-22 起**默认开启**，仅 standard 模式自动持久化）：每次 gate-clean
（无诊断红旗）的假设留档自动持久化到 `prev_configs/{ticker}.json`，下次运行注入判断层
并要求"无新证据不改数、改数必须留痕"。出现新报告期 / 现价变动 >15% / 语义版本不符时
自动作废重建。`VALUATION_NO_CONTINUITY=1` 关闭；`VALUATION_PREV_CONFIG=<path>` 显式指定基准文件。

### `GET /api/valuation/{job_id}` / `GET /api/valuation/{job_id}/result`

轮询进度（九个步骤逐步显示）；完成后下载 zip（财报原件 + manifest + 估值 Excel + 假设留档 config.json）。

## 命令行工具

### 跨期跟踪

价值投资的实际用法是"新财报出来 → 基本面变没变 → 更新估值"，两个工具覆盖这一步：

```bash
# 两期对比：基本面变化 / 假设漂移 / 结论变动
python valuation/compare.py 旧_valuation.json 新_valuation.json

# N 期趋势：一行一个报告期，看估计值被怎么修正
python valuation/trend.py MSFT
python valuation/trend.py MSFT --ingest 历史bundle里的*_valuation.json   # 回填归档
```

`trend.py` 与普通趋势表的区别在于**把季度间的变化和同一报告期内的采样噪声放在一起看**。
判断层有运行间噪声（MSFT 实测 base 综合目标价 CV 2.4%，NVDA bear CV≈12%），
所以 vintage 按**报告期**归档、同期多次运行存为多个样本，相邻期用
`|Δ|/SE`（`SE=sqrt(sd1²/n1+sd2²/n2)`）判断变化是否可与噪声区分：
`<1` 噪声内 / `1~2` 弱信号 / `≥2` 显著。这不是统计检验（n=3 时秩检验到不了 p<0.05），
只是把噪声量级摆到变化旁边做量纲对照——**要有意义，每个报告期至少跑 3 次**。

归档在 `vintages/{TICKER}/{report_end}.json`，服务端每次估值完成后自动写入。

### 参考表（ref_table.py）

```bash
# 参考表复刻：财年一致预期 EPS × PE 带 -> 价值交易区间 + 中位价 + EPS 修正轨迹
python valuation/ref_table.py AMZN you@example.com
```

`ref_table.py` 复刻「前瞻 EPS × 历史 PE 带」类参考表的公式（区间=PE带×财年EPS，中位价=PE中位×EPS）：
EPS 用 yfinance 免费一致预期（0y/+1y 财年口径 + 90 天修正轨迹，一次性项目污染 GAAP consensus 时自动预警），
带子默认 pe_band 分位数、可在 `ref_table_overrides.json` 钉死手拍带（输出自动给逆向匹配：框住历史的百分之几）。
每次运行快照进 `ref_snapshots/`，攒出参考表「一行一个季度」的修正轨迹。与估值管线的三情景互为对照。

### Watchlist PE（pe_rank.py）

```bash
# watchlist 批量：当前 PE 在近 10/5/3 年的分位 + 本/下财年 PE，一票一行
python valuation/pe_rank.py                    # 票单 = 这张表自己的（见下面「票单」）
python valuation/etf_pe.py [SPY,QQQ]           # SPY/QQQ 成分股合成 PE（每日 pe_rank 跑完自动做，写 etf_pe.json）
python valuation/pe_rank.py --tickers MSFT,NVDA   # 部分表写 *-manual.*，网页不读、不盖当天整表
```

`pe_rank.py` 把 pe_band（trailing 口径，GAAP 与营业线两组）和 yfinance 一致预期拼成一张表，
写 `reports/pe_rank/pe_rank_YYYY-MM-DD.{md,csv,json}`。ETF/指数跳过（SEC 无 EPS），外国发行人与
刚转盈的票只出前瞻列。最近四季合计亏损的写「亏损」，不拿以前的 PE 顶上；`†` = 当前 TTM 窗口被畸变守卫
剔除（AMZN/GOOG 2026Q2 私募重估型），显示的是末个有效点、后面是它的日期，此时看营业线那组（概况卡和
手机没有地方标 †，这种 PE 直接留空并说明上一次有效是哪天）；`⚠` 标在「本财年 PE」格 = 本财年一致预期疑含一次性收益。注意 Yahoo 的
forwardPE 是**下财年**预期，不是 NTM。美股盘中跑会拿到盘中价，报告头与网页都会标出。
「下财年修正(30天)」= Yahoo eps_revisions 近 30 天上调/下调家数 · 一致预期较 30 天前（亏损股报
绝对值）；`↓` 标在「下财年 PE」格 = 30 天下调 ≥5 家、下调多于上调，**且**一致预期确实下降
（分母在被下修，PE 便宜得不实）。门槛看的是下调家数，不是净数：↑4/↓5 也算（净下调只有 1 家）。
只做展示、未经回测；快照只在 watchlist-scanner 存（`data/eps_revisions.csv`）。
某只票这次没取到数（Yahoo 限流、断网）时，json 里沿用上一份的那一行，网页在代码旁标出是哪天算的，最多
沿用 7 天；一只个股都没取到就不写新表、退出码非 0，网页继续用上一份。
SPY/QQQ 的成分股合成：没取到数的成分股占市值 5% 以上就不出新数，同样沿用上一份并标出日期。

每股数的口径（`pe_band.split_parts`、`ads_ratio`）：Yahoo 把分拆业务也记成拆股。股数没跟着变的按分拆处理：
分拆前几季的盈利和营收按同一比例折掉，最近四季里还有这种季度时脚注会说明是估计值。在美国挂 ADS、但按 10-Q
申报的公司（ONC、ZLAB），每股数折成每 ADS；换股比先查 `pe_band.ADS_RATIO`，表里没有的看近两年的申报封面。自算的
TTM PE 或 P/S 和 Yahoo 差 3 倍以上时脚注第一条会提醒：这张表里缺了一家，或者上市公司只占集团一部分股权
（IBKR、VIRT 的 P/S：营收是全集团的，股数只是上市的那部分）。

整表同一时间只跑一份（`reports/pe_rank/.pe_rank.lock`）：定时任务等前一份跑完，最多 60 分钟；网页的「刷新」
不等，直接说明另一份正在跑。线上的估值报告也占这把锁。

**网页**：首页右上角「📋 Watchlist PE」→ `/watchlist.html`，读最近一份 json；「刷新」在后台
重跑（约 5 分钟，逐票进度），可按分位/下财年 PE 排序，点票名开财务图表。

**票单**：这张表有自己的名单，和 watchlist-scanner 的 `watchlist.toml` 互不影响。默认名单在服务器上，大家一样；
网页右上角「编辑名单」的增删只存在自己的浏览器里（localStorage 的 `wl.list`，只记加了哪些、删了哪些），别人看不到。
新加的在后台现算，每只约 10 秒，当天算过的直接用。默认名单改了，存过增删的浏览器也会跟着变。

- 仓库里的初始名单是 `valuation/watchlist.txt`（一行一只，ETF 在后面写 `etf`）。
- 有 `reports/pe_rank/watchlist.txt` 时用它（线上在 docker 卷里，重新部署不丢），仓库里那份不再读；要回到初始名单，
  删掉它。改默认名单就在服务器上改这个文件，网页不写它。本机和线上各有各的。
- scanner 名单里有、这里没有的票（手机的默认名单跟着 scanner 走），每日定时任务照样算，只给手机看。

![Watchlist PE 分位页](watchlist.png)

**每日盘后定时**（EPS 一季度才变，但股价天天变，当前 PE 的分位也跟着变）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\pe_rank_daily.ps1              # 周二到周六 08:00（本机时区）= 美东周一到周五收盘后
powershell -ExecutionPolicy Bypass -File scripts\pe_rank_daily.ps1 -Unregister  # 删除
```

注册时会顺手删掉以前的每周任务（`sec-downloader pe_rank weekly`）。

后台静默运行，错过时点（电脑没开）下次可用时补跑，日志追加到 `reports/pe_rank/scheduled.log`。

## 内部人交易卡片

财务图表页的「内部人交易」卡片，数据直接来自 SEC Form 4（`valuation/fetch_insider.py`），
和 watchlist-scanner 的内部人买入提醒是同一套分类规则：那边只推 ≥$2.5 万的公开市场买入，
这里是研究视图，买卖全列。

![内部人交易卡片（HOOD）](insider.jpg)

分类要点（都是拉真实申报撞出来的，详见 scanner 仓库 lesson.md 2026-10-05）：

- **代码 P 不等于公开市场买入**：员工购股计划（TSM 每月 30 多位高管同日同价代买）和私募 /
  PIPE / 直接向公司买 / IPO 定向配售也记 P，按交易本身的脚注分开；写了 "open market" 的照算买入
- **卖出分两种**：勾了 10b5-1（2023-04 起的勾选框，更早的写在脚注里）= 计划卖出，其余 = 自主卖出
- **公司自己的 Form 4 混在列表里**：公司作为**别家**股东的申报（GOOG 名下的谷歌风投）按 issuerCik 剔掉
- **修正申报 4/A**：按（申报人, 交易日）覆盖它修正的那份，不按数字去重
- **点画在当天收盘价上**：申报价格可能是另一种单位（TSM 台股普通股 vs ADR）或拆股前的旧价，只进 tooltip 和表格

冷取数要逐份下载 Form 4（大票一年 50–250 份，约 10–60 秒），解析结果按 accession 缓存在
`jobs/insider_cache/`，之后秒开；内存缓存 1 小时（Form 4 每个交易日都有新的）。

## SEC 使用注意

- SEC 要求所有自动化请求的 **User-Agent 包含真实联系方式**——通过环境变量 `SEC_EMAIL` 或项目根目录
  `.sec_email` 文件配置（服务端统一使用，页面无需填写），不配置会返回明确报错，乱填可能被 SEC 403
- 限速 **10 请求/秒**，本项目单线程顺序下载并留 0.12s 间隔，请勿改成高并发
- 单次打包上限 60 份财报（环境变量 `SEC_MAX_FILES` 可改），防止误选超大范围拖垮下载

## 部署到 droplet

线上跑财务图表 / Watchlist PE / 内部人交易 / 下载；估值报告要使用者自带 API key，见下面「线上的估值报告」。挂在 ibkr-portfolio 那套 Caddy 后面（同一个 docker 网络 + 同一个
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
| `SEC_VALUATION_ONLINE=1` | 估值用使用者自己的 API key | 没有 claude CLI；不花服务器主人的钱 |
| `SEC_DISABLE_VALUATION` | 默认 0；写 1 不注册 `/api/valuation*`，首页按 `GET /api/features` 隐藏入口 | 太占内存时的开关 |
| `SEC_MAX_FILES=10` | 下载上限 60 → 10 | zip 在内存里打 |
| `TZ=Australia/Brisbane` | pe_rank 文件名日期 | 与本机一致 |

**线上的估值报告**：每个人在首页「⚙️ 设置」里填自己的 Claude、OpenAI、Gemini 或 DeepSeek API key，费用记在他自己的账户上。

- key 存在使用者自己的浏览器里（默认关掉标签页就没了，勾「在这台设备上记住」才长期留着），跑估值和「测试」时随请求发给服务器；
  服务器只在那次任务的内存里留着，不写盘、不写日志。`deploy/.env` 里的 key 是财报速看用的，估值从不拿来用
- 谁能打开网页由 Caddy 的登录管，所以站点的 basic_auth 不能去掉
- 同一时间只跑一个，和 PE 整表共用一把锁：定时任务等估值跑完，整表在跑时点估值会提示稍后再试。手机加票时的现算 PE
  也和估值错开
- 同一个人（同一把 key、同一个模型）当天跑过的票，再点一次直接给那一份；要新的点「重新跑」
- 太占内存时在 `deploy/.env` 写 `SEC_DISABLE_VALUATION=1`，再 `docker compose up -d`，入口就整个隐藏

几个坑：

- **内存**：网页进程峰值约 170MB（yfinance/pandas + 大公司 companyfacts），「刷新」PE 表会再起一个
  约 170MB 的子进程。容器限 512MB，超了只杀它自己，不让内核去挑别的服务
- **compose 项目名与服务名**：ibkr 那边的 compose 目录也叫 `deploy/`、服务也叫 `app`。不改的话
  `up` 会把对方容器当孤儿，同一网络上两个 `app` 别名会让 Caddy 在两个容器间轮询
- **watchlist.toml 挂目录不挂文件**：`git pull` 换掉文件 inode 后，单文件 bind mount 会一直读旧版本
- **改 Caddyfile 别用 `sed -i`**：它也是单文件挂载，`sed -i` 换 inode，容器里看不到改动

每日盘后定时搬到 droplet 的 crontab（**这台机器时钟是布里斯班不是 UTC**；周二到周六 10:00 =
美东周一到周五收盘后）：

```
0 10 * * 2-6 cd /opt/sec-filing-downloader/deploy && docker compose exec -T sec-downloader python valuation/pe_rank.py >> /root/logs/sec-pe-rank.log 2>&1
# 13F 大佬动向（reports/f13/latest.json，手机接口 /api/m/13f 读）：每天 12:00 刷新一次
0 12 * * * cd /opt/sec-filing-downloader/deploy && docker compose exec -T sec-downloader python -m app.mobile.f13 >> /root/logs/sec-13f.log 2>&1
```

手机账号库（`jobs` 卷里的 `mobile/mobile.db`：账号、密码摘要、名单、价值区）每天备份一份，
droplet 上留 14 天，本机再拉一份做异地备份：

```
# droplet（root crontab）：在线备份 + 完整性检查 → /var/backups/sec-downloader-mobile/，latest.db 指向最新一份
30 3 * * * sh /opt/sec-filing-downloader/deploy/mobile-db-backup.sh >> /root/logs/sec-mobile-backup.log 2>&1
# 本机（Windows 定时任务，每天 12:00 用 scp 拉 latest.db，留 30 天，至少留 3 份）
powershell -ExecutionPolicy Bypass -File scripts\mobile_backup_pull.ps1 -Server root@<droplet> -RunNow
```

恢复：停容器，先删掉 `/app/jobs/mobile/` 里的 `mobile.db-journal`、`mobile.db-wal`、`mobile.db-shm`（有的话。
留着的话，SQLite 会把旧库没写完的那几页写进恢复回来的库里），再把某一份备份 `docker compose cp` 回
`/app/jobs/mobile/mobile.db`，再起来。

**定时任务失败要有人知道**：每个任务跑成功了访问一次心跳服务（[healthchecks.io](https://healthchecks.io) 这类，免费）
的地址，到点没收到由那边发邮件。在那边给每个任务建一个检查，把地址配上就行，不配就什么都不做：

| 变量 | 配在哪 | 任务 | 建议的周期 / 宽限 |
|---|---|---|---|
| `PE_RANK_HEARTBEAT_URL` | `deploy/.env` | 每日 PE 表（过半个股没取到、SPY 或 QQQ 没合成出来也算失败） | cron `0 10 * * 2-6` / 2 小时 |
| `F13_HEARTBEAT_URL` | `deploy/.env` | 每日 13F | cron `0 12 * * *` / 2 小时 |
| `MOBILE_BACKUP_HEARTBEAT_URL` | `deploy/.env` | 每日账号库备份 | cron `30 3 * * *` / 2 小时 |
| `SEC_BACKUP_PULL_HEARTBEAT_URL` | 本机的用户环境变量 | 本机拉备份 | 1 天 / 2 天（电脑可能没开） |

时区都选 Australia/Brisbane。改了 `.env` 要 `docker compose up -d` 才生效。本机拉备份失败时另外会弹一条 Windows 通知。

更新：`git pull && docker compose up -d --build`。依赖版本写死在 `requirements.txt`，重建装到的就是 CI 测过的那一套。

### 概况卡的持仓块

概况卡的持仓块要读 ibkr-portfolio 的持仓快照：compose 把 `${IBKR_DATA_DIR:-/var/lib/docker/volumes/deploy_app_data/_data}` 只读挂到 `/ibkr`（`IBKR_DIR=/ibkr`）。路径不对时概况卡照出，只是没有持仓块。
