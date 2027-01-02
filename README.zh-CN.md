# sec-filing-downloader：EDGAR 财报下载器

[English](README.md) | **简体中文**

[![tests](https://github.com/chrisudf/sec-filing-downloader/actions/workflows/tests.yml/badge.svg)](https://github.com/chrisudf/sec-filing-downloader/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

输入美股代码，批量下载 SEC 财报，统一命名后打包成 zip。同一个网页还能看财务图表、当前 PE 在自己历史里的位置，
并生成悲观 / 中性 / 乐观三种情景的 Excel 估值报告。

财报和财务数据直接取自 SEC EDGAR，股价和分析师预期取自 Yahoo Finance。

![Watchlist PE 页：当前 PE 在近 10、5、3 年里的分位](docs/watchlist.png)

## 功能

- **批量下载财报**：支持 10-K、10-Q、20-F、6-K、40-F，可取最新几份，也可按季度范围取。文件名形如
  `NVDA_10-K_2025-01-26.htm`，zip 里附 `manifest.csv`，写明每份的原始网址。
- **估值报告**：PE 法、十年 FCFF DCF、分部估值（SOTP）、反向 DCF，三种情景，输出带活公式的 Excel。
  AI 只提假设，算术全部由代码完成。
- **财务图表**：多年财务数据、在手订单与预收款、分部营收、客户集中度。
- **内部人交易**：把 Form 4 的买卖画在股价线上，公开市场买入、私募认购、自主卖出、10b5-1 计划卖出分开标。
- **Watchlist PE**：当前 PE 在近 10、5、3 年的分位，旁边是本财年和下财年的预期 PE、近 30 天的预期修正。
- **增发**：从 424B 招股书解析最近一次定价增发和 ATM 计划。
- **手机后端**：`/api/m` 接口供配套手机 app [TickerWing](https://github.com/chrisudf/tickerwing) 使用。

![内部人交易卡片（HOOD）](docs/insider.jpg)

## 快速开始

CI 用的是 Python 3.13。

**macOS / Linux**

```bash
git clone https://github.com/chrisudf/sec-filing-downloader.git
cd sec-filing-downloader
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
echo "you@example.com" > .sec_email
.venv/bin/python -m uvicorn app.main:app --port 8756
```

**Windows（PowerShell）**

```powershell
git clone https://github.com/chrisudf/sec-filing-downloader.git
cd sec-filing-downloader
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
"you@example.com" | Out-File -Encoding ascii .sec_email
.venv\Scripts\python -m uvicorn app.main:app --port 8756
```

然后打开 <http://127.0.0.1:8756>。

- **`.sec_email` 里填你自己的真实邮箱。** SEC 要求自动化程序留联系方式。这个文件已 gitignore，也可以改用环境变量 `SEC_EMAIL`。
- **用 venv 里的 Python 启动。** 估值的每一步都是子进程，会沿用启动服务器的那个解释器。

### 估值报告用哪个模型

只有估值报告需要大模型。默认调用本机的 [Claude Code](https://claude.com/claude-code) 命令行，要先装好并登录。
想用 API，就在首页点「⚙️ 设置」，选 Claude、OpenAI、Gemini 或 DeepSeek。也可以用 `VALUATION_JUDGMENT_CMD`
换成任何从 stdin 读提示词、往 stdout 写 JSON 的程序。

## 估值是怎么算的

大模型不碰算术，整个流程分三层：

| 层 | 做什么 | 用大模型吗 |
|---|---|---|
| 数据 | 取 XBRL 财务数据，合并标签，推算第四季度和最近四季（TTM） | 否 |
| 判断 | 读挑好的财报章节，只给假设（增速、利润率、倍数、WACC），每条注明出处 | 是 |
| 计算 | 算出全部数字，写成 Excel 公式，再独立复算 16～17 个关键单元格 | 否 |

假设要先过格式校验，不合格就让模型重答。复算结果和引擎全部一致，才会交付报告。

```mermaid
flowchart LR
    SEC["SEC EDGAR"] --> F["fetch_facts.py<br/>XBRL 取数"]
    SEC --> X["extract_sections.py<br/>财报章节"]
    F --> J["大模型<br/>假设 + 出处"]
    X --> J
    J -- "格式校验" --> E["engine.py<br/>PE、DCF、SOTP、反向 DCF"]
    F --> E
    E --> B["build_report.py<br/>Excel"]
    B --> V["verify_report.py<br/>独立复算"]
```

同一只票多跑几次，模型的判断会有出入：实测 MSFT 中性情景的综合目标价变异系数是 2.4%，NVDA 悲观情景约 12%。
`valuation/trend.py` 会把这种波动和季度间的变化放在一起对照。

## API

| 接口 | 返回 |
|---|---|
| `GET /api/company/{ticker}` | 公司名、交易所、最新申报日期 |
| `POST /api/download` | 财报 zip |
| `GET /api/financials/{ticker}` | 财务图表数据 |
| `GET /api/backlog/{ticker}` | 在手订单和预收款，缺的期从各期申报里补 |
| `GET /api/segments/{ticker}` | 分部营收、客户集中度 |
| `GET /api/insider/{ticker}` | 分好类的 Form 4 交易 |
| `GET /api/offering/{ticker}` | 最近的增发和 ATM 计划 |
| `GET /api/ticker_card/{ticker}` | 单票概况 |
| `GET /api/pe_rank` | 最近一份 Watchlist PE 表 |
| `POST /api/valuation` | 提交估值任务，返回 `job_id` |
| `GET /api/valuation/{job_id}` | 查进度；后面加 `/result` 下载报告 |

下载请求的例子：

```json
{ "ticker": "NVDA", "report_types": ["quarterly", "annual"], "mode": "latest", "latest_count": 1 }
```

字段说明见[完整手册](docs/manual.zh-CN.md#api)。

## 目录

```
app/core/       EDGAR 客户端、大模型客户端、公用函数
app/services/   各项功能和网页接口
app/mobile/     手机 app 的后端
static/         原生 JavaScript 前端，无需构建
valuation/      取数、计算、复算脚本和提示词
deploy/         Docker Compose 部署
tests/          目录和代码对应
```

## 测试

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q
```

CI 另外跑代码检查和两个独立的引擎校验脚本，见 [tests.yml](.github/workflows/tests.yml)。

## SEC 访问限制

SEC 限每秒 10 个请求。本项目逐份下载、间隔 0.12 秒，请不要改成并发。一次最多打包 60 份，可用 `SEC_MAX_FILES` 修改。

## 更多文档

- [完整手册](docs/manual.zh-CN.md)：接口细节、命令行工具、PE 口径、部署
- [估值流水线](valuation/README.md)：假设的格式和口径说明
- [手机接口](docs/mobile-api.md)、[和其他项目之间的约定](docs/contracts.md)
- [路线图](TODO.md)、[事故与教训](LESSONS.md)

相关项目：[watchlist-scanner](https://github.com/chrisudf/watchlist-scanner)，每个交易日扫描两次的美股自选股扫描器。

## 免责声明

仅供研究和学习，不构成投资建议。使用任何数字之前，请对照财报原文核实。

## 许可证

[MIT](LICENSE)
