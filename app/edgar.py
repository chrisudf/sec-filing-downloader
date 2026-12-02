"""SEC EDGAR 客户端：代码查询、公司信息、财报下载与打包。

数据源全部来自 SEC 官方公开接口：
- 代码->CIK 映射: https://www.sec.gov/files/company_tickers.json
- 公司提交记录:   https://data.sec.gov/submissions/CIK##########.json
- 文件原件:       https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{doc}

SEC 合规要求：
- User-Agent 必须包含联系方式（邮箱），否则会被拒绝或限流
- 请求频率上限 10 次/秒，这里每次下载之间留 0.12s 间隔
"""
from __future__ import annotations

import asyncio
import csv
import html
import io
import os
import re
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

import httpx

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/{name}"
DOC_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/index.json"
# 带「Type」列的提交索引页（index.json 只有文件名，没有附件类型）
INDEX_HTML_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{acc_dashed}-index.htm"
MAX_EXHIBITS = 8
MAX_EX13 = 2

QUARTER_FORMS = ("10-Q", "6-K")   # 季报（6-K 为中概股等外国发行人）
ANNUAL_FORMS = ("10-K", "20-F")   # 年报（20-F 为外国发行人）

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


def contact_email() -> str:
    """SEC 要求自动化请求的 User-Agent 携带真实联系方式。
    读取顺序：环境变量 SEC_EMAIL → 项目根目录 .sec_email 文件（gitignore）。"""
    email = os.environ.get("SEC_EMAIL", "").strip()
    if not email:
        f = Path(__file__).resolve().parent.parent / ".sec_email"
        if f.exists():
            email = f.read_text(encoding="utf-8").strip()
    if "@" not in email:
        raise EdgarError(
            500,
            "未配置 SEC 联系邮箱：请设置环境变量 SEC_EMAIL，"
            "或在项目根目录创建 .sec_email 文件写入邮箱（SEC 合规要求）",
        )
    return email


def _client(email: str) -> httpx.AsyncClient:
    headers = {"User-Agent": f"sec-filing-downloader/0.1 ({email})"}
    return httpx.AsyncClient(headers=headers, timeout=30.0, follow_redirects=True)


async def _get_json(client: httpx.AsyncClient, url: str) -> dict:
    resp = await client.get(url)
    if resp.status_code == 403:
        raise EdgarError(502, "SEC 拒绝了请求（403），请确认邮箱格式真实有效")
    resp.raise_for_status()
    return resp.json()


async def _ticker_map(client: httpx.AsyncClient) -> dict[str, dict]:
    now = time.time()
    if _ticker_cache["map"] is None or now - _ticker_cache["ts"] > TICKER_TTL:
        raw = await _get_json(client, TICKERS_URL)
        _ticker_cache["map"] = {v["ticker"].upper(): v for v in raw.values()}
        _ticker_cache["ts"] = now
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


def _is_quarter_end(d: str) -> bool:
    """精确的季度末日（3/6/9/12 月最后一天）。TSM 类发行人的业绩 6-K
    reportDate 就是季度末；BABA 类用发布日，识别它们需要全文搜索（见 TODO）。"""
    try:
        dt = date.fromisoformat(d)
    except (ValueError, TypeError):
        return False
    return dt.month in (3, 6, 9, 12) and (dt + timedelta(days=1)).month != dt.month


def _pick_latest_6k(matches: list[dict], count: int) -> list[dict]:
    """6-K 智能挑选：外国发行人把新闻稿、人事公告、月度营收都按 6-K 提交，
    真正的季度业绩 6-K 特征是：报告期=季度末 + 文件体积远大于杂项公告。
    同一报告期只留最大的一份，优先季度末报告期。"""
    by_period: dict[str, dict] = {}
    for r in matches:
        key = r["reportDate"] or r["filingDate"]
        if key not in by_period or (r.get("size") or 0) > (by_period[key].get("size") or 0):
            by_period[key] = r
    candidates = list(by_period.values())
    qend = [r for r in candidates if _is_quarter_end(r["reportDate"])]
    pool = qend if qend else candidates
    pool.sort(key=lambda r: r["reportDate"] or r["filingDate"], reverse=True)
    return pool[:count]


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
) -> tuple[bytes, int]:
    """下载区间内所有匹配财报，重命名后打成 zip，附 manifest.csv。"""
    ticker = ticker.strip().upper()
    async with _client(email) as client:
        cik, subs = await _submissions(client, ticker)
        picked = await _list_filings(client, subs, forms, dstart, dend)

        if not picked:
            raise EdgarError(404, "该时间范围内没有找到符合条件的财报文件")
        if len(picked) > MAX_FILES:
            raise EdgarError(
                400, f"匹配到 {len(picked)} 个文件，超过单次 {MAX_FILES} 个上限，请缩小时间范围"
            )
        return await _pack(client, cik, ticker, picked)


def _pending_earnings_8k(rows: list[dict], picked: list[dict]) -> dict | None:
    """业绩已公布(Item 2.02 的 8-K)、但对应 10-Q/10-K 还没交时,返回那份 8-K。

    业绩公布走 8-K(新闻稿在 EX-99 附件),10-Q 大科技隔 0-2 天、银行/中盘
    2-6 周后才交——这个窗口里"最新定期报告"整整落后一个季度且时效块不报警。
    判据:最新的 items 含 2.02 的 8-K,其 filingDate 晚于所有已选定期报告。"""
    if not picked:
        return None
    latest_periodic = max(r["filingDate"] for r in picked)
    earn = [r for r in rows
            if r["form"] == "8-K" and "2.02" in (r.get("items") or "")]
    if not earn:
        return None
    newest = max(earn, key=lambda r: r["filingDate"])
    return newest if newest["filingDate"] > latest_periodic else None


async def _8k_press_release(client: httpx.AsyncClient, cik: int, acc: str,
                            primary: str) -> str | None:
    """8-K 的业绩新闻稿附件:优先文件名含 99·1 的(EX-99.1),否则取最大的
    htm 附件(新闻稿远大于 8-K 封面);跳过 EX-99.2 投资者演示等。"""
    try:
        idx = await _get_json(client, INDEX_URL.format(cik=cik, acc=acc))
        items = idx.get("directory", {}).get("item", [])
    except Exception:
        return None
    cands = []
    for it in items:
        name = it.get("name", "")
        low = name.lower()
        if name == primary or "index" in low or not low.endswith((".htm", ".html")):
            continue
        cands.append((name, int(it.get("size") or 0)))
    if not cands:
        return None
    import re as _re
    ex991 = [c for c in cands if _re.search(r"99[._-]?1|ex99\b|exhibit99", c[0].lower())]
    pool = ex991 or cands
    return max(pool, key=lambda c: c[1])[0]


async def build_zip_latest(
    ticker: str, email: str, form_groups: list[tuple[str, ...]], count: int,
    include_pending_8k: bool = False,
) -> tuple[bytes, int]:
    """每组表单（季报组/年报组）各取最新 count 份，打包返回。

    按报告期倒序取，10-K/20-F、10-Q/6-K 同组互斥（美国公司只会有前者，
    外国发行人只会有后者），所以组内直接取最新即可。
    注意：6-K 里最新的一份未必是业绩公告（可能是新闻稿），智能过滤在路线图里。

    include_pending_8k=True（估值管道用）：若业绩 8-K 比最新定期报告新
    （PENDING_10Q 状态），把它的 EX-99.1 新闻稿一并打包——一旦 10-Q 提交,
    该状态自动消失,行为回到只打包定期报告。
    """
    ticker = ticker.strip().upper()
    async with _client(email) as client:
        cik, subs = await _submissions(client, ticker)
        rows = _rows(subs["filings"]["recent"])

        picked: list[dict] = []
        seen: set[str] = set()
        for group in form_groups:
            matches = [r for r in rows if r["form"] in group]
            six_k = [r for r in matches if r["form"] == "6-K"]
            if six_k and len(six_k) == len(matches):
                top = _pick_latest_6k(six_k, count)
            else:
                matches.sort(key=lambda r: r["reportDate"] or r["filingDate"], reverse=True)
                top = matches[:count]
            for row in top:
                if row["accessionNumber"] not in seen:
                    seen.add(row["accessionNumber"])
                    picked.append(row)

        if not picked:
            raise EdgarError(404, "没有找到符合条件的财报文件")
        if include_pending_8k and not os.environ.get("VALUATION_NO_8K"):
            pending = _pending_earnings_8k(rows, picked)
            if pending:
                picked.append(pending)
        picked.sort(key=lambda r: r["reportDate"] or r["filingDate"])
        return await _pack(client, cik, ticker, picked)


async def _6k_exhibits(client: httpx.AsyncClient, cik: int, acc: str, primary: str) -> list[str]:
    """6-K 的正文往往只是封面信，季度业绩在同一提交的 EX-99 附件里，
    从 index.json 把附件 htm 一并带上（跳过图片/XBRL 等资源文件）。"""
    try:
        idx = await _get_json(client, INDEX_URL.format(cik=cik, acc=acc))
        items = idx.get("directory", {}).get("item", [])
    except Exception:
        return []
    out = []
    for it in items:
        name = it.get("name", "")
        low = name.lower()
        if name == primary or "index" in low or not low.endswith((".htm", ".html")):
            continue
        out.append(name)
    return out[:MAX_EXHIBITS]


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
    text = html.unescape(re.sub(r"<[^>]+>", " ", content.decode("utf-8", "ignore")))
    text = re.sub(r"\s+", " ", text)
    return bool(_ANNUAL_REPORT_RE.search(text) and _INCORP_RE.search(text))


def _index_exhibits(index_html: str, ex_type: str) -> list[str]:
    """从提交索引页（-index.htm）的文档表里按 **Type 列**取附件文件名。

    EX-13 的文件名没有规律，不能按名字猜：IBM FY2025 叫 ibm-20251231_d2.htm，
    FY2019 叫 ibm-20191231xex13907c3.htm。Type 列才是 SEC 的权威分类。
    表格列序：Seq | Description | Document | Type | Size。"""
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", index_html, re.S | re.I):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)
        if len(cells) < 4:
            continue
        typ = re.sub(r"<[^>]+>", "", cells[3]).strip().upper()
        m = re.search(r'href="([^"]+)"', cells[2])
        if not m or not (typ == ex_type or typ.startswith(ex_type + ".")):
            continue
        # iXBRL 附件的链接形如 /ix?doc=/Archives/.../ibm-20251231_d2.htm
        name = m.group(1).rsplit("/", 1)[-1]
        if name.lower().endswith((".htm", ".html")) and name not in out:
            out.append(name)
    return out


async def _10k_ex13(client: httpx.AsyncClient, cik: int, acc: str,
                    acc_dashed: str) -> list[str]:
    """10-K 同一提交里的 EX-13 附件文件名；取不到索引页时返回空（不连累主文档）。"""
    try:
        resp = await client.get(INDEX_HTML_URL.format(cik=cik, acc=acc,
                                                      acc_dashed=acc_dashed))
        if resp.status_code != 200:
            return []
    except httpx.HTTPError:
        return []
    return _index_exhibits(resp.text, "EX-13")[:MAX_EX13]


async def _pack(
    client: httpx.AsyncClient, cik: int, ticker: str, picked: list[dict]
) -> tuple[bytes, int]:
    buf = io.BytesIO()
    manifest: list[dict] = []
    used: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for row in picked:
            acc = row["accessionNumber"].replace("-", "")

            if row["form"] == "8-K":
                # 业绩 8-K:封面正文无内容,只带 EX-99.1 新闻稿。
                # reportDate 用 8-K 的事件日(=公布日),天然触发估值层的
                # "出现新报告期"连续性失效——新财报就是新证据。
                ex = await _8k_press_release(client, cik, acc, row["primaryDocument"])
                if not ex:
                    continue
                ex_url = DOC_URL.format(cik=cik, acc=acc, doc=ex)
                await asyncio.sleep(REQUEST_GAP)
                ex_resp = await client.get(ex_url)
                if ex_resp.status_code != 200:
                    continue
                period = row["reportDate"] or row["filingDate"]
                ex_name = f"{ticker}_8-K_{period}_ex_{ex.rsplit('/', 1)[-1]}"
                if ex_name in used:
                    ex_name = f"{ticker}_8-K_{period}_{acc[-6:]}_ex_{ex.rsplit('/', 1)[-1]}"
                used.add(ex_name)
                zf.writestr(ex_name, ex_resp.content)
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

            await asyncio.sleep(REQUEST_GAP)
            resp = await client.get(url)
            resp.raise_for_status()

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

            # 10-K 把财报以引用方式并入年报（EX-13）时，主文档里没有报表和附注，
            # 把 EX-13 一并带上（与 6-K 带 EX-99 同理）；判据不成立时零额外请求
            if (row["form"].startswith("10-K") and row["primaryDocument"]
                    and _incorporates_annual_report(resp.content)):
                await asyncio.sleep(REQUEST_GAP)
                for ex in await _10k_ex13(client, cik, acc, row["accessionNumber"]):
                    ex_url = DOC_URL.format(cik=cik, acc=acc, doc=ex)
                    await asyncio.sleep(REQUEST_GAP)
                    ex_resp = await client.get(ex_url)
                    if ex_resp.status_code != 200:
                        continue
                    ex_name = f"{ticker}_{row['form'].replace('/', '')}_{period}_ex13_{ex}"
                    if ex_name in used:
                        continue
                    used.add(ex_name)
                    zf.writestr(ex_name, ex_resp.content)
                    manifest.append(
                        {
                            "file": ex_name,
                            "form": f"{row['form']} (exhibit 13, 年报正文：财务报表与附注)",
                            "reportDate": row["reportDate"],
                            "filingDate": row["filingDate"],
                            "accessionNumber": row["accessionNumber"],
                            "sourceUrl": ex_url,
                        }
                    )

            if row["form"] == "6-K" and row["primaryDocument"]:
                for ex in await _6k_exhibits(client, cik, acc, row["primaryDocument"]):
                    ex_url = DOC_URL.format(cik=cik, acc=acc, doc=ex)
                    await asyncio.sleep(REQUEST_GAP)
                    ex_resp = await client.get(ex_url)
                    if ex_resp.status_code != 200:
                        continue
                    ex_name = f"{ticker}_6-K_{period}_ex_{ex.rsplit('/', 1)[-1]}"
                    if ex_name in used:
                        # 不同提交的附件可能同名（如 ex99-1.htm），加 accession 后缀而不是丢弃
                        ex_name = f"{ticker}_6-K_{period}_{acc[-6:]}_ex_{ex.rsplit('/', 1)[-1]}"
                    if ex_name in used:
                        continue
                    used.add(ex_name)
                    zf.writestr(ex_name, ex_resp.content)
                    manifest.append(
                        {
                            "file": ex_name,
                            "form": "6-K (exhibit)",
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

    return buf.getvalue(), len(picked)
