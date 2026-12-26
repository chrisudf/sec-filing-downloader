# -*- coding: utf-8 -*-
"""13F 大佬动向：跟踪的那批管理人上一季对某只票做了什么（建仓 / 加 / 减 / 清）。

两半：
  * 批量（`python -m app.mobile.f13`，droplet 上每天跑一次）：逐家读 SEC 的 13F-HR，
    取「当前季」和「上一季」两份持仓，CUSIP 经 OpenFIGI 换成代码，按代码落成一份
    reports/f13/latest.json。申报不会变，按 accession 缓存在 jobs/f13/filings/，
    所以平常一天只有每家一个 submissions 请求。
  * 接口（GET /api/m/13f/{ticker}）：读那份文件，算这一只票的动作、家数和一句话结论。
    拆股在这里修：去 Yahoo 查两个季末之间的拆股，把上一季股数乘上拆股比例再比。

数据源只用 SEC（公有领域）和 OpenFIGI（免费的代码映射，不带行情）。ibkr-portfolio 的
13F 面板是爬 Dataroma 的；那边只给自己看，这里是多用户 app，不能转发别人网站的数据。
管理人名单（app/mobile/f13_managers.json）照 Dataroma 跟踪的那批人整理，另补了 5 家成长 / 科技向的
（Duquesne、Coatue、Altimeter、D1、Whale Rock），CIK 逐个在 EDGAR 核对过。

口径（app 上要一直说清楚）：
  * 13F 是季末持仓快照，不是交易流水；季内买了又卖的看不到。
  * 截止日是季末后 45 天，所以数据最新时也滞后一个半月。
  * 只有美股多头：没有空头、期权义务、债券。期权行（putCall）这里直接丢掉。
  * 「当前季」= 申报截止日已经过了的最近一季。截止日前少数提早申报的不算，免得一季里
    只有几家的数据就换季。截止日后才补报的，下次批量跑到时自动加进来。
  * 小变动（照样列出，不进家数和结论）：加减不到 5%，或者这个仓位两季都不到组合的 0.1%。
  * 当前季没交 13F-HR 的（交的是 13F-NT，或还没报）这季不算；上一季没有的也不算（没法比）。
  * 抢先看（early）：下一季已经结束、截止日还没到的那一个半月里，已经交了下一季的管理人
    单独列出来，拿他们的下一季和当前季比。不进上面的家数和结论（只有一部分人交了），
    截止日一过就换季，这批人自然并进主数据。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

import httpx
from lxml import etree

from app.core import edgar, heartbeat
from app.core.common import bounded_lock
from app.mobile import quotes as mobile_quotes
from valuation.us_holidays import federal_holidays

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
MANAGERS_FILE = Path(__file__).resolve().parent / "f13_managers.json"
OUT_DIR = ROOT / "reports" / "f13"
CACHE_DIR = ROOT / "jobs" / "f13"
OUT_FILE = "latest.json"

SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"
FIGI_URL = "https://api.openfigi.com/v3/mapping"
HR_FORMS = ("13F-HR", "13F-HR/A")

# OpenFIGI：不带 key 每分钟 25 次、每次 10 个；带 key（OPENFIGI_API_KEY，免费注册）每 6 秒 25 次、
# 每次 100 个。头一次跑要映射几千个 CUSIP，不带 key 约 20 分钟，之后只查新出现的
FIGI_BATCH, FIGI_GAP = 10, 2.5
FIGI_BATCH_KEYED, FIGI_GAP_KEYED = 100, 0.25
FIGI_MISS_RETRY_DAYS = 30       # 没查到的过一个月再试（新上市的票 OpenFIGI 会补）
# 查到的过三个月也重查一遍：公司会改代码，CUSIP 不变。每天只补查一小批，几千个不会挤在同一天
FIGI_HIT_TTL_DAYS = 90
FIGI_REFRESH_PER_RUN = 50

# 算进来的证券类型（OpenFIGI 的 securityType2）。ETF 在它那里叫 Mutual Fund，要留着（QQQ、SOXL）；
# 权证、优先股、可转债单位这类不是「持有这家公司股票」，不算
EQUITY_TYPES = {"Common Stock", "Depositary Receipt", "REIT", "Mutual Fund", "Partnership Shares"}
# 这么多家取数失败（SEC / 网络出错，不是没交）就不发布这一份，留着上一份
MAX_ERROR_SHARE = 0.1

MINOR_PCT = 5.0                 # 加减不到 5% 算小变动：照样列出，但不进家数、不进结论
TINY_WEIGHT = 0.1               # 两季都不到组合 0.1% 的仓位，怎么动都算小变动（几百股的试探仓）
TOP_N = 3


# --------------------------------------------------------------------------
# 季度和截止日
# --------------------------------------------------------------------------

def deadline(quarter_end: date) -> date:
    """这一季 13F 的截止日：季末后 45 天，碰上周末或联邦假日往后顺延。
    （2026Q2 = 8/14 周五；2025Q4 落在 2/14 周六、2/16 是总统日，顺延到 2/17。）"""
    due = quarter_end + timedelta(days=45)
    holidays = federal_holidays(due.year)
    while due.weekday() >= 5 or due in holidays:
        due += timedelta(days=1)
    return due


def quarter_end_before(d: date) -> date:
    """严格早于 d 的最近一个季末。"""
    for y in (d.year, d.year - 1):
        for m, day in ((12, 31), (9, 30), (6, 30), (3, 31)):
            q = date(y, m, day)
            if q < d:
                return q
    raise AssertionError(d)


def next_quarter_end(q: date) -> date:
    y, m = (q.year + 1, 3) if q.month == 12 else (q.year, q.month + 3)
    return date(y, m, 30 if m in (6, 9) else 31)


def early_period(cur: date, today: date) -> date | None:
    """当前季之后那一季，如果已经结束（截止日还没到，否则它就是当前季了）；否则 None。"""
    q = next_quarter_end(cur)
    return q if q < today else None


def periods(today: date) -> tuple[date, date]:
    """(当前季, 上一季)：当前季 = 截止日已经过去的最近一季。截止日当天不换：大家都在那天
    晚上才交，当天换季会有一天只剩一小半管理人。"""
    q = quarter_end_before(today)
    while deadline(q) >= today:
        q = quarter_end_before(q)
    return q, quarter_end_before(q)


# --------------------------------------------------------------------------
# 解析一份 13F
# --------------------------------------------------------------------------

_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True, recover=False)


def _local(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _child(el, *path: str):
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if _local(c) == name), None)
    return el


def _text(el, *path: str) -> str:
    el = _child(el, *path)
    return (el.text or "").strip() if el is not None else ""


def _num(s: str) -> float:
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return 0.0


def parse_infotable(content: bytes) -> dict[str, list[float]]:
    """信息表 -> {CUSIP: [股数, 市值美元]}。只要普通股数（SH），期权行和债券（PRN）丢掉；
    同一 CUSIP 分好几行（不同投资决定权 / 合并申报的其他管理人）的加起来。"""
    root = etree.fromstring(content, _PARSER)
    out: dict[str, list[float]] = {}
    for it in root.iter():
        if _local(it) != "infoTable":
            continue
        if _text(it, "putCall"):
            continue
        if _text(it, "shrsOrPrnAmt", "sshPrnamtType").upper() != "SH":
            continue
        cusip = _text(it, "cusip").upper()
        if len(cusip) != 9:
            continue
        row = out.setdefault(cusip, [0.0, 0.0])
        row[0] += _num(_text(it, "shrsOrPrnAmt", "sshPrnamt"))
        row[1] += _num(_text(it, "value"))
    return out


def amendment_type(primary_doc: bytes) -> str | None:
    """封面上的修订类型：RESTATEMENT（整份替换）/ NEW HOLDINGS（补几行）/ None（原件）。"""
    root = etree.fromstring(primary_doc, _PARSER)
    for el in root.iter():
        if _local(el) == "amendmentType":
            return (el.text or "").strip().upper() or None
    return None


FULL_RESTATE_SHARE = 0.8  # NEW HOLDINGS 修订里出现了原有行的这么多，当整份重报


def combine(filings: list[dict]) -> dict[str, list[float]] | None:
    """同一季的几份申报（按申报日排好）拼成一份持仓：原件打底，RESTATEMENT 整份替换，
    NEW HOLDINGS 补上原来没有的行。没有信息表的修订（只改封面）不动持仓。

    不少家把整份重报标成 NEW HOLDINGS（First Eagle、Check Capital 2026 Q2 都是），照字面相加
    组合市值直接翻倍。所以：修订里出现了原有行的八成以上，当整份重报（整体替换，重报里
    没有的旧行就是清掉了）；否则原有的 CUSIP 用修订的数覆盖、新的补上，都不相加。"""
    held: dict[str, list[float]] | None = None
    for f in filings:
        rows = f.get("rows")
        if rows is None:
            continue
        kind = f.get("kind")
        if (held is None or kind != "NEW HOLDINGS"
                or len(held.keys() & rows.keys()) >= FULL_RESTATE_SHARE * len(held)):
            held = {c: list(v) for c, v in rows.items()}
        else:
            for c, v in rows.items():
                held[c] = list(v)
    return held


# --------------------------------------------------------------------------
# 批量：取数
# --------------------------------------------------------------------------

class _Sec:
    """SEC 请求：串行（间隔由 edgar._client 管），出错就抛。"""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def get(self, url: str) -> httpx.Response:
        r = await self.client.get(url)
        r.raise_for_status()
        return r


async def _filing(sec: _Sec, cik: int, acc: str, form: str, cache: Path) -> dict:
    """一份申报解析后的样子，按 accession 缓存（申报发出后不会变）。"""
    f = cache / f"{acc}.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    base = ARCHIVE.format(cik=cik, acc=acc.replace("-", ""))
    index = (await sec.get(base + "index.json")).json()
    names = [x["name"] for x in index["directory"]["item"]]
    kind = None
    if form.endswith("/A") and "primary_doc.xml" in names:
        kind = amendment_type((await sec.get(base + "primary_doc.xml")).content)
    rows = None
    for name in names:
        if not name.lower().endswith(".xml") or name == "primary_doc.xml":
            continue
        content = (await sec.get(base + name)).content
        if b"informationTable" in content[:2000]:
            rows = parse_infotable(content)
            break
    out = {"acc": acc, "form": form, "kind": kind, "rows": rows}
    cache.mkdir(parents=True, exist_ok=True)
    _write(f, out)
    return out


async def manager_holdings(sec: _Sec, cik: int, cur: date, prev: date, cache: Path, *,
                           early: date | None = None, today: date | None = None) -> dict:
    """一家管理人几季的持仓：{"cur", "prev", "early": {...} | None, "filed", "early_filed": 申报日}。
    today 给了就只认那天及以前交的（按某天回放时用；平常不会有将来的申报）。"""
    subs = (await sec.get(SUBMISSIONS.format(cik=cik))).json()
    rec = subs["filings"]["recent"]
    want = {("cur", cur), ("prev", prev)} | ({("early", early)} if early else set())
    reports = {q.isoformat() for _, q in want}
    by_period: dict[str, list[tuple[str, str, str]]] = {}
    for form, acc, filed, report in zip(rec["form"], rec["accessionNumber"],
                                        rec["filingDate"], rec["reportDate"]):
        if form in HR_FORMS and report in reports and (today is None or filed <= today.isoformat()):
            by_period.setdefault(report, []).append((filed, acc, form))
    out: dict = {"cur": None, "prev": None, "early": None, "filed": None, "early_filed": None}
    for key, q in sorted(want, key=lambda x: x[1]):
        # 按申报日排，同一天的原件排在修订前面
        lst = sorted(by_period.get(q.isoformat(), []), key=lambda x: (x[0], x[2] != "13F-HR", x[1]))
        if not lst:
            continue
        try:
            filings = [await _filing(sec, cik, acc, form, cache) for _, acc, form in lst]
            out[key] = combine(filings)
        except Exception:
            if key != "early":
                raise
            # 抢先看取不到只少这一家的抢先看，不能连累主表：当没交处理
            log.warning("13F：CIK %s 的 %s 抢先看申报取数失败，跳过", cik, q, exc_info=True)
            continue
        if key in ("cur", "early"):
            out["filed" if key == "cur" else "early_filed"] = lst[0][0]
    return out


def figi_ticker(item: dict) -> tuple[str | None, str | None]:
    """OpenFIGI 一条结果 -> (代码, 类型)。只认美国综合代码（请求里已经限定 exchCode=US）；
    分级股的斜杠换成连字符（BRK/B -> BRK-B，和 Yahoo、SEC 代码表一致）。"""
    for d in item.get("data") or []:
        t = (d.get("ticker") or "").strip().upper().replace("/", "-")
        if t and " " not in t:
            return t, d.get("securityType2") or d.get("securityType")
    return None, None


async def map_cusips(cusips: set[str], cache_file: Path, *, post=None, sleep=asyncio.sleep,
                     now: float | None = None) -> dict[str, str]:
    """CUSIP -> 代码。结果（连同没查到的）存盘，下次只查新的，外加一小批查过很久的；
    每批写一次，中途断了能接着跑。重查没结果或查不成，先用旧的。
    post(client, jobs) 可替换，测试用；回 OpenFIGI 的结果列表，429 时回 None。"""
    now = now or time.time()
    cache: dict = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.exists() else {}
    stale = now - FIGI_MISS_RETRY_DAYS * 86400
    todo = sorted(c for c in cusips
                  if c not in cache or (cache[c].get("t") is None and cache[c].get("ts", 0) < stale))
    old = now - FIGI_HIT_TTL_DAYS * 86400
    again = sorted((c for c in cusips if c in cache and cache[c].get("t")
                    and cache[c].get("ts", 0) < old),
                   key=lambda c: (cache[c].get("ts", 0), c))[:FIGI_REFRESH_PER_RUN]
    key = os.environ.get("OPENFIGI_API_KEY", "").strip()
    size, gap = (FIGI_BATCH_KEYED, FIGI_GAP_KEYED) if key else (FIGI_BATCH, FIGI_GAP)
    headers = {"Content-Type": "application/json", **({"X-OPENFIGI-APIKEY": key} if key else {})}

    async def _post(client, jobs):
        r = await client.post(FIGI_URL, json=jobs, headers=headers)
        if r.status_code == 429:
            return None
        r.raise_for_status()
        return r.json()

    post = post or _post
    if todo:
        log.info("OpenFIGI: %d 个新 CUSIP", len(todo))
    async with httpx.AsyncClient(timeout=30.0) as client:
        async def look_up(batch: list[str]) -> None:
            for i in range(0, len(batch), size):
                chunk = batch[i:i + size]
                jobs = [{"idType": "ID_CUSIP", "idValue": c, "exchCode": "US"} for c in chunk]
                for _attempt in range(4):
                    res = await post(client, jobs)
                    if res is not None:
                        break
                    await sleep(60)              # 限流：等一分钟再试
                else:
                    raise RuntimeError("OpenFIGI 一直限流")
                for c, item in zip(chunk, res):
                    t, typ = figi_ticker(item)
                    was = cache.get(c) or {}
                    if t is None and was.get("t"):
                        t, typ = was["t"], was.get("type")
                    elif was.get("t") and was["t"] != t:
                        log.info("13F：CUSIP %s 的代码从 %s 改成 %s", c, was["t"], t)
                    cache[c] = {"t": t, "type": typ, "ts": now}
                _write(cache_file, cache)
                if i + size < len(batch):
                    await sleep(gap)

        await look_up(todo)
        if again:
            if todo:
                await sleep(gap)
            try:
                await look_up(again)
            except Exception as e:  # noqa: BLE001 —— 手上有旧代码可用，补查不成不耽误出数据
                log.warning("13F：补查旧 CUSIP 没查成，先用旧代码：%s: %s", type(e).__name__, e)
    return {c: cache[c]["t"] for c in cusips
            if c in cache and cache[c].get("t") and cache[c].get("type") in EQUITY_TYPES}


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def load_managers(path: Path | None = None) -> list[dict]:
    return json.loads((path or MANAGERS_FILE).read_text(encoding="utf-8"))


def _merge(old: dict, new: dict, tickers: dict[str, str]) -> dict[str, list[float]]:
    """两季持仓按代码合成 {代码: [旧股数, 新股数, 旧市值, 新市值]}（同一代码的几个 CUSIP 相加）。"""
    merged: dict[str, list[float]] = {}
    for slot, held in ((0, old), (1, new)):
        for cusip, (sh, val) in held.items():
            t = tickers.get(cusip)
            if not t:
                continue
            row = merged.setdefault(t, [0.0, 0.0, 0.0, 0.0])
            row[slot] += sh
            row[slot + 2] += val
    return {t: r for t, r in merged.items() if r[0] > 0 or r[1] > 0}


def _total(held: dict | None) -> float:
    return sum(v[1] for v in (held or {}).values())


def build(managers: list[dict], holdings: list[dict], tickers: dict[str, str],
          cur: date, prev: date, today: date, early: date | None = None) -> dict:
    """各家持仓 + CUSIP 映射 -> 按代码的数据文件。
    行 = [管理人序号, 上季股数, 本季股数, 上季市值, 本季市值]；同一代码的几个 CUSIP 合并。
    early（下一季已结束、截止日未到）：已交的人另放在 "early" 里，行 = [序号, 本季股数, 下季股数, …]。"""
    mgrs, by_ticker = [], {}
    for i, (m, h) in enumerate(zip(managers, holdings)):
        status = ("error" if h.get("error")
                  else "ok" if h.get("cur") is not None and h.get("prev") is not None
                  else "no_prev" if h.get("cur") is not None else "not_filed")
        mgrs.append({"id": m["id"], "name": m["name"], "firm": m["firm"], "status": status,
                     "filed": h.get("filed"), "total": [_total(h.get("prev")), _total(h.get("cur"))]})
        if status != "ok":
            continue
        for t, (psh, csh, pval, cval) in _merge(h["prev"], h["cur"], tickers).items():
            by_ticker.setdefault(t, []).append([i, psh, csh, pval, cval])
    out = {"source": "SEC Form 13F-HR", "period": cur.isoformat(), "prev_period": prev.isoformat(),
           "next_deadline": deadline(next_quarter_end(cur)).isoformat(),
           "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "built_for": today.isoformat(), "managers": mgrs, "tickers": by_ticker, "early": None}
    if early:
        # 只算当前季也交了的（拿下一季和它比）；取数出错的不算
        e_mgrs, e_ticker = [], {}
        for i, h in enumerate(holdings):
            if h.get("error") or h.get("early") is None or h.get("cur") is None:
                continue
            e_mgrs.append([i, h.get("early_filed"), _total(h["cur"]), _total(h["early"])])
            for t, (csh, esh, cval, eval_) in _merge(h["cur"], h["early"], tickers).items():
                e_ticker.setdefault(t, []).append([i, csh, esh, cval, eval_])
        out["early"] = {"period": early.isoformat(), "deadline": deadline(early).isoformat(),
                        "managers": e_mgrs, "tickers": e_ticker}
    return out


async def refresh(today: date | None = None, *, out_dir: Path | None = None,
                  cache_dir: Path | None = None, managers: list[dict] | None = None) -> dict:
    today = today or date.today()
    out_dir, cache_dir = out_dir or OUT_DIR, cache_dir or CACHE_DIR
    managers = managers or load_managers()
    cur, prev = periods(today)
    early = early_period(cur, today)
    log.info("13F：当前季 %s，上一季 %s，抢先看 %s，%d 家", cur, prev, early, len(managers))
    holdings = []
    async with edgar._client(edgar.contact_email()) as client:
        sec = _Sec(client)
        for m in managers:
            try:
                holdings.append(await manager_holdings(sec, int(m["cik"]), cur, prev,
                                                       cache_dir / "filings", early=early, today=today))
            except (httpx.HTTPError, etree.XMLSyntaxError, KeyError, ValueError) as e:
                # 记成 error，不是 not_filed：取数失败不等于这家没交
                log.warning("13F %s (%s) 取数失败：%s", m["id"], m["cik"], e)
                holdings.append({"cur": None, "prev": None, "filed": None, "error": str(e)})
    errors = [m["id"] for m, h in zip(managers, holdings) if h.get("error")]
    if len(errors) > MAX_ERROR_SHARE * len(managers):
        # 多半是 SEC 或网络在出问题：发出去的会是一份缺一大块的数据，宁可留着上一份
        raise RuntimeError(f"13F：{len(errors)}/{len(managers)} 家取数失败，不发布，保留上一份："
                           + ", ".join(errors))
    cusips = {c for h in holdings for k in ("cur", "prev", "early") for c in (h.get(k) or {})}
    tickers = await map_cusips(cusips, cache_dir / "cusip_map.json")
    data = build(managers, holdings, tickers, cur, prev, today, early)
    _write(out_dir / OUT_FILE, data)
    ok = sum(1 for m in data["managers"] if m["status"] == "ok")
    log.info("13F：%d/%d 家可比，%d 只代码；抢先看已交 %d 家", ok, len(managers), len(data["tickers"]),
             len(data["early"]["managers"]) if data["early"] else 0)
    return data


# --------------------------------------------------------------------------
# 接口：一只票
# --------------------------------------------------------------------------

_data_cache: dict = {"mtime": None, "data": None}
_splits: dict[tuple[str, str], float] = {}
_split_locks: dict = {}
MAX_SPLITS = 2000


def reset() -> None:
    _data_cache.update(mtime=None, data=None)
    _splits.clear()
    _split_locks.clear()


def load(out_dir: Path | None = None) -> dict | None:
    f = (out_dir or OUT_DIR) / OUT_FILE
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return None
    if _data_cache["mtime"] != mtime:
        _data_cache.update(mtime=mtime, data=json.loads(f.read_text(encoding="utf-8")))
    return _data_cache["data"]


def _ts(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _is_split(ratio: Fraction) -> bool:
    """Yahoo 把分拆上市也记在 splits 里（GE 2024 年 1253:1000），那只是调股价用的系数，股东手里的
    股数没有变。真的拆股、合股、送股约分后是小整数比（10:1、1:200、3:2、21:20）。"""
    a, b = ratio.numerator, ratio.denominator
    return a == 1 or b == 1 or max(a, b) <= 100


def parse_splits(payload: dict | None) -> float | None:
    """Yahoo 图表接口的 events.splits -> 这段时间的累计拆股比例（2:1 拆 = 2.0，1:10 合 = 0.1）。"""
    try:
        result = payload["chart"]["result"][0]
    except (KeyError, IndexError, TypeError):
        return None
    factor = 1.0
    for s in ((result.get("events") or {}).get("splits") or {}).values():
        try:
            num, den = Fraction(str(s["numerator"])), Fraction(str(s["denominator"]))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
        if num > 0 and den > 0 and _is_split(num / den):
            factor *= float(num / den)
    return factor


async def split_factor(ticker: str, prev: date, cur: date, fetch=None) -> float | None:
    """两个季末之间（不含上一季末当天）的拆股比例。查不到回 None，不缓存，下次再试。"""
    key = (ticker, cur.isoformat())
    if key in _splits:
        return _splits[key]

    async def _fetch():
        params = {"period1": str(_ts(prev + timedelta(days=1))),
                  "period2": str(_ts(cur + timedelta(days=1))),
                  "interval": "1d", "events": "split"}
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            return await mobile_quotes._get_json(client, ticker, params)

    # 同一只票同时来几个请求时只问一次 Yahoo：后到的在锁里再查一次缓存
    async with bounded_lock(_split_locks, key):
        if key in _splits:
            return _splits[key]
        factor = parse_splits(await (fetch or _fetch)())
        if factor is not None:
            if len(_splits) >= MAX_SPLITS:
                _splits.clear()
            _splits[key] = factor
    return factor


def _pct(old: float, new: float) -> float:
    return round((new / old - 1) * 100, 2)


def summary_text(buy: int, sell: int) -> str:
    if buy == 0 and sell == 0:
        return "跟踪的管理人这季没有明显加减"
    if sell == 0:
        return f"{buy} 家增持，没有减持的"
    if buy == 0:
        return f"{sell} 家减持，没有增持的"
    hi, lo = max(buy, sell), min(buy, sell)
    if hi / lo <= 1.25:
        return f"增持和减持的家数差不多（{buy} 比 {sell}）"
    word = ("减持", "增持") if sell > buy else ("增持", "减持")
    return f"{word[0]}的家数是{word[1]}的 {hi / lo:.1f} 倍"


def _actions(rows: list, mgrs: list[dict], totals: dict[int, tuple[float, float]],
             factor: float | None) -> tuple[list[dict], dict[str, int]]:
    """行 [序号, 旧股数, 新股数, 旧市值, 新市值] -> (排好序的动作, 各动作家数)。
    totals[序号] = (旧组合市值, 新组合市值)；factor = 两季之间的拆股比例（None 当 1 算）。"""
    k = factor or 1.0
    px_now = [r[4] / r[2] for r in rows if r[2] > 0 and r[4] > 0]
    px_prev = [r[3] / (r[1] * k) for r in rows if r[1] > 0 and r[3] > 0]
    px = statistics.median(px_now) if px_now else statistics.median(px_prev) if px_prev else 0.0

    actions, counts = [], {"new": 0, "add": 0, "reduce": 0, "sold": 0, "hold": 0, "minor": 0}
    for i, psh, csh, pval, cval in rows:
        m = mgrs[i]
        psh_adj = psh * k
        if psh_adj <= 0:
            action, pct = "new", None
        elif csh <= 0:
            action, pct = "sold", -100.0
        else:
            pct = _pct(psh_adj, csh)
            action = "add" if pct > 0 else "reduce" if pct < 0 else "hold"
        prev_tot, cur_tot = totals[i]
        w_prev = pval / prev_tot * 100 if prev_tot else 0.0
        w_cur = cval / cur_tot * 100 if cur_tot else 0.0
        minor = action != "hold" and (
            (action in ("add", "reduce") and abs(pct) < MINOR_PCT) or max(w_prev, w_cur) < TINY_WEIGHT)
        counts["minor" if minor else action] += 1
        weight = (w_cur if cur_tot else None) if csh > 0 else (w_prev if prev_tot else None)
        # 这笔动作占组合多少：股数变化 × 本季价 ÷ 本季组合市值，排序用（谁动得最大）
        impact = abs(csh - psh_adj) * px / cur_tot * 100 if cur_tot else 0.0
        actions.append({"manager": m["name"], "firm": m["firm"], "action": action, "pct": pct,
                        "minor": minor, "weight": round(weight, 2) if weight is not None else None,
                        "impact": round(impact, 3), "shares": round(csh)})
    rank = {"new": 0, "sold": 0, "add": 1, "reduce": 1, "hold": 3}
    actions.sort(key=lambda a: (a["minor"] or a["action"] == "hold", -a["impact"],
                                rank[a["action"]], a["manager"]))
    return actions, counts


def _buy_sell(counts: dict[str, int]) -> tuple[int, int]:
    return counts["new"] + counts["add"], counts["reduce"] + counts["sold"]


def _rows(table: dict, ticker: str) -> list:
    return table.get(ticker) or table.get(ticker.replace(".", "-")) or []


def early_view(data: dict, ticker: str, factor: float | None) -> dict | None:
    """抢先看：已交下一季的人对这只票做了什么（和他们自己的当前季比）。不在申报期里回 None。"""
    early = data.get("early")
    if not early:
        return None
    mgrs = data["managers"]
    totals = {i: (cur_tot, e_tot) for i, _, cur_tot, e_tot in early["managers"]}
    rows = _rows(early["tickers"], ticker)
    actions, counts = _actions(rows, mgrs, totals, factor)
    buy, sell = _buy_sell(counts)
    return {
        "period": early["period"], "deadline": early["deadline"],
        "filed": len(early["managers"]),
        "holders": sum(1 for r in rows if r[2] > 0),
        "counts": counts,
        "summary": (summary_text(buy, sell) if rows
                    else f"已交的 {len(early['managers'])} 家这季和上季都没有持有"),
        "split": {"factor": factor, "checked": factor is not None},
        "top": [a for a in actions if not a["minor"] and a["action"] != "hold"][:TOP_N],
        "actions": actions,
    }


def view(data: dict, ticker: str, factor: float | None, early_factor: float | None = 1.0) -> dict:
    """一只票的 13F 卡片。factor = 两季之间的拆股比例（None = 没查到，当 1 算并标出来）；
    early_factor = 当前季末到下一季末的拆股比例（抢先看用）。"""
    mgrs = data["managers"]
    reported = sum(1 for m in mgrs if m["status"] == "ok")
    rows = _rows(data["tickers"], ticker)
    actions, counts = _actions(rows, mgrs, {i: tuple(m["total"]) for i, m in enumerate(mgrs)}, factor)
    buy, sell = _buy_sell(counts)
    return {
        "ticker": ticker,
        "period": data["period"], "prev_period": data["prev_period"],
        "next_deadline": data["next_deadline"], "generated_at": data.get("generated_at"),
        "tracked": len(mgrs), "reported": reported,
        "holders": sum(1 for r in rows if r[2] > 0),
        "counts": counts,
        "summary": summary_text(buy, sell) if rows else f"跟踪的 {reported} 家这季和上季都没有持有",
        "split": {"factor": factor, "checked": factor is not None},
        "top": [a for a in actions if not a["minor"] and a["action"] != "hold"][:TOP_N],
        "actions": actions,
        "early": early_view(data, ticker, early_factor),
    }


async def ticker_view(ticker: str, out_dir: Path | None = None, fetch_splits=None) -> dict | None:
    data = load(out_dir)
    if data is None:
        return None
    t = ticker.replace(".", "-")
    cur = date.fromisoformat(data["period"])
    factor = early_factor = 1.0
    if data["tickers"].get(t):
        factor = await split_factor(t, date.fromisoformat(data["prev_period"]), cur, fetch=fetch_splits)
    early = data.get("early")
    if early and early["tickers"].get(t):
        early_factor = await split_factor(t, cur, date.fromisoformat(early["period"]), fetch=fetch_splits)
    return view(data, t, factor, early_factor)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="刷新 13F 大佬动向数据（reports/f13/latest.json）")
    ap.add_argument("--today", type=date.fromisoformat, help="按这天算当前季（测试用）")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)     # 不然每个请求一行
    asyncio.run(refresh(args.today))
    heartbeat.ping("F13_HEARTBEAT_URL")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
