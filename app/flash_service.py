# -*- coding: utf-8 -*-
"""财报速报：盯着 watchlist 里的公司，业绩 8-K 一到 EDGAR 就取新闻稿、抽数字、和预期比、推送。

GET  /api/feed/flash                    -> {items: 最近的速报（新的在前）, status: 轮询状态}
GET  /api/feed/flash/{accession}        -> 一份速报
POST /api/feed/flash/{accession}/retry  -> 重新抽取这一份（不重复推送）

一份速报按 SEC 的 accession 号存一个文件（jobs/flash/filings/），生成一次，之后谁来看都读它，
不再调模型。只有三种情况会重新生成：上次失败后点了重试；公司发了更正版（那是新的 accession）；
手动重试。

时间线（设计目标是文件到 EDGAR 后一两分钟内推到手机）：
  前一天   每天存一次一致预期（yfinance）——财报一出 Yahoo 就把预期换成下一季的了，必须提前存
  财报日   日历上今天前后一天要出财报的公司，盘前 / 盘后窗口内每 10 秒读一次它的申报列表
  其他     所有公司窗口内每 5 分钟、其余时段每 30 分钟读一次（兜住日历不准和临时公告）
  发现后   取 EX-99.1 → 转文字 → 模型填表 → 程序校验和判定（flash_extract.py）→ 存盘 → 推送

模型那一步需要环境变量 ANTHROPIC_API_KEY。首选模型没成功会换一个模型再试一次。没配、两次都失败、
新闻稿是图片：照样推一条「8-K 到了」带原文链接和事先存好的预期，只是没有抽出来的实际数。

服务器或这个进程挂了的话什么都发不出来，所以另有一条带外的心跳（FLASH_HEARTBEAT_URL）：
轮询正常时每 5 分钟向心跳服务报一次平安，报不上去由那边来告警。

只管 8-K 的 2.02 条目。TSM / ASML 这类外国发行人交的是 6-K，而且要等 EDGAR 早上 6 点开门
才到（公司自己几小时前就发了），这里不处理。
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter

from . import edgar, feed_service
from . import flash_extract as fx

ROOT = Path(__file__).resolve().parent.parent
FLASH_DIR = ROOT / "jobs" / "flash"
ET = ZoneInfo("America/New_York")

MODEL = os.environ.get("FLASH_MODEL", "").strip() or "claude-opus-5-5"
EFFORT = os.environ.get("FLASH_EFFORT", "").strip() or "medium"
# 首选模型没成功时换它再试一次；设成空字符串 = 不重试
FALLBACK_MODEL = os.environ.get("FLASH_FALLBACK_MODEL", "claude-sonnet-5-5").strip()
TICK_SECONDS = float(os.environ.get("FLASH_TICK_SECONDS", "").strip() or 10)
BACKFILL = os.environ.get("FLASH_BACKFILL", "").strip().lower() not in ("0", "false", "no")

HOT_INTERVAL = 10            # 今天前后要出财报的公司，窗口内
WARM_INTERVAL = 5 * 60       # 所有公司窗口内；热门公司窗口外
COLD_INTERVAL = 30 * 60      # 所有公司，EDGAR 收件时段的其余时间
FRESH_SECONDS = 6 * 3600     # 超过这么久才发现的（补录、重启）不推送
MAX_SNAPSHOT_AGE = 14 * 86400
SNAPSHOT_HOUR_ET = 12
MAX_PARALLEL = 3             # 同一时刻最多几份在抽（财报季 16:05 会同时到好几家）
STUCK_SECONDS = 15 * 60
HEARTBEAT_SECONDS = 5 * 60   # 多久向心跳服务报一次平安
UNHEALTHY_ROUNDS = 3         # 连续几轮一家公司都没读成，就不再报平安

_ACC_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")

_next_poll: dict[str, float] = {}
_unsupported: set[str] = set()     # SEC 查不到的代码（ETF 等）
_tasks: set[asyncio.Task] = set()
_status: dict = {}
_snapshot_day: list[str] = [""]
_roster_cache: list = [0.0, [], {}]
_heartbeat: dict = {"at": 0.0, "last_ok": None, "error": None}
_poll_failures: list[int] = [0]
ROSTER_TTL = 300             # 票单和财报日历多久重读一次（每 10 秒一轮，不值得每轮都解析几个文件）


def _log(msg: str) -> None:
    print(f"[flash] {msg}", file=sys.stderr, flush=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    feed_service._atomic_write(path, json.dumps(data, ensure_ascii=False, indent=1))


# ---------------------------------------------------------------- 盯哪些公司、什么时候盯得紧

def watchlist_tickers() -> list[str]:
    """扫描器 watchlist.toml 里的个股（ETF / 指数没有 8-K）。FLASH_TICKERS 可以整个覆盖。"""
    override = os.environ.get("FLASH_TICKERS", "").strip()
    if override:
        return [t.strip().upper() for t in override.split(",") if t.strip()]
    try:
        with (feed_service.REPORTS_DIR.parent / "watchlist.toml").open("rb") as fh:
            tickers = tomllib.load(fh).get("tickers") or {}
    except (OSError, tomllib.TOMLDecodeError):
        return []
    return [t.upper() for t, cfg in tickers.items()
            if isinstance(cfg, dict) and cfg.get("kind", "stock") not in ("etf", "index")]


def earnings_calendar() -> dict[str, str]:
    """{代码: 'YYYY-MM-DD'}：扫描器报告里的下次财报日，没有的用预期快照里的补。都来自 Yahoo，
    会有错的和缺的——所以它只决定谁被盯得紧，不决定谁被盯。"""
    out: dict[str, str] = {}
    for mode in feed_service.MODES:
        raw = feed_service.read_latest(mode)
        for r in (raw or {}).get("results") or []:
            d = r.get("earnings") if isinstance(r, dict) else None
            if isinstance(d, str) and _DATE_RE.match(d) and isinstance(r.get("symbol"), str):
                out.setdefault(r["symbol"].upper(), d[:10])
    for ticker in watchlist_tickers():
        snaps = load_snapshots(ticker)
        d = snaps[-1].get("earnings_date") if snaps else None
        if isinstance(d, str) and _DATE_RE.match(d):
            out.setdefault(ticker, d[:10])
    return out


def hot_tickers(now_et: datetime, calendar: dict[str, str] | None = None) -> set[str]:
    """日历上昨天、今天、明天要出财报的。前后各放一天：Yahoo 的日期常差一天，
    盘后和次日盘前也分不清。"""
    days = {(now_et.date() + timedelta(days=d)).isoformat() for d in (-1, 0, 1)}
    cal = earnings_calendar() if calendar is None else calendar
    return {t for t, d in cal.items() if d in days}


def poll_interval(now_et: datetime, hot: bool) -> int | None:
    """这家公司现在多久读一次申报列表；None = 现在不读。

    窗口是实测出来的：watchlist 近 6 季的业绩 8-K 盘后在 16:00–16:41、盘前在 07:02–07:09
    到 EDGAR。EDGAR 只在工作日 06:00–22:00（美东）收件。
    """
    if now_et.weekday() >= 5:
        return None
    m = now_et.hour * 60 + now_et.minute
    if not 6 * 60 <= m < 22 * 60:
        return None
    in_window = 6 * 60 <= m < 9 * 60 + 35 or 16 * 60 <= m < 18 * 60 + 30
    if in_window:
        return HOT_INTERVAL if hot else WARM_INTERVAL
    return WARM_INTERVAL if hot else COLD_INTERVAL


# ---------------------------------------------------------------- 一致预期快照

def _snap_file(ticker: str) -> Path:
    return FLASH_DIR / "consensus" / f"{ticker}.json"


def load_snapshots(ticker: str) -> list[dict]:
    data = _read_json(_snap_file(ticker), [])
    return [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def take_snapshot(ticker: str) -> dict | None:
    """现在的一致预期（同步、会联网，放线程里跑）。取不到返回 None。"""
    import yfinance as yf     # 进程里别处已经在用；放这里是不想让 import 这个模块就拉起 pandas

    t = yf.Ticker(ticker)
    try:
        ee, rev = t.earnings_estimate, t.revenue_estimate
    except Exception as e:  # noqa: BLE001 —— yfinance 对缺数据的票会抛各种异常
        _log(f"{ticker} 取预期失败 {type(e).__name__}: {e}")
        return None

    def period(key: str) -> dict:
        out = {}
        for df, names in ((ee, {"avg": "eps_avg", "low": "eps_low", "high": "eps_high",
                                "yearAgoEps": "eps_year_ago", "numberOfAnalysts": "eps_analysts"}),
                          (rev, {"avg": "rev_avg", "low": "rev_low", "high": "rev_high",
                                 "yearAgoRevenue": "rev_year_ago",
                                 "numberOfAnalysts": "rev_analysts"})):
            for col, name in names.items():
                try:
                    out[name] = _num(df.loc[key, col])
                except Exception:  # noqa: BLE001 —— 缺行缺列都当没有
                    out[name] = None
        return out

    snap = {"ticker": ticker, "taken_at": _now_iso(), "source": "yfinance",
            "quarter": period("0q"), "next_quarter": period("+1q"),
            "history": [], "earnings_date": None}
    if snap["quarter"].get("eps_avg") is None and snap["quarter"].get("rev_avg") is None:
        return None
    try:
        today = datetime.now(ET).date()
        for ts, row in t.earnings_dates.iterrows():
            day = ts.date()
            if day >= today:
                # 表是新的在前：最后留下的是离今天最近的那个未来日期
                snap["earnings_date"] = day.isoformat()
            else:
                snap["history"].append({"date": day.isoformat(),
                                        "eps_estimate": _num(row.get("EPS Estimate")),
                                        "eps_reported": _num(row.get("Reported EPS"))})
        snap["history"] = snap["history"][:6]
    except Exception as e:  # noqa: BLE001 —— 历史表是锦上添花，取不到不影响快照本身
        _log(f"{ticker} 取财报日历史失败 {type(e).__name__}: {e}")
    return snap


def save_snapshot(snap: dict) -> None:
    snaps = load_snapshots(snap["ticker"])
    _write_json(_snap_file(snap["ticker"]), (snaps + [snap])[-40:])


def consensus_for(ticker: str, accepted_at: str) -> dict | None:
    """这份财报该和哪份预期比：到 EDGAR 之前存下的最后一份快照（不超过 14 天）。

    没有（刚部署、补录旧财报）就退一步：用最新快照里 Yahoo 事后登记的那一行——只有 EPS 的
    预期和实际，没有营收，也带上说明。再没有就 None。
    """
    snaps = load_snapshots(ticker)
    accepted = datetime.fromisoformat(accepted_at)
    for snap in reversed(snaps):
        taken = datetime.fromisoformat(snap["taken_at"])
        if taken < accepted and (accepted - taken).total_seconds() <= MAX_SNAPSHOT_AGE:
            return snap
    day = accepted.astimezone(ET).date()
    for snap in reversed(snaps):
        for row in snap.get("history") or []:
            try:
                gap = abs((datetime.fromisoformat(row["date"]).date() - day).days)
            except (KeyError, ValueError):
                continue
            if gap <= 1 and row.get("eps_estimate") is not None:
                return {"ticker": ticker, "taken_at": None, "source": "yfinance",
                        "note": "这份财报出来之前没存预期；EPS 预期用的是 Yahoo 事后登记的数，营收没有预期",
                        "quarter": {"eps_avg": row["eps_estimate"],
                                    "eps_reported": row.get("eps_reported")},
                        "next_quarter": {}}
    return None


async def snapshot_all(tickers: list[str]) -> int:
    n = 0
    for ticker in tickers:
        if ticker in _unsupported:
            continue
        snap = await asyncio.to_thread(take_snapshot, ticker)
        if snap:
            save_snapshot(snap)
            n += 1
    _log(f"存了 {n} 份一致预期")
    return n


def snapshot_due(now_et: datetime, tickers: list[str]) -> bool:
    """每个工作日美东中午存一次；一份都没有的时候（刚部署）立刻存。"""
    today = now_et.date().isoformat()
    if _snapshot_day[0] == today:
        return False
    none_yet = not any(_snap_file(t).exists() for t in tickers)
    return none_yet or (now_et.weekday() < 5 and now_et.hour >= SNAPSHOT_HOUR_ET)


# ---------------------------------------------------------------- 调模型

def llm_enabled() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


class ExtractError(Exception):
    """抽取这一步没成功。retry=False：换个模型也没用（key 不对、网络不通），不必再试。"""

    def __init__(self, msg: str, *, retry: bool = True):
        super().__init__(msg)
        self.retry = retry


async def _llm_call(model: str, ticker: str, company: str, filed: str, text: str, *,
                    server_fallback: bool) -> tuple[dict, dict]:
    """调一次模型，让它把新闻稿填进 fx.SCHEMA。返回 (模型的回答, 用量)。

    用结构化输出（output_config.format）保证回来的是合法 JSON；回答对不对由 fx.verify 把关。
    流式调用：新闻稿加思考可能要跑几十秒，非流式容易撞上 HTTP 超时。
    """
    import anthropic     # 没配 key 的部署不需要为它付内存

    request = dict(
        model=model,
        max_tokens=32000,
        system=fx.SYSTEM_PROMPT,
        messages=[{"role": "user", "content": fx.user_prompt(ticker, company, filed, text)}],
        output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": fx.SCHEMA}},
    )
    client = anthropic.AsyncAnthropic()      # 读 ANTHROPIC_API_KEY
    if server_fallback:
        # 模型的安全分类器偶尔会误拒一个请求；让 API 自己换到推荐的后备模型重跑，而不是这一份白等
        request.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        open_stream = client.beta.messages.stream
    else:
        open_stream = client.messages.stream
    try:
        async with open_stream(**request) as stream:
            message = await stream.get_final_message()
    except anthropic.AuthenticationError as e:
        raise ExtractError(f"API key 无效：{e.message}", retry=False) from e
    except anthropic.PermissionDeniedError as e:
        raise ExtractError(f"这把 key 没有权限：{e.message}", retry=False) from e
    except anthropic.RateLimitError as e:
        raise ExtractError(f"被限流：{e.message}") from e
    except anthropic.APIStatusError as e:
        raise ExtractError(f"API 报错 {e.status_code}：{e.message}") from e
    except anthropic.APIConnectionError as e:
        raise ExtractError(f"连不上 API：{e}", retry=False) from e
    finally:
        await client.close()
    if message.stop_reason == "refusal":
        raise ExtractError("模型拒绝了这个请求")
    if message.stop_reason == "max_tokens":
        raise ExtractError("模型的回答被截断了")
    # 开了服务端后备时，首选模型拒答前写出的半截文字会留在前面，后备模型的完整回答在最后
    texts = [b.text for b in message.content if b.type == "text"]
    body = texts[-1] if texts else ""
    try:
        data = json.loads(body)
    except ValueError as e:
        raise ExtractError(f"模型的回答不是 JSON：{e}") from e
    if not isinstance(data, dict):
        raise ExtractError("模型的回答不是一个对象")
    usage = {"model": message.model, "input_tokens": message.usage.input_tokens,
             "output_tokens": message.usage.output_tokens}
    return data, usage


async def llm_extract(ticker: str, company: str, filed: str, text: str) -> tuple[dict, dict]:
    """先用首选模型；没成功就换后备模型再试一次。返回 (模型的回答, 用量)。

    第二次不只是换模型，还去掉了 beta 参数，走最朴素的请求：首选那次如果是败在某个参数
    这个模型不认（API 回 400），原样再发一遍只会再败一次。
    用量里的 attempts 记着前面失败的那几次，卡片上会写明这一份是谁抽的。
    """
    plan = [(MODEL, True)]
    if FALLBACK_MODEL and FALLBACK_MODEL != MODEL:
        plan.append((FALLBACK_MODEL, False))
    failed: list[dict] = []
    for i, (model, server_fallback) in enumerate(plan):
        try:
            data, usage = await _llm_call(model, ticker, company, filed, text,
                                          server_fallback=server_fallback)
        except ExtractError as e:
            failed.append({"model": model, "error": str(e)})
            if e.retry and i + 1 < len(plan):
                _log(f"{ticker} {model} 没成功（{e}），换 {plan[i + 1][0]} 再试")
                continue
            why = str(e) if len(failed) == 1 else "；".join(
                f"{f['model']}：{f['error']}" for f in failed)
            raise ExtractError(why, retry=False) from e
        usage["attempts"] = failed
        return data, usage
    raise ExtractError("没有可用的模型", retry=False)      # plan 不会为空，走不到这里


# ---------------------------------------------------------------- 发现新文件

def _record_file(accession: str) -> Path:
    return FLASH_DIR / "filings" / f"{accession}.json"


def load_record(accession: str) -> dict | None:
    rec = _read_json(_record_file(accession), None)
    return rec if isinstance(rec, dict) else None


def list_records(limit: int = 30) -> list[dict]:
    recs = [r for r in (_read_json(p, None) for p in (FLASH_DIR / "filings").glob("*.json"))
            if isinstance(r, dict) and r.get("accepted_at")]
    recs.sort(key=lambda r: r["accepted_at"], reverse=True)
    return recs[:limit]


def earnings_filings(subs: dict) -> list[dict]:
    """申报列表里的业绩 8-K（条目含 2.02），新的在前。"""
    r = (subs.get("filings") or {}).get("recent") or {}
    out = []
    for i, form in enumerate(r.get("form") or []):
        try:
            items, acc = r["items"][i], r["accessionNumber"][i]
            if form not in ("8-K", "8-K/A") or "2.02" not in (items or "") or not _ACC_RE.match(acc):
                continue
            accepted = datetime.fromisoformat(r["acceptanceDateTime"][i].replace("Z", "+00:00"))
            if accepted.tzinfo is None:
                accepted = accepted.replace(tzinfo=timezone.utc)
            out.append({"accession": acc, "form": form, "items": items,
                        "filed": r["filingDate"][i], "primary": r["primaryDocument"][i],
                        "accepted_at": accepted.isoformat()})
        except (KeyError, IndexError, ValueError):
            continue
    out.sort(key=lambda f: f["accepted_at"], reverse=True)
    return out


def _seen_file() -> Path:
    return FLASH_DIR / "seen.json"


def new_filings(ticker: str, filings: list[dict]) -> list[dict]:
    """哪些是没见过的。第一次见到一家公司：全部记成见过，只把最新一份拿出来补录
    （让页面一上线就有东西可看，也顺便验证抽取是通的）。"""
    seen = _read_json(_seen_file(), {})
    if not isinstance(seen, dict):
        seen = {}
    if ticker not in seen:
        todo = filings[:1] if BACKFILL else []
    else:
        known = set(seen[ticker])
        todo = [f for f in filings if f["accession"] not in known]
    seen[ticker] = sorted({*seen.get(ticker, []), *(f["accession"] for f in filings)})
    _write_json(_seen_file(), seen)
    return todo


async def poll_ticker(client, ticker: str, now: float | None = None) -> list[dict]:
    """读一家公司的申报列表，新的业绩 8-K 各起一个后台任务去处理。返回这次发现的。"""
    now = time.time() if now is None else now
    cik, subs = await edgar._submissions(client, ticker)
    todo = new_filings(ticker, earnings_filings(subs))
    for filing in todo:
        age = now - datetime.fromisoformat(filing["accepted_at"]).timestamp()
        task = asyncio.get_running_loop().create_task(
            process(ticker, cik, str(subs.get("name") or ticker), filing,
                    push=age < FRESH_SECONDS))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    return todo


# ---------------------------------------------------------------- 处理一份

_sem: list[asyncio.Semaphore | None] = [None]


def _fallback_text(ticker: str, rec: dict, consensus: dict | None) -> tuple[str, str]:
    q = (consensus or {}).get("quarter") or {}
    parts = []
    if q.get("rev_avg"):
        parts.append(f"预期营收 {fx.fmt_money(q['rev_avg'])}")
    if q.get("eps_avg") is not None:
        parts.append(f"预期 EPS {q['eps_avg']:.2f}")
    why = {"no_llm": "没配 API key，实际数没抽", "no_exhibit": "没找到新闻稿附件",
           "no_text": "新闻稿是图片，读不出文字", "too_long": "附件太长，不像新闻稿",
           "failed": "抽取失败"}.get(rec["status"], "")
    return f"{ticker} 业绩 8-K 已出", " · ".join(p for p in (*parts, why) if p)


async def process(ticker: str, cik: int, company: str, filing: dict, *, push: bool) -> dict:
    """一份 8-K 从头到尾：取新闻稿 → 抽 → 校验 → 判定 → 存盘 → 进动态并推送。"""
    if _sem[0] is None:
        _sem[0] = asyncio.Semaphore(MAX_PARALLEL)
    acc = filing["accession"]
    nodash = acc.replace("-", "")
    rec = {**filing, "ticker": ticker, "cik": cik, "company": company,
           "detected_at": _now_iso(), "status": "processing", "error": None,
           "prompt_version": fx.PROMPT_VERSION,
           "urls": {"index": edgar.INDEX_HTML_URL.format(cik=cik, acc=nodash, acc_dashed=acc),
                    "exhibit": None}}
    _write_json(_record_file(acc), rec)
    consensus = consensus_for(ticker, filing["accepted_at"])
    async with _sem[0]:
        try:
            async with edgar._client(edgar.contact_email()) as client:
                doc = await edgar._8k_press_release(client, cik, nodash, filing["primary"])
                if not doc:
                    rec["status"] = "no_exhibit"
                else:
                    url = edgar.DOC_URL.format(cik=cik, acc=nodash, doc=doc)
                    rec["urls"]["exhibit"] = url
                    resp = await client.get(url)
                    resp.raise_for_status()
                    text = await asyncio.to_thread(fx.html_to_text, resp.content)
                    rec["text_chars"] = len(text)
                    if len(text) < 500:
                        rec["status"] = "no_text"
                    elif len(text) > fx.MAX_DOC_CHARS:
                        rec["status"] = "too_long"
                    elif not llm_enabled():
                        rec["status"] = "no_llm"
                    else:
                        raw, usage = await llm_extract(ticker, company, filing["filed"], text)
                        clean, dropped = fx.verify(raw, text)
                        judged = fx.judge(clean, consensus)
                        if consensus and consensus.get("note"):
                            judged["notes"].insert(0, consensus["note"])
                        for miss in usage.get("attempts") or []:
                            judged["notes"].append(
                                f"{miss['model']} 没成功（{miss['error']}），"
                                f"这一份是 {usage.get('model')} 抽的")
                        rec.update(status="complete", extraction=clean, dropped=dropped,
                                   judged=judged, usage=usage)
        except Exception as e:  # noqa: BLE001 —— 任何失败都落到记录里给页面看，不能让它悄悄消失
            # ExtractError 的文字本来就是写给人看的；别的异常带上类名才知道是哪一步
            why = str(e) if isinstance(e, ExtractError) else f"{type(e).__name__}: {e}"
            rec.update(status="failed", error=why[:500])
            _log(f"{ticker} {acc} 处理失败 {rec['error']}")
    rec["completed_at"] = _now_iso()
    rec["consensus"] = consensus and {k: consensus.get(k) for k in
                                      ("taken_at", "source", "quarter", "next_quarter")}
    if rec["status"] == "complete":
        rec["title"], rec["body"] = fx.headline(ticker, rec["extraction"], rec["judged"])
    else:
        rec["title"], rec["body"] = _fallback_text(ticker, rec, consensus)
    _write_json(_record_file(acc), rec)
    await feed_service.publish({
        "id": f"earnings:{acc}", "topic": "earnings", "kind": "earnings",
        "title": rec["title"], "body": rec["body"], "url": f"/pwa/#flash/{acc}",
        "tag": f"earnings-{ticker}", "generated_et": filing["accepted_at"],
        "quiet": not push}, push=push)
    return rec


def recover_stuck(now: float | None = None) -> int:
    """进程在抽取中途被杀：那份记录会永远停在 processing。启动时把它们标成失败，页面上可以重试。"""
    now = time.time() if now is None else now
    n = 0
    for rec in list_records(limit=10_000):
        if rec.get("status") != "processing":
            continue
        try:
            age = now - datetime.fromisoformat(rec["detected_at"]).timestamp()
        except (KeyError, ValueError):
            age = STUCK_SECONDS + 1
        if age > STUCK_SECONDS:
            rec.update(status="failed", error="处理到一半服务重启了", completed_at=_now_iso())
            rec["title"], rec["body"] = _fallback_text(rec["ticker"], rec, None)
            _write_json(_record_file(rec["accession"]), rec)
            n += 1
    return n


# ---------------------------------------------------------------- 后台循环

async def tick(now: float | None = None) -> list[str]:
    """一轮：到点的公司各读一次申报列表；该存预期了就存。返回这一轮读了哪些公司。"""
    now = time.time() if now is None else now
    now_et = datetime.fromtimestamp(now, ET)
    if now - _roster_cache[0] >= ROSTER_TTL or not _roster_cache[1]:
        _roster_cache[:] = [now, watchlist_tickers(), earnings_calendar()]
    tickers, calendar = _roster_cache[1], _roster_cache[2]
    hot = hot_tickers(now_et, calendar)
    if snapshot_due(now_et, tickers):
        _snapshot_day[0] = now_et.date().isoformat()
        if not any(_snap_file(t).exists() for t in tickers):
            # 刚部署：先把预期存好再往下走，下面补录旧财报时才有东西可比
            await snapshot_all(tickers)
        else:
            task = asyncio.get_running_loop().create_task(snapshot_all(tickers))
            _tasks.add(task)
            task.add_done_callback(_tasks.discard)
    seen = _read_json(_seen_file(), {})
    due = []
    for t in tickers:
        if t in _unsupported or now < _next_poll.get(t, 0):
            continue
        interval = poll_interval(now_et, t in hot)
        # 从没见过的公司不等时段：刚部署时立刻读一次，把最新一份补出来
        if interval is None and t in seen:
            continue
        due.append((t, interval or COLD_INTERVAL))
    polled = []
    failed = 0
    if due:
        async with edgar._client(edgar.contact_email()) as client:
            for t, interval in due:
                _next_poll[t] = now + interval
                try:
                    await poll_ticker(client, t, now)
                    polled.append(t)
                except edgar.EdgarError as e:
                    if e.status == 404:
                        _unsupported.add(t)      # ETF 之类，SEC 没有这个代码，以后不再问
                    else:
                        failed += 1
                        _log(f"{t} 读申报列表失败：{e.msg}")
                except Exception as e:  # noqa: BLE001 —— 一家出错不耽误下一家
                    failed += 1
                    _log(f"{t} 读申报列表失败 {type(e).__name__}: {e}")
                await asyncio.sleep(edgar.REQUEST_GAP)
    # 这一轮该读的全都没读成（SEC 封了我们、网络断了）：记一笔。偶尔一轮不算，连着几轮才算出事
    if failed and not polled:
        _poll_failures[0] += 1
    elif polled:
        _poll_failures[0] = 0
    _status.update(last_tick=_now_iso(), hot=sorted(hot), tickers=tickers, calendar=calendar,
                   unsupported=sorted(_unsupported), poll_failures=_poll_failures[0])
    return polled


def healthy() -> bool:
    return _poll_failures[0] < UNHEALTHY_ROUNDS


async def ping_heartbeat(now: float | None = None) -> bool:
    """向心跳服务报一次平安（每 HEARTBEAT_SECONDS 最多一次）。返回这次有没有真的发。

    只在一切正常时调用——出了问题就不报，由心跳服务按「好久没收到」来告警。这样服务器断电、
    容器被杀、进程卡死、SEC 把我们封了，走的都是同一条告警，而且不依赖这台机器还能往外发东西。
    FLASH_HEARTBEAT_URL 没配时什么都不做。
    """
    url = os.environ.get("FLASH_HEARTBEAT_URL", "").strip()
    if not url:
        return False
    now = time.time() if now is None else now
    if now - _heartbeat["at"] < HEARTBEAT_SECONDS:
        return False
    _heartbeat["at"] = now
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            resp.raise_for_status()
        _heartbeat.update(last_ok=_now_iso(), error=None)
    except Exception as e:  # noqa: BLE001 —— 报平安失败不能影响轮询；心跳服务那边自然会告警
        _heartbeat["error"] = f"{type(e).__name__}: {e}"[:200]
        _log(f"心跳没报上去 {_heartbeat['error']}")
    return True


async def _watch() -> None:
    try:
        n = recover_stuck()
        if n:
            _log(f"{n} 份上次没处理完的记录标成了失败")
    except Exception as e:  # noqa: BLE001
        _log(f"启动检查出错 {type(e).__name__}: {e}")
    while True:
        try:
            edgar.contact_email()
        except edgar.EdgarError as e:
            _status.update(error=e.msg)
            await asyncio.sleep(300)             # 没配 SEC 邮箱：不轮询，隔一阵再看
            continue
        try:
            await tick()
            _status.pop("error", None)
            if healthy():
                await ping_heartbeat()
        except Exception as e:  # noqa: BLE001 —— 轮询不能因为一次意外就停掉
            _log(f"轮询出错 {type(e).__name__}: {e}")
        await asyncio.sleep(TICK_SECONDS)


def start_watcher() -> asyncio.Task | None:
    if os.environ.get("FLASH_WATCH", "").strip().lower() in ("0", "false", "no"):
        return None
    return asyncio.get_running_loop().create_task(_watch())


async def stop_watcher(task: asyncio.Task | None) -> None:
    for t in [task, *_tasks]:
        if t is not None:
            t.cancel()
    for t in [task, *list(_tasks)]:
        if t is None:
            continue
        try:
            await t
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 —— 关停时不关心它们的下场
            pass


# ---------------------------------------------------------------- 接口

router = APIRouter()


@router.get("/api/feed/flash", dependencies=feed_service._read)
async def flash_list(limit: int = 30):
    return {"items": list_records(max(1, min(limit, 100))),
            "status": {**_status, "llm": llm_enabled(), "model": MODEL,
                       "fallback_model": FALLBACK_MODEL if FALLBACK_MODEL != MODEL else "",
                       "watching": bool(_status.get("last_tick")),
                       "heartbeat": {
                           "configured": bool(os.environ.get("FLASH_HEARTBEAT_URL", "").strip()),
                           "last_ok": _heartbeat["last_ok"], "error": _heartbeat["error"]}}}


@router.get("/api/feed/flash/{accession}", dependencies=feed_service._read)
async def flash_one(accession: str):
    rec = load_record(accession) if _ACC_RE.match(accession) else None
    if rec is None:
        raise edgar.EdgarError(404, "没有这份速报")
    return rec


@router.post("/api/feed/flash/{accession}/retry", dependencies=feed_service._write)
async def flash_retry(accession: str):
    rec = load_record(accession) if _ACC_RE.match(accession) else None
    if rec is None:
        raise edgar.EdgarError(404, "没有这份速报")
    if rec.get("status") == "processing":
        raise edgar.EdgarError(409, "这一份正在处理")
    filing = {k: rec[k] for k in ("accession", "form", "items", "filed", "primary", "accepted_at")}
    return await process(rec["ticker"], rec["cik"], rec["company"], filing, push=False)
