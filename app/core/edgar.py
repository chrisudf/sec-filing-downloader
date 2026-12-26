"""SEC EDGAR 客户端：代码查询、公司信息、财报下载与打包。

数据源全部来自 SEC 官方公开接口：
- 代码->CIK 映射: https://www.sec.gov/files/company_tickers.json
- 公司提交记录:   https://data.sec.gov/submissions/CIK##########.json
- 文件原件:       https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{doc}

SEC 合规要求：
- User-Agent 必须包含联系方式（邮箱），否则会被拒绝或限流
- 请求频率上限 10 次/秒，所有请求共用一个间隔（valuation/sec_rate.py）
"""
from __future__ import annotations

import asyncio
import csv
import html
import io
import json
import logging
import os
import re
import statistics
import time
import weakref
import zipfile
from datetime import date, timedelta
from pathlib import Path

import httpx

from app.core import tls

from valuation import sec_rate

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/{name}"
DOC_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/index.json"
# 带「Type」列的提交索引页（index.json 只有文件名，没有附件类型）
INDEX_HTML_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{acc_dashed}-index.htm"
MAX_EXHIBITS = 8
MAX_EX13 = 2
MAX_EX40F = 4          # 40-F 的财报、管理层讨论、年度信息表各是一个附件；同意书、声明之类只有几 KB
MIN_EX40F = 100_000
MAX_PENDING_8K = 4     # 一个季度里最多看几份候选业绩 8-K

# 季报（6-K 为中概股等外国发行人）；-KT / -QT 是换财年那段过渡期的报告
QUARTER_FORMS = ("10-Q", "10-QT", "6-K")
# 年报（20-F 为外国发行人，40-F 为加拿大公司；10-K405 是 2002 年以前 10-K 的一种）
ANNUAL_FORMS = ("10-K", "10-KT", "10-K405", "20-F", "40-F")
RARE_FORMS = ("10-QT", "10-KT", "10-K405")

REQUEST_GAP = 0.12   # SEC 限速 10 req/s，留出余量
# 单次打包上限，防止误选超大范围。zip 在内存里打，大公司一份 10-K 十几 MB——
# 1GB 的 droplet 上 60 份能把机器吃光，线上用 SEC_MAX_FILES 压小
MAX_FILES = int(os.environ.get("SEC_MAX_FILES", "60"))
TICKER_TTL = 24 * 3600

_ticker_cache: dict = {"map": None, "ts": 0.0}


class EdgarError(Exception):
    """带 HTTP 状态码的业务异常，直接透传给前端展示。"""

    def __init__(self, status: int, msg: str, code: str | None = None):
        self.status = status
        self.msg = msg
        # 机器可读的原因，前端据此降级而不是只能把 msg 原样展示
        # （annual_only：季度视图画不了、年度可以 → 图表页自动切到年度）
        self.code = code
        super().__init__(msg)


class EdgarBlocked(EdgarError):
    """SEC 回 403：多半是整个地址被限，接着请求只会更糟，调用方应当停手。"""

    def __init__(self):
        super().__init__(502, "SEC 拒绝了请求（403），请确认邮箱格式真实有效")


def upstream_error(e: Exception, what: str = "SEC") -> EdgarError:
    """取数时的网络错误 -> 能直接给用户看的一句话。"""
    status = getattr(getattr(e, "response", None), "status_code", None)
    why = f"返回 {status}" if status else "超时" if isinstance(e, httpx.TimeoutException) \
        else "返回的内容不完整" if isinstance(e, ValueError) else "连不上"
    return EdgarError(502, f"{what} 暂时取不到数据（{why}），请稍后重试")


async def _pace(_request) -> None:
    """每个请求发出前先领一个时间点，见 sec_rate。"""
    delay = sec_rate.reserve(REQUEST_GAP)
    if delay > 0:
        await asyncio.sleep(delay)


def contact_email() -> str:
    """SEC 要求自动化请求的 User-Agent 携带真实联系方式。
    读取顺序：环境变量 SEC_EMAIL → 项目根目录 .sec_email 文件（gitignore）。"""
    email = os.environ.get("SEC_EMAIL", "").strip()
    if not email:
        f = Path(__file__).resolve().parents[2] / ".sec_email"
        if f.exists():
            # 记事本会存成带 BOM 的 UTF-8，Windows PowerShell 5 的 echo > 会存成 UTF-16
            try:
                email = f.read_text(encoding="utf-8-sig").strip()
            except UnicodeDecodeError:
                email = "\ufffd"
    if not (email.isascii() and email.isprintable()):       # 放不进请求头
        raise EdgarError(500, "SEC 联系邮箱读出来不是正常的英文字符：检查环境变量 SEC_EMAIL，"
                              "或把 .sec_email 重新存成 UTF-8")
    if "@" not in email:
        raise EdgarError(
            500,
            "未配置 SEC 联系邮箱：请设置环境变量 SEC_EMAIL，"
            "或在项目根目录创建 .sec_email 文件写入邮箱（SEC 合规要求）",
        )
    return email


def _client(email: str) -> httpx.AsyncClient:
    headers = {"User-Agent": f"sec-filing-downloader/0.1 ({email})"}
    return httpx.AsyncClient(headers=headers, timeout=30.0, follow_redirects=True,
                             verify=tls.context(), event_hooks={"request": [_pace]})


async def _get_json(client: httpx.AsyncClient, url: str) -> dict:
    try:
        resp = await client.get(url)
        if resp.status_code == 403:
            raise EdgarBlocked()
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, json.JSONDecodeError) as e:
        log.warning("SEC 请求失败 %s: %r", url, e)
        raise upstream_error(e) from e


RETRY_WAITS = (2.0, 6.0)     # 附件清单、附件取不到时，隔这么多秒各再试一次


async def _get_retry(client: httpx.AsyncClient, url: str, *, waits: tuple[float, ...] | None = None,
                     missing_ok: bool = False, what: str = "SEC") -> httpx.Response | None:
    """取一个文件。超时、断线、404（刚交的文件有时晚几秒才取得到）、429、5xx 隔几秒再试，
    还不行就抛 EdgarError——「没取到」不能当成「没有」。403 不重试：那是 SEC 在拒绝我们。
    missing_ok：试完还是 404 时返回 None（清单里列着、文件却没有）。"""
    waits = RETRY_WAITS if waits is None else waits
    for i in range(len(waits) + 1):
        try:
            resp = await client.get(url)
            if resp.status_code == 403:
                raise EdgarBlocked()
            resp.raise_for_status()
            return resp
        except httpx.HTTPError as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            again = status is None or status in (404, 429) or status >= 500
            log.warning("SEC 请求失败 %s（第 %d 次）：%r", url, i + 1, e)
            if again and i < len(waits):
                await asyncio.sleep(waits[i])
                continue
            if status == 404 and missing_ok:
                return None
            raise upstream_error(e, what) from e
    raise AssertionError("到不了这里")


TICKER_RETRY = 300     # 代码表刷新失败时先用旧表，过这么久再试


_ticker_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()     # 事件循环 -> 锁
_ticker_failed: list = [0.0, None]      # 最近一次首次下载失败：时间、原因


async def _load_tickers(client: httpx.AsyncClient) -> None:
    raw = await _get_json(client, TICKERS_URL)
    _ticker_cache.update(map={v["ticker"].upper(): v for v in raw.values()}, ts=time.time())


async def _ticker_map(client: httpx.AsyncClient) -> dict[str, dict]:
    if _ticker_cache["map"] is None:
        asked = time.monotonic()
        lock = _ticker_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())
        async with lock:              # 刚启动时同时来的几个请求只下载一份
            if _ticker_cache["map"] is None:
                at, err = _ticker_failed
                if at >= asked and err:       # 排队时别人刚试过、没成：不再一个接一个地各等一次超时
                    raise EdgarError(err.status, err.msg, err.code)
                try:
                    await _load_tickers(client)
                except EdgarError as e:
                    _ticker_failed[:] = [time.monotonic(), e]
                    raise
    elif time.time() - _ticker_cache["ts"] > TICKER_TTL:
        # 先把下次刷新往后推，再去取：同时来的请求直接用旧表，取到一半被取消也不会每次都重来
        _ticker_cache["ts"] = time.time() - TICKER_TTL + TICKER_RETRY
        try:
            await _load_tickers(client)
        except EdgarError:
            pass                      # 旧表照用
    return _ticker_cache["map"]


async def _submissions(client: httpx.AsyncClient, ticker: str) -> tuple[int, dict]:
    mapping = await _ticker_map(client)
    # SEC 映射表对分级股用连字符（BRK-B / BF-B），用户习惯输入 BRK.B
    entry = mapping.get(ticker) or mapping.get(ticker.replace(".", "-"))
    if entry is None:
        raise EdgarError(404, f"SEC EDGAR 中未找到股票代码 {ticker}")
    cik = int(entry["cik_str"])
    subs = await _get_json(client, SUBMISSIONS_URL.format(name=f"CIK{cik:010d}.json"))
    return cik, subs


def quarter_start(year: int, quarter: int) -> date:
    return date(year, 3 * (quarter - 1) + 1, 1)


def quarter_end(year: int, quarter: int) -> date:
    if quarter == 4:
        return date(year, 12, 31)
    return quarter_start(year, quarter + 1) - timedelta(days=1)


def _rows(block: dict) -> list[dict]:
    keys = ("accessionNumber", "form", "filingDate", "reportDate", "primaryDocument", "size")
    out = [{k: block[k][i] for k in keys} for i in range(len(block["form"]))]
    # items 仅 8-K 类表单有意义（"2.02"=业绩公告）；旧分页文件可能缺该数组
    items = block.get("items")
    if items:
        for i, r in enumerate(out):
            r["items"] = items[i] if i < len(items) else ""
    return out


def _near_quarter_end(d: str) -> bool:
    """离最近的季度末不超过 7 天。按 52/53 周结账的公司期末不在月底：ASML 是 2026-06-28、2026-09-27。"""
    try:
        dt = date.fromisoformat(d)
    except (ValueError, TypeError):
        return False
    return any(abs((dt - quarter_end(y, q)).days) <= 7
               for y in (dt.year - 1, dt.year) for q in (1, 2, 3, 4))


def covers_quarter(row: dict) -> bool:
    """这份 6-K 的 reportDate 是不是它讲的那一季的期末。

    不少外国公司填的是提交当天（阿里、京东、丰田、SAP），碰巧落在季度末也不算——按日期像不像
    季度末来认，2026-12 的阿里会一直选中 2022-09-30 交的一份公告。"""
    end, filed = row.get("reportDate") or "", row.get("filingDate") or ""
    try:
        gap = (date.fromisoformat(filed) - date.fromisoformat(end)).days
    except ValueError:
        return False
    return gap >= 5 and _near_quarter_end(end)


SMALL_6K = 500_000      # 业绩（财报或新闻稿带附件）基本都在这个字节数以上
# 台积电月营收、诺和诺德薪酬报告、ASML 按荷兰法另出的年报（87 MB，业绩新闻稿早一个月就交了）
_NOT_RESULTS = re.compile(r"revenue|remuneration|month-?end|annual.?report", re.I)


def _pick_latest_6k(matches: list[dict], count: int) -> list[dict]:
    """外国公司把业绩、月营收、人事公告都按 6-K 交，清单里没有标题，只能按日期和大小挑。

    业绩一季一次，所以每个日历季度（按提交日）最多留一份：先看报告期是季度末的，再取最大的。
    比其它几季那份小得多，说明这一季的业绩还没出（只有月营收之类），这一季跳过。"""
    quarters: dict[tuple[str, int], list[dict]] = {}
    for r in matches:
        quarters.setdefault((r["filingDate"][:4], (int(r["filingDate"][5:7]) + 2) // 3), []).append(r)
    order = sorted(quarters, reverse=True)
    dated = {q: [r for r in quarters[q] if covers_quarter(r)] for q in order}
    # 平时都写明报告期的公司，没写的那一季就是没交业绩（Spotify 的 Q4 只在年报里）。
    # 最近三季都没写就不算：联电 2025 年年中起改填提交日了
    recent = order[:6]
    if any(dated[q] for q in recent[:3]) and 2 * sum(1 for q in recent if dated[q]) >= len(recent):
        order = [q for q in order if dated[q]]
    picks = []
    for q in order:
        rows = dated[q] or quarters[q]
        # 按文件名排除只在还有像样的另一份时才算：联电的四季度业绩就叫 2025_annual_reports.htm
        rows = [r for r in rows if (r.get("size") or 0) >= SMALL_6K
                and not _NOT_RESULTS.search(r.get("primaryDocument") or "")] or rows
        picks.append(max(rows, key=lambda r: r.get("size") or 0))
    usual = statistics.median([r.get("size") or 0 for r in picks[:8]] or [0])
    picks = [r for r in picks
             if (r.get("size") or 0) >= SMALL_6K or (r.get("size") or 0) * 5 >= usual]
    return picks[:count]


async def company_info(ticker: str, email: str) -> dict:
    ticker = ticker.strip().upper()
    async with _client(email) as client:
        cik, subs = await _submissions(client, ticker)

    # recent 数组按提交时间倒序，取每种表单的第一条即最新
    latest: dict[str, dict] = {}
    for row in _rows(subs["filings"]["recent"]):
        form = row["form"]
        if form in QUARTER_FORMS + ANNUAL_FORMS and form not in latest:
            latest[form] = {"filingDate": row["filingDate"], "reportDate": row["reportDate"]}
    # 过渡期报告只在它就是最新一份时才列：2016 年换过财年的公司，不用一直挂着那份 10-KT
    for group in (QUARTER_FORMS, ANNUAL_FORMS):
        newest = max((latest[f]["filingDate"] for f in group if f in latest), default="")
        for f in group:
            if f in RARE_FORMS and f in latest and latest[f]["filingDate"] < newest:
                del latest[f]

    return {
        "ticker": ticker,
        "cik": cik,
        "name": subs.get("name") or "",
        "exchanges": [e for e in (subs.get("exchanges") or []) if e],
        "website": subs.get("website") or "",
        "investorWebsite": subs.get("investorWebsite") or "",
        "fiscalYearEnd": subs.get("fiscalYearEnd") or "",
        "latest": latest,
    }


async def recent_filings(ticker: str, email: str) -> list[dict]:
    """submissions 的 recent 提交清单（form/filingDate/reportDate/items…），
    不下载任何文档——估值管道的「报告期后 filing 索引」用。recent 覆盖最近
    约 1000 条，对"报告期（≤1 个季度前）之后"的窗口绰绰有余，不拉分页文件。"""
    ticker = ticker.strip().upper()
    async with _client(email) as client:
        _, subs = await _submissions(client, ticker)
    return _rows(subs["filings"]["recent"])


async def _list_filings(
    client: httpx.AsyncClient, subs: dict, forms: list[str], dstart: date, dend: date
) -> list[dict]:
    rows = _rows(subs["filings"]["recent"])

    # recent 只含最近约 1000 条，更早的按需拉分页文件。
    # 分页按 filingDate 索引，而下面按 reportDate 过滤：财报在报告期结束后才提交
    # （10-K 可晚 2-3 个月），窗口需向后放宽，否则报告期在区间尾部的老财报会被漏掉
    fetch_until = (dend + timedelta(days=400)).isoformat()
    for extra in subs["filings"].get("files", []):
        if extra["filingTo"] >= dstart.isoformat() and extra["filingFrom"] <= fetch_until:
            older = await _get_json(client, SUBMISSIONS_URL.format(name=extra["name"]))
            rows += _rows(older)

    picked = []
    seen_acc: set[str] = set()
    for row in rows:
        if row["form"] not in forms or row["accessionNumber"] in seen_acc:
            continue
        seen_acc.add(row["accessionNumber"])
        basis = row["reportDate"] or row["filingDate"]
        try:
            d = date.fromisoformat(basis)
        except ValueError:
            continue
        if dstart <= d <= dend:
            picked.append(row)

    picked.sort(key=lambda r: r["reportDate"] or r["filingDate"])
    return picked


async def build_zip(
    ticker: str, email: str, forms: list[str], dstart: date, dend: date
) -> tuple[bytes, dict]:
    """下载区间内所有匹配财报，重命名后打成 zip，附 manifest.csv。返回 (zip, 份数)，份数见 _pack。"""
    ticker = ticker.strip().upper()
    async with _client(email) as client:
        cik, subs = await _submissions(client, ticker)
        picked = await _list_filings(client, subs, forms, dstart, dend)

        if not picked:
            raise EdgarError(404, "该时间范围内没有找到符合条件的财报文件")
        if len(picked) > MAX_FILES:
            raise EdgarError(
                400, f"匹配到 {len(picked)} 份财报，超过单次 {MAX_FILES} 份上限，请缩小时间范围"
            )
        return await _pack(client, cik, ticker, picked)


def _pending_earnings_8ks(rows: list[dict], picked: list[dict]) -> list[dict]:
    """晚于所有已选定期报告、items 含 2.02 的 8-K，新的在前。

    业绩公布走 8-K(新闻稿在 EX-99 附件),10-Q 大科技隔 0-2 天、银行/中盘
    2-6 周后才交——这个窗口里"最新定期报告"整整落后一个季度且时效块不报警。
    这里只是候选：2.02 不等于业绩已公布，还要看新闻稿正文（_pending_release）。"""
    if not picked:
        return []
    latest_periodic = max(r["filingDate"] for r in picked)
    return sorted((r for r in rows if r["form"] == "8-K" and "2.02" in (r.get("items") or "")
                   and r["filingDate"] > latest_periodic),
                  key=lambda r: r["filingDate"], reverse=True)


# 净利 / 每股收益字样后面不远处跟着金额（$1.7、1,373、0.39）；卡特彼勒写的是 profit per share。
# 不按表格行找：特斯拉的业绩新闻稿一张表都没有，数字全是定位排版的文字。日期和「Q3」不算金额。
_PROFIT_RE = re.compile(
    r"(?:net\s+\(?(?:income|loss|earnings|profit)\b"
    r"|(?:earnings|income|profit|loss)\)?\s+per\s+(?:[\w-]+\s+){0,4}(?:share|unit)|\bEPS\b)"
    r".{0,160}?(?:\$\s*\(?\d|\d{1,3}(?:,\d{3})+|\d+\.\d+)", re.I)


def _is_results_release(content: bytes) -> bool:
    """这份新闻稿里有没有利润数。

    特斯拉、Rivian、Lucid 每季初的交付量公告也走 Item 2.02，比真正的业绩早三四周，
    正文只说「净利润等到公布业绩那天再说」。"""
    return bool(_PROFIT_RE.search(_plain_text(content)))


async def _pending_release(client: httpx.AsyncClient, cik: int, rows: list[dict],
                           picked: list[dict]) -> dict | None:
    """业绩已公布、但对应 10-Q/10-K 还没交时，返回那份 8-K（带上取到的新闻稿：
    release = (网址, 文件名, 内容)）。候选里最新的一份不是业绩就往前找。"""
    for row in _pending_earnings_8ks(rows, picked)[:MAX_PENDING_8K]:
        got = await _8k_release(client, cik, row["accessionNumber"], row["primaryDocument"])
        if got and _is_results_release(got[2]):
            return {**row, "release": got}
    return None


async def _8k_release(client: httpx.AsyncClient, cik: int, accession: str, primary: str, *,
                      waits: tuple[float, ...] | None = None) -> tuple[str, str, bytes] | None:
    """这份 8-K 的新闻稿：(网址, 文件名, 内容)；确实没有附件时 None，取不到抛 EdgarError。

    看前两个附件，取第一个有利润数的：阿波罗的 EX-99.1 只是一封短信，数字在另一个附件里。
    都没有利润数（比如交付量公告）就是第一个。"""
    acc = accession.replace("-", "")
    first, missing = None, False
    names = await _8k_exhibits(client, cik, accession, primary, waits=waits)
    for ex in names[:2]:
        url = DOC_URL.format(cik=cik, acc=acc, doc=ex)
        resp = await _get_retry(client, url, waits=waits, missing_ok=True)
        if resp is None:
            missing = True
            continue
        got = (url, ex.rsplit("/", 1)[-1], resp.content)
        if await asyncio.to_thread(_is_results_release, resp.content):
            return got
        first = first or got
    if missing:          # 有利润数的可能就是没取到的那个
        raise EdgarError(502, "SEC 的清单里有新闻稿附件，但文件还取不到（404），请稍后重试")
    return first


def _exhibit_rank(typ: str) -> int:
    """EX-99.1 最前，不带小号的 EX-99 其次，再是 EX-99.2 之后的。"""
    m = re.fullmatch(r"EX-99(?:\.0*(\d+))?.*", typ)
    return 9 if not m else 1 if not m.group(1) else 0 if m.group(1) == "1" else 2


def _name_rank(name: str) -> int:
    """只有文件名时猜附件编号：ex99-1、exhibit991、dex991 是 99.1；ex99-2、exhibit992 不是。"""
    if re.search(r"99[._-]?0?1(?!\d)", name):
        return 0
    return 2 if re.search(r"99[._-]?0?[2-9](?!\d)", name) else 1 if "99" in name else 3


async def _8k_exhibits(client: httpx.AsyncClient, cik: int, accession: str, primary: str, *,
                       waits: tuple[float, ...] | None = None) -> list[str]:
    """8-K 的 htm 附件，最像业绩新闻稿的在前（EX-99.1 → EX-99 → EX-99.2 …）。

    按提交索引页的 Type 列认：文件名没有规律，补充材料（EX-99.2）又常比新闻稿大。
    索引页取不到或读不出表格，才退到 index.json 按文件名猜；两个都取不到就抛错——
    空列表只表示「看到了清单，里面没有附件」。"""
    acc = accession.replace("-", "")
    try:
        page = await _get_retry(client, INDEX_HTML_URL.format(cik=cik, acc=acc, acc_dashed=accession),
                                waits=waits)
        rows = _index_rows(page.text)
    except EdgarBlocked:
        raise
    except EdgarError:
        rows = []
    if rows:
        docs = [(t, n) for t, n in rows if t.startswith("EX-") and not t.startswith("EX-10")
                and n != primary]
        return list(dict.fromkeys(n for _, n in sorted(docs, key=lambda d: _exhibit_rank(d[0]))))
    cands = [(_name_rank(name.lower()), -size, name)
             for name, size in await _htm_attachments(client, cik, acc, primary, waits=waits)]
    return [name for *_, name in sorted(cands, key=lambda c: c[:2])]


async def _htm_attachments(client: httpx.AsyncClient, cik: int, acc: str, primary: str, *,
                           waits: tuple[float, ...] | None = None) -> list[tuple[str, int]]:
    """index.json 里除正文以外的 htm 文件：[(文件名, 大小)]。取不到抛 EdgarError。"""
    resp = await _get_retry(client, INDEX_URL.format(cik=cik, acc=acc), waits=waits)
    try:
        items = resp.json()["directory"]["item"]
    except (ValueError, KeyError, TypeError) as e:
        raise upstream_error(ValueError("附件清单")) from e
    out = []
    for it in items:
        name = it.get("name", "")
        low = name.lower()
        if name == primary or "index" in low or not low.endswith((".htm", ".html")):
            continue
        if re.fullmatch(r"r\d+\.html?", low):     # 带 XBRL 的申报：EDGAR 给每张报表生成的网页
            continue
        out.append((name, int(it.get("size") or 0)))
    return out


MAX_OLDER_PAGES = 12


def _pick_latest(rows: list[dict], group: tuple[str, ...], count: int) -> list[dict]:
    """这一组表单里最新的 count 份，新的在前。改交过表单的公司（10-Q 换成 6-K），6-K 先挑出业绩再一起排。"""
    six_k = [r for r in rows if r["form"] == "6-K" and "6-K" in group]
    rest = [r for r in rows if r["form"] in group and r["form"] != "6-K"]
    if not rest:
        return _pick_latest_6k(six_k, count)
    both = _pick_latest_6k(six_k, len(six_k)) + rest
    return sorted(both, key=lambda r: r["reportDate"] or r["filingDate"], reverse=True)[:count]


async def _latest_of_groups(client: httpx.AsyncClient, subs: dict, recent: list[dict],
                            form_groups: list[tuple[str, ...]], count: int) -> list[list[dict]]:
    """每组表单最新的 count 份。最近的清单里凑不够时，从新到旧翻分页补，每组各自够了就停。

    摩根大通一年发两万多份票据，清单只够装一年：要 2 份年报，第二份在第 10 页。"""
    pages = sorted(subs["filings"].get("files") or [], key=lambda p: p["filingTo"], reverse=True)[:MAX_OLDER_PAGES]
    older: list[list[dict]] = []      # 翻过的分页，两组共用
    out = []
    for group in form_groups:
        rows, top = list(recent), _pick_latest(recent, group, count)
        for i, page in enumerate(pages):
            if len(top) >= count:
                break
            if i == len(older):
                older.append(_rows(await _get_json(client, SUBMISSIONS_URL.format(name=page["name"]))))
            rows += older[i]
            top = _pick_latest(rows, group, count)
        out.append(top)
    return out


async def build_zip_latest(
    ticker: str, email: str, form_groups: list[tuple[str, ...]], count: int,
    include_pending_8k: bool = False,
) -> tuple[bytes, dict]:
    """每组表单（季报组/年报组）各取最新 count 份，打包返回 (zip, 份数)。份数见 _pack，
    另有 found：每组实际找到几份，可能比要的少。

    按报告期倒序取，10-K/20-F、10-Q/6-K 同组互斥（美国公司只会有前者，
    外国发行人只会有后者），所以组内直接取最新即可。
    注意：6-K 没有标题，挑哪一份靠日期和大小（_pick_latest_6k），公告又大又多的公司
    （阿里）仍可能挑错。

    include_pending_8k=True（估值管道用）：若业绩 8-K 比最新定期报告新
    （PENDING_10Q 状态），把它的 EX-99.1 新闻稿一并打包（正文没有利润数的不算，
    比如季度交付量公告）——一旦 10-Q 提交,
    该状态自动消失,行为回到只打包定期报告。
    """
    ticker = ticker.strip().upper()
    async with _client(email) as client:
        cik, subs = await _submissions(client, ticker)
        rows = _rows(subs["filings"]["recent"])

        picked: list[dict] = []
        found: list[int] = []
        seen: set[str] = set()
        for top in await _latest_of_groups(client, subs, rows, form_groups, count):
            found.append(len(top))
            for row in top:
                if row["accessionNumber"] not in seen:
                    seen.add(row["accessionNumber"])
                    picked.append(row)

        if not picked:
            raise EdgarError(404, "没有找到符合条件的财报文件")
        if include_pending_8k and not os.environ.get("VALUATION_NO_8K"):
            pending = await _pending_release(client, cik, rows, picked)
            if pending:
                picked.append(pending)
        picked.sort(key=lambda r: r["reportDate"] or r["filingDate"])
        data, counts = await _pack(client, cik, ticker, picked)
        return data, {**counts, "found": found}


async def _6k_exhibits(client: httpx.AsyncClient, cik: int, acc: str, primary: str) -> list[str]:
    """6-K 的正文往往只是封面信，季度业绩在同一提交的 EX-99 附件里，
    从 index.json 把附件 htm 一并带上（跳过图片/XBRL 等资源文件）。
    清单取不到时抛错：只给一张封面却说下载完成，比报错更糟。"""
    return [name for name, _ in await _htm_attachments(client, cik, acc, primary)][:MAX_EXHIBITS]


async def _40f_exhibits(client: httpx.AsyncClient, cik: int, acc: str, primary: str) -> list[str]:
    """40-F 的正文多半是封面加交叉引用，财务报表、管理层讨论、年度信息表各是一个附件：带最大的几个。"""
    big = [x for x in await _htm_attachments(client, cik, acc, primary) if x[1] >= MIN_EX40F]
    return [name for name, _ in sorted(big, key=lambda x: -x[1])[:MAX_EX40F]]


def _plain_text(content: bytes) -> str:
    """去标签、合并空白，只用来找短语。"""
    text = html.unescape(re.sub(r"<[^>]+>", " ", content.decode("utf-8", "ignore")))
    return re.sub(r"\s+", " ", text)


_ANNUAL_REPORT_RE = re.compile(
    r"annual report to (?:stock|share|security )holders", re.I)
_INCORP_RE = re.compile(r"incorporated (?:herein )?by reference", re.I)


def _incorporates_annual_report(content: bytes) -> bool:
    """10-K 主文档是否把财报/附注「以引用方式并入」年报附件（EX-13）？

    IBM 型 10-K 主文档只有封面、风险因素和一串交叉引用——财务报表、附注、
    关键会计估计全部写成 "included in IBM's 2025 Annual Report to Stockholders
    and is incorporated herein by reference"，真正的内容在同一提交的 EX-13 里。
    只下主文档时判断层拿不到税务/养老金/摊销附注，却会照样声明"已核对"。
    判据取两个短语同时出现：只有其一（普通 10-K 里常见 "incorporated by
    reference" 引用委托书/附件）不触发。"""
    text = _plain_text(content)
    return bool(_ANNUAL_REPORT_RE.search(text) and _INCORP_RE.search(text))


def _index_rows(index_html: str) -> list[tuple[str, str]]:
    """提交索引页（-index.htm）的文档表：[(Type, htm 文件名)]，按页面上的顺序。

    文件名没有规律，不能按名字猜：IBM FY2025 的 EX-13 叫 ibm-20251231_d2.htm，
    FY2019 叫 ibm-20191231xex13907c3.htm。Type 列才是 SEC 的权威分类。
    表格列序：Seq | Description | Document | Type | Size。"""
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", index_html, re.S | re.I):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
        if len(cells) < 4:
            continue
        typ = re.sub(r"<[^>]+>", "", cells[3]).strip().upper()
        m = re.search(r'href="([^"]+)"', cells[2])
        if not m:
            continue
        # iXBRL 附件的链接形如 /ix?doc=/Archives/.../ibm-20251231_d2.htm
        name = m.group(1).rsplit("/", 1)[-1]
        if name.lower().endswith((".htm", ".html")):
            out.append((typ, name))
    return out


def _index_exhibits(index_html: str, ex_type: str) -> list[str]:
    """提交索引页里某一类文档的文件名（EX-99 也收 EX-99.1、EX-99.2）。"""
    return list(dict.fromkeys(name for typ, name in _index_rows(index_html)
                              if typ == ex_type or typ.startswith(ex_type + ".")))


async def _10k_ex13(client: httpx.AsyncClient, cik: int, acc: str,
                    acc_dashed: str) -> list[str]:
    """10-K 同一提交里的 EX-13 附件文件名。取不到索引页时抛错：财报就在这个附件里，
    只给一份主文档却说下载完成，比报错更糟。"""
    resp = await _get_retry(client, INDEX_HTML_URL.format(cik=cik, acc=acc, acc_dashed=acc_dashed))
    return _index_exhibits(resp.text, "EX-13")[:MAX_EX13]


async def _attachments(client: httpx.AsyncClient, cik: int, acc: str, row: dict,
                       body: bytes) -> tuple[list[str], str, str]:
    """这份财报要一起带上的附件 -> (文件名, 我们文件名里的标记, manifest 里的说明)。多数 10-K / 10-Q 不用带。"""
    form, primary = row["form"], row["primaryDocument"]
    if not primary:
        return [], "", ""
    if form == "6-K":
        return await _6k_exhibits(client, cik, acc, primary), "ex", "exhibit"
    if form == "40-F":
        return (await _40f_exhibits(client, cik, acc, primary), "ex",
                "exhibit, 年报正文：财务报表、管理层讨论、年度信息表")
    # 10-K 把财报以引用方式并入年报（EX-13）时，主文档里没有报表和附注；判据不成立时零额外请求
    if form.startswith("10-K") and _incorporates_annual_report(body):
        return (await _10k_ex13(client, cik, acc, row["accessionNumber"]), "ex13",
                "exhibit 13, 年报正文：财务报表与附注")
    return [], "", ""


async def _pack(
    client: httpx.AsyncClient, cik: int, ticker: str, picked: list[dict]
) -> tuple[bytes, dict]:
    """-> (zip, {"filings": 几份财报, "files": 几个文件（含附件，不含 manifest）,
    "skipped": 几个附件在 SEC 的清单里有、文件却取不到})。"""
    buf = io.BytesIO()
    manifest: list[dict] = []
    used: set[str] = set()
    skipped = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for row in picked:
            acc = row["accessionNumber"].replace("-", "")

            if row["form"] == "8-K":
                # 业绩 8-K:封面正文无内容,只带 EX-99.1 新闻稿。
                # reportDate 用 8-K 的事件日(=公布日),天然触发估值层的
                # "出现新报告期"连续性失效——新财报就是新证据。
                # 新闻稿在 _pending_release 里已经取好（要先看正文才知道是不是业绩）。
                ex_url, ex, content = row["release"]
                period = row["reportDate"] or row["filingDate"]
                ex_name = f"{ticker}_8-K_{period}_ex_{ex}"
                used.add(ex_name)
                zf.writestr(ex_name, content)
                manifest.append(
                    {
                        "file": ex_name,
                        "form": "8-K (exhibit 99.1, 业绩新闻稿, 未经审计)",
                        "reportDate": row["reportDate"],
                        "filingDate": row["filingDate"],
                        "accessionNumber": row["accessionNumber"],
                        "sourceUrl": ex_url,
                    }
                )
                continue

            # 早期文件没有 primaryDocument，退回完整提交文本
            doc = row["primaryDocument"] or f"{row['accessionNumber']}.txt"
            url = DOC_URL.format(cik=cik, acc=acc, doc=doc)

            resp = await _get_retry(
                client, url, what=f"{row['form']}（{row['reportDate'] or row['filingDate']}）")

            period = row["reportDate"] or row["filingDate"]
            ext = "." + doc.rsplit(".", 1)[-1] if "." in doc else ".txt"
            name = f"{ticker}_{row['form'].replace('/', '')}_{period}{ext}"
            if name in used:
                name = f"{ticker}_{row['form'].replace('/', '')}_{period}_{acc[-6:]}{ext}"
            used.add(name)

            zf.writestr(name, resp.content)
            manifest.append(
                {
                    "file": name,
                    "form": row["form"],
                    "reportDate": row["reportDate"],
                    "filingDate": row["filingDate"],
                    "accessionNumber": row["accessionNumber"],
                    "sourceUrl": url,
                }
            )

            names, mark, note = await _attachments(client, cik, acc, row, resp.content)
            for ex in names:
                ex_url = DOC_URL.format(cik=cik, acc=acc, doc=ex)
                ex_resp = await _get_retry(client, ex_url, missing_ok=True)
                if ex_resp is None:
                    skipped += 1
                    continue
                form, base = row["form"].replace("/", ""), ex.rsplit("/", 1)[-1]
                ex_name = f"{ticker}_{form}_{period}_{mark}_{base}"
                if ex_name in used:
                    # 不同提交的附件可能同名（如 ex99-1.htm），加 accession 后缀而不是丢弃
                    ex_name = f"{ticker}_{form}_{period}_{acc[-6:]}_{mark}_{base}"
                if ex_name in used:
                    continue
                used.add(ex_name)
                zf.writestr(ex_name, ex_resp.content)
                manifest.append(
                    {
                        "file": ex_name,
                        "form": f"{row['form']} ({note})",
                        "reportDate": row["reportDate"],
                        "filingDate": row["filingDate"],
                        "accessionNumber": row["accessionNumber"],
                        "sourceUrl": ex_url,
                    }
                )

        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=list(manifest[0].keys()))
        writer.writeheader()
        writer.writerows(manifest)
        zf.writestr("manifest.csv", out.getvalue())

    return buf.getvalue(), {"filings": len(picked), "files": len(manifest), "skipped": skipped}
