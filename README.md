# sec-filing-downloader

**English** | [简体中文](README.zh-CN.md)

[![tests](https://github.com/chrisudf/sec-filing-downloader/actions/workflows/tests.yml/badge.svg)](https://github.com/chrisudf/sec-filing-downloader/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Type a US ticker and get its SEC filings, consistently named and zipped. The same app also charts the
financials, shows where today's P/E sits in the stock's own history, and builds a bear / base / bull
valuation workbook in Excel.

Filings and reported financials come straight from SEC EDGAR. Prices and analyst estimates come from Yahoo Finance.

![Watchlist P/E page: current P/E against each stock's own 10, 5 and 3-year history](docs/watchlist.png)

> The web UI and the generated reports are in Chinese. Code comments and the detailed docs are too.

## What it does

- **Bulk filing download.** 10-K, 10-Q, 20-F, 6-K and 40-F, either the latest N or a range of quarters.
  Files are named like `NVDA_10-K_2025-01-26.htm`, and each zip includes a `manifest.csv` with the source URLs.
- **Valuation report.** P/E, 10-year FCFF DCF, sum-of-the-parts and reverse DCF across three scenarios,
  delivered as an Excel file with live formulas. An LLM proposes the assumptions; code does the arithmetic.
- **Financial charts.** Multi-year financials, order backlog and deferred revenue, segment revenue, and customer
  concentration.
- **Insider trades.** Form 4 transactions plotted on the price line, with open-market buys, private purchases,
  discretionary sales and 10b5-1 sales kept apart.
- **Watchlist P/E.** Current P/E as a percentile of the last 10, 5 and 3 years, next to this year's and next
  year's forward P/E and the 30-day estimate revisions.
- **Share offerings.** The latest priced offering and at-the-market (ATM) programmes, parsed from 424B filings.
- **Mobile backend.** The `/api/m` endpoints behind [TickerWing](https://github.com/chrisudf/tickerwing), the companion phone app.

![Insider trades card for HOOD](docs/insider.jpg)

## Quick start

CI runs on Python 3.13.

**macOS / Linux**

```bash
git clone https://github.com/chrisudf/sec-filing-downloader.git
cd sec-filing-downloader
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
echo "you@example.com" > .sec_email
.venv/bin/python -m uvicorn app.main:app --port 8756
```

**Windows (PowerShell)**

```powershell
git clone https://github.com/chrisudf/sec-filing-downloader.git
cd sec-filing-downloader
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
"you@example.com" | Out-File -Encoding ascii .sec_email
.venv\Scripts\python -m uvicorn app.main:app --port 8756
```

Then open <http://127.0.0.1:8756>.

- **Use your real email in `.sec_email`.** The SEC requires automated clients to identify themselves. The file is
  gitignored; the `SEC_EMAIL` environment variable works too.
- **Start the server with the venv's Python.** Each valuation step runs as a subprocess and inherits that interpreter.

### Choosing a model for valuation reports

Only the valuation report needs an LLM. By default it calls the local [Claude Code](https://claude.com/claude-code)
CLI, so install it and log in first. To use an API instead, open **⚙️ 设置** (Settings) on the home page and pick
Claude, OpenAI, Gemini or DeepSeek. Any program that reads a prompt on stdin and prints JSON also works, through
`VALUATION_JUDGMENT_CMD`.

## How the valuation works

The LLM never does arithmetic. The work is split into three layers:

| Layer | What it does | LLM? |
|---|---|---|
| Data | Pulls XBRL company facts, merges tags, derives Q4 and trailing-twelve-month figures | No |
| Judgment | Reads selected filing sections and returns assumptions only (growth, margins, multiples, WACC), each with its source | Yes |
| Calculation | Computes every number, writes the Excel formulas, then recalculates 16–17 key cells independently | No |

Assumptions are checked against a schema, and the model is asked again if they fail. The report is delivered only when
the independent recalculation matches the engine.

```mermaid
flowchart LR
    SEC["SEC EDGAR"] --> F["fetch_facts.py<br/>XBRL data"]
    SEC --> X["extract_sections.py<br/>filing sections"]
    F --> J["LLM<br/>assumptions + sources"]
    X --> J
    J -- "schema check" --> E["engine.py<br/>P/E, DCF, SOTP, reverse DCF"]
    F --> E
    E --> B["build_report.py<br/>Excel"]
    B --> V["verify_report.py<br/>independent recalculation"]
```

Model judgment still varies between runs: in our tests the blended base target for MSFT had a coefficient of variation
of 2.4%, and NVDA's bear case about 12%. `valuation/trend.py` shows that noise next to quarter-to-quarter changes.

## API

| Endpoint | Returns |
|---|---|
| `GET /api/company/{ticker}` | Name, exchange, latest filing dates |
| `POST /api/download` | Zip of filings |
| `GET /api/financials/{ticker}` | Financial chart data |
| `GET /api/backlog/{ticker}` | Order backlog and deferred revenue, with gaps filled from individual filings |
| `GET /api/segments/{ticker}` | Segment revenue and customer concentration |
| `GET /api/insider/{ticker}` | Classified Form 4 trades |
| `GET /api/offering/{ticker}` | Latest share offering and ATM programme |
| `GET /api/ticker_card/{ticker}` | One-page summary of a stock |
| `GET /api/pe_rank` | Latest watchlist P/E table |
| `POST /api/valuation` | Starts a valuation and returns a `job_id` |
| `GET /api/valuation/{job_id}` | Progress; add `/result` to download the report |

Example download request:

```json
{ "ticker": "NVDA", "report_types": ["quarterly", "annual"], "mode": "latest", "latest_count": 1 }
```

## Project layout

```
app/core/       EDGAR client, LLM client, shared helpers
app/services/   Feature logic and web routes
app/mobile/     Backend for the phone app
static/         Plain JavaScript front end, no build step
valuation/      Data, calculation and verification scripts, plus the LLM prompt
deploy/         Docker Compose setup
tests/          Mirrors the code layout
```

## Tests

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q
```

CI also runs lint and two standalone engine checks; see [tests.yml](.github/workflows/tests.yml).

## SEC fair access

The SEC allows 10 requests per second. This project downloads one file at a time with a 0.12-second gap, so please
don't parallelise it. One request is capped at 60 filings; change that with `SEC_MAX_FILES`.

## More documentation

These are in Chinese:

- [Full manual](docs/manual.zh-CN.md): API details, command-line tools, P/E methodology, deployment
- [Valuation pipeline](valuation/README.md): assumption schema and method notes
- [Mobile API](docs/mobile-api.md) and [contracts with related projects](docs/contracts.md)
- [Roadmap](TODO.md) and [lessons learned](LESSONS.md)

Related project: [watchlist-scanner](https://github.com/chrisudf/watchlist-scanner), a twice-daily US stock scanner.

## Disclaimer

For research and education only. Nothing here is investment advice. Check figures against the original filings before relying on them.

## License

[MIT](LICENSE)
