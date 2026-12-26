# -*- coding: utf-8 -*-
"""SPY / QQQ 的 PE：用成分股自下而上合成（SEC 没有 ETF 的 EPS，Yahoo 也不给 ETF 的一致预期）。

用法:
  python valuation/etf_pe.py [SPY,QQQ]        # 打印合成结果（不写文件）
  python valuation/etf_pe.py --write          # 算全部、写 reports/pe_rank/etf_pe.json

每日 pe_rank.py 跑完主表和额外的票之后调 run()（排在最后：600 只成分股的请求不拖主表）。
结果是和个股同一形状的行；读表的地方（/api/pe_rank、手机接口）用 overlay() 叠到 ETF 那几行上，
pe_rank 自己的主表文件不变。

口径（2026-12-04 原型与 FactSet Earnings Insight 11/20 对照：S&P 500 日历 2026 / 2027
自下而上 EPS 366.76 / 428.14，合成 362.9 / 422.9，差 1–2%）:
  持仓 —— SPY：SSGA 每日持仓 xlsx 的 Shares Held；QQQ：Invesco 持仓接口的 units（含 ADR）。
    两边都是 T−1（当天下载到的是前一交易日收盘的持仓）。QQQ 的 Invesco 接口不通时改用 Global X QYLD
    的每日完整持仓（同一指数，见 SOURCES 上的对照）。用股数不用权重：权重按持仓日价格算，
    股数 × 今天的价格才和今天的 EPS 同一天；股数只在调仓 / 申赎时变，晚一两天几乎无影响。
    纳斯达克 100 是修正市值加权，不能按市值自己估权重（AAPL 会估成 13.5%，实际 8.6%）。
    下载失败沿用上一次成功的（reports/pe_rank/etf_holdings_<ETF>.json），再没有就用仓库里的种子
    （valuation/etf_seed/；Invesco 接口会间歇回 406），行里标出持仓日期。
    持仓文件里的权重只有一个用处：成分股没取到数时，估它占多少市值（gone_share）。少了 NVDA 却照样
    写「覆盖市值 100%」，合成 PE 会差几个点还看不出来。覆盖不到 MIN_COVER 就不出数，沿用上一份。
  取数 —— 约 520 只成分股，被限流时退避重试；连着 BRAKE_FAILS 次都失败、或整批超过 FETCH_BUDGET 秒就停手
    （Brake）：一直限流时每只睡 200 秒，全跑完要九个多小时。
  PE = Σ 股数×价格 ÷ Σ 股数×EPS（总市值 ÷ 总盈利，FactSet 算指数 PE 的做法；亏损股照算进分母）。
    ETF 每股 EPS = ETF 价格 ÷ PE。
  日历年 —— 各家财年按截止月 m 折算：CY_Y = m/12 × FY(Y) + (1 − m/12) × FY(Y+1)，
    FY(E) = 在 E 年 m 月结束的财年；用 Yahoo 的 0y / +1y 预期（均值、最低、最高）。
    缺的那一年：已报完的上一财年用 Yahoo TTM（GAAP）顶，再下一年按下财年增速外推（增速夹在
    ±EXTRAP_CAP），用到近似的权重记在 approx_w。所以「本财年」那列（较近的日历年）偏粗，以下一年为准。
    两列取哪两个日历年：12 月结账的成分股（按市值）多数的 0y 落在哪年，就是那年和下一年——
    和个股的「本财年 / 下财年」同步滚动。每年 2 月年报季刚滚动的几周反过来：还没出年报的公司只有
    前两年的预期，更远那年整个是外推的，偏粗的是下一年那列。哪列的近似占比超过 APPROX_NOTE 就在脚注写明。
  区间 —— 每只成分股分别取分析师最低 / 最高预期再合成：等于假设所有公司同时最差 / 最好，偏宽。
  TTM PE —— Yahoo trailingEps（GAAP），剔除 TTM 亏损的成分股（含亏损时 MSTR 这类按市值计价的
    巨亏会把 QQQ 拉到 29，剔掉后和 Yahoo 的 ETF trailingPE 接近）。没给 TTM 的不算亏损：
    占市值超过 1 − MIN_COVER 就不出 TTM PE。没有历史 EPS，不给分位。
  币种 —— 预期按 earningsEstimate.earningsCurrency（ASML / CCEP / FER 欧元、PDD 人民币）按当日汇率换美元；
    判不了的成分股不计入。TTM（trailingEps）是报价币种美元，不换。
  同一家公司的多类股（GOOG / GOOGL）用分析师多的那类的预期（GOOG 的 0y 只有 6 位，差 50%）。
"""
from __future__ import annotations

import io
import json
import math
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "reports" / "pe_rank"
UA = {"User-Agent": "Mozilla/5.0"}
ET = ZoneInfo("America/New_York")

# 每只 ETF 按顺序试这些来源，第一个拿到的算数（来源名会写进行里和脚注）。
# QQQ 的 Invesco 接口 2026-12-04 起一直回 406（本机和 droplet 都是，不是 IP 的事），后面接 Global X
# QYLD 的每日完整持仓：QYLD 买的就是纳斯达克 100 整篮（再卖指数看涨），12/02–12/03 对照两边股数
# 合成的 CY2027 PE 18.237 vs 18.228、TTM 26.328 vs 26.326；小权重股的股数比例差 2–4%（申赎零股取整）。
GLOBALX = "https://assets.globalxetfs.com/funds/holdings/{fund}_full-holdings_{ymd}.csv"
SOURCES = {
    "SPY": [("ssga", "SSGA SPY", "https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/"
                                "etfs/us/holdings-daily-us-en-spy.xlsx")],
    "QQQ": [("invesco", "Invesco QQQ", "https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/QQQ/"
                                       "holdings/fund?idType=ticker&productType=ETF"),
            ("globalx", "Global X QYLD（同一指数）", "qyld")],
}
SUPPORTED = frozenset(SOURCES)
INDEX_NAME = {"SPY": "S&P 500", "QQQ": "纳斯达克 100"}
SHARE_CLASSES = (("GOOG", "GOOGL"), ("FOX", "FOXA"), ("NWS", "NWSA"))   # 前者用后者的预期
WORKERS = 3
MIN_COVER = 0.95        # 覆盖不到这个比例（按市值）就不出数：多半是 Yahoo 那天大面积取不到
EXTRAP_CAP = 0.30       # 外推第三年时增速的上下限，见 extrapolate()
APPROX_NOTE = 0.20      # 某一列有超过这个比例的市值用了近似就写脚注


# --------------------------------------------------------------------------
# 持仓（纯函数解析 + 联网下载 + 失败沿用上一份）
# --------------------------------------------------------------------------

def _sym(t) -> str | None:
    t = str(t or "").strip().upper().replace(".", "-").replace("/", "-")
    return t if t and t[0].isalpha() and len(t) <= 6 and all(c.isalnum() or c == "-" for c in t) else None


def _held(asof, items) -> dict:
    """[(代码, 股数, 权重或 None)] -> {"asof", "units": {代码: 股数}, "w": {代码: 占比}}。
    占比按收下的这些股票归一（文件里还有现金、期权）；有一只没给权重就整个不给。"""
    units, w = {}, {}
    for t, n, x in items:
        units[t] = units.get(t, 0) + float(n)
        w[t] = None if x is None or w.get(t, 0) is None else w.get(t, 0) + float(x)
    total = sum(x or 0 for x in w.values())
    ok = total > 0 and all(x is not None and x >= 0 for x in w.values())
    return {"asof": asof, "units": units, **({"w": {t: x / total for t, x in w.items()}} if ok else {})}


def parse_ssga(content: bytes) -> dict:
    """SSGA 持仓 xlsx -> {"asof": "YYYY-MM-DD"|None, "units": {代码: 股数}, "w": {代码: 占比}}。
    现金和怪代码丢掉。"""
    import openpyxl
    ws = openpyxl.load_workbook(io.BytesIO(content), read_only=True).active
    items, asof, started = [], None, False
    for r in ws.iter_rows(values_only=True):
        if r and r[0] == "Holdings:" and isinstance(r[1], str) and "As of" in r[1]:
            try:
                asof = datetime.strptime(r[1].split("As of", 1)[1].strip(), "%d-%b-%Y").date().isoformat()
            except ValueError:
                pass
        if r and r[0] == "Name":
            started = True
            continue
        if not started or not r or len(r) < 7:
            continue
        t, n = _sym(r[1]), r[6]
        if t and isinstance(n, (int, float)) and n > 0:
            items.append((t, n, _num(r[4])))
    return _held(asof, items)


def parse_invesco(content: bytes) -> dict:
    """Invesco 持仓 JSON -> 同上。只要普通股和 ADR（期货、现金不要）。"""
    d = json.loads(content)
    items = []
    for h in d.get("holdings") or []:
        kind = h.get("securityTypeName") or ""
        if h.get("securityTypeCode") != "COM" and "Depository" not in kind:
            continue
        t, n = _sym(h.get("ticker")), h.get("units")
        if t and isinstance(n, (int, float)) and n > 0:
            items.append((t, n, _num(h.get("percentageOfTotalNetAssets"))))
    return _held(d.get("effectiveDate"), items)


def parse_globalx(content: bytes) -> dict:
    """Global X 完整持仓 CSV -> 同上。第 2 行是「Fund Holdings Data as of MM/DD/YYYY」；
    卖出的指数看涨期权、现金、应收应付没有代码，自然被丢掉。"""
    import csv
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
    asof, items, started = None, [], False
    for r in rows:
        if r and "as of" in r[0]:
            try:
                asof = datetime.strptime(r[0].rsplit("as of", 1)[1].strip(), "%m/%d/%Y").date().isoformat()
            except ValueError:
                pass
        if r and len(r) > 1 and r[1] == "Ticker":
            i_t, i_n, started = r.index("Ticker"), r.index("Shares Held"), True
            i_w = next((i for i, c in enumerate(r) if "Net Assets" in c), None)
            continue
        if not started or len(r) <= max(i_t, i_n):
            continue
        t = _sym(r[i_t])
        try:
            n = float(r[i_n].replace(",", ""))
        except ValueError:
            continue
        if t and n > 0:
            items.append((t, n, None if i_w is None else _num(r[i_w])))
    return _held(asof, items)


PARSERS = {"ssga": parse_ssga, "invesco": parse_invesco, "globalx": parse_globalx}
GLOBALX_LOOKBACK = 7     # 文件名带日期，没有那天的回 404：从今天（纽约）往回找最近一份


def _get_globalx(fund: str, get, today=None, check=None):
    """返回最近一份能用的文件：每天的文件都先过 check（解析 + 只数）再收，坏文件接着往前找。"""
    from datetime import timedelta
    d = today or datetime.now(ET).date()
    err = None
    for i in range(GLOBALX_LOOKBACK + 1):
        try:
            raw = get(GLOBALX.format(fund=fund, ymd=(d - timedelta(days=i)).strftime("%Y%m%d")))
            return check(raw) if check else raw
        except Exception as e:                               # noqa: BLE001
            err = e
    raise RuntimeError(f"近 {GLOBALX_LOOKBACK} 天的 {fund} 持仓都取不到：{err}")


def _get(url: str) -> bytes:
    import httpx
    # Invesco 只认 Accept: application/json（带 */* 回 406）；SSGA 会先 302
    hdr = {**UA, "Accept": "application/json"} if "invesco" in url else UA
    r = httpx.get(url, headers=hdr, timeout=60, follow_redirects=True)
    r.raise_for_status()
    return r.content


SEED_DIR = Path(__file__).resolve().parent / "etf_seed"
STALE_HOLDINGS_DAYS = 45    # 持仓比这更旧就在脚注里警告（季度调仓之间最多约 13 周）


def _checked(kind: str, raw: bytes) -> dict:
    h = PARSERS[kind](raw)
    if len(h["units"]) < 50:
        raise ValueError(f"持仓只解析出 {len(h['units'])} 只")
    return h


def holdings(etf: str, out_dir: Path | None = None, get=_get, seed_dir: Path | None = None) -> dict:
    """下载最新持仓；失败（Invesco 会间歇回 406）就读上一次成功的缓存，再没有就读仓库里的种子。

    PE 只取决于成分股股数之间的比例，比例只在调仓时变（标普 / 纳指每季度第三个周五），
    所以晚几天的持仓几乎没影响；行里标出持仓日期，太旧时脚注警告。"""
    cache = (out_dir or OUT_DIR) / f"etf_holdings_{etf}.json"
    errs = []
    for kind, name, url in SOURCES[etf]:
        try:
            h = (_get_globalx(url, get, check=lambda raw: _checked(kind, raw)) if kind == "globalx"
                 else _checked(kind, get(url)))
        except Exception as e:                               # noqa: BLE001
            errs.append(f"{name}: {str(e)[:80]}")
            print(f"{etf} 持仓来源 {name} 失败：{str(e)[:80]}", file=sys.stderr)
            continue
        h = {**h, "src": name}
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_name(f".{cache.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(h), encoding="utf-8")
        os.replace(tmp, cache)
        return {**h, "stale": False}
    seed = (seed_dir or SEED_DIR) / f"{etf}.json"
    for f, label in ((cache, "缓存"), (seed, "仓库种子")):
        if f.exists():
            print(f"{etf} 持仓下载都失败，沿用 {f.name}", file=sys.stderr)
            old = json.loads(f.read_text(encoding="utf-8"))
            if "w" not in old and seed.exists():        # 2026-12-26 以前的缓存没有权重：用种子里的
                old["w"] = json.loads(seed.read_text(encoding="utf-8")).get("w")
            return {**old, "src": old.get("src") or label, "stale": True}
    raise RuntimeError(f"{etf} 持仓取不到：{'；'.join(errs)}")


# --------------------------------------------------------------------------
# 成分股的预期（联网）
# --------------------------------------------------------------------------

def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


MODULES = ["earningsTrend", "price", "defaultKeyStatistics", "financialData"]


def _raw(v):
    """quoteSummary 的数：formatted=false 时是数，否则是 {"raw": ..}。"""
    return _num(v.get("raw") if isinstance(v, dict) else v)


def parse_summary(js: dict) -> dict:
    """quoteSummary（MODULES）-> 一只成分股要的那几个数。纯函数。"""
    res = ((js or {}).get("quoteSummary") or {}).get("result") or []
    if not res:
        raise ValueError("quoteSummary 没有结果")
    r = res[0]
    est, ccys = {}, set()
    for tr in (r.get("earningsTrend") or {}).get("trend") or []:
        if tr.get("period") in ("0y", "+1y"):
            e = tr.get("earningsEstimate") or {}
            est[tr["period"]] = {k: _raw(e.get(k)) for k in ("avg", "low", "high", "numberOfAnalysts")}
            ccys.add(e.get("earningsCurrency"))
    ks, pr = (r.get("defaultKeyStatistics") or {}), (r.get("price") or {})
    fye = _raw(ks.get("lastFiscalYearEnd"))
    # 预期的币种看 earningsEstimate.earningsCurrency（PDD 是 CNY、ASML 是 EUR），不看 financialCurrency：
    # 两者不一定相同（docs/lessons/valuation.md 里 TSM 的例子）。两期币种不一致就判不了，记 None，合成时不计入。
    # trailingEps 是报价币种（美元）：实测 PDD 85.33 / 8.91 = 9.58 = Yahoo 的 trailingPE，ASML、CCEP 同
    ccys.discard(None)
    ccy = ccys.pop() if len(ccys) == 1 else ("USD" if not ccys else None)
    return {"est": est, "fye": int(fye) if fye else None,
            "price": _raw(pr.get("regularMarketPrice")),
            "trailing_eps": _raw(ks.get("trailingEps")) if (pr.get("currency") or "USD") == "USD" else None,
            "ccy": ccy}


PAUSE = 0.3          # 每个请求之后歇一下：600 只、3 个并发约 2–3 分钟，别把同一 IP 的 pe_rank / scanner 拖进限流


BRAKE_FAILS = 12     # 中间一次没成、连着这么多次被限流，或者这么多只不同的票都失败，就停手
FETCH_BUDGET = 600   # 整批成分股最多取这么多秒，正常 2–4 分钟


def _throttled(err: str) -> bool:
    return "Too Many" in err or "429" in err


class Brake:
    """一批成分股共用的刹车：连着失败太多次、或总时间用完，就不再取了；正在退避的也马上醒过来。"""

    def __init__(self, budget: float = FETCH_BUDGET, fails: int = BRAKE_FAILS):
        self._end, self._max = time.monotonic() + budget, fails
        self._limited, self._bad = 0, set()     # 上一次成功之后：被限流几次、有哪些票失败过
        self._lock, self._stop, self.why = threading.Lock(), threading.Event(), None

    def _pull(self, why: str) -> None:
        with self._lock:
            self.why = self.why or why
        self._stop.set()

    def on(self) -> bool:
        if not self._stop.is_set() and time.monotonic() >= self._end:
            self._pull("超过总时限")
        return self._stop.is_set()

    def report(self, t: str, err: str | None) -> None:
        """t 这次请求的结果。限流按次数算；别的错按「几只不同的票」算：退市、改名的票每次都失败，和服务器
        出错分不出来（yfinance 都回空），三个线程同时在重试这种票时，按次数会误停整批。"""
        with self._lock:
            if err is None:
                self._limited, self._bad = 0, set()
            elif _throttled(err):
                self._limited += 1
            else:
                self._bad.add(t)
            hit = max(self._limited, len(self._bad)) >= self._max
        if hit:
            self._pull(f"连着 {self._max} 次失败（{err}）")

    def wait(self, seconds: float) -> None:
        self._stop.wait(max(0.0, min(seconds, self._end - time.monotonic())))


def fetch_one(t: str, brake: Brake | None = None) -> tuple[str, dict]:
    """一只成分股一个请求（quoteSummary 一次取四个模块）。被限流就退避重试，刹车拉上了就不再试。"""
    import yfinance as yf
    brake, err = brake or Brake(), None
    for attempt in range(4):
        if brake.on():
            return t, {"err": err or f"没有取：{brake.why}"}
        try:
            try:
                # 内部接口：1.x 是 _fetch(modules)，老版本是 _fetch(proxy, modules)，按关键字传两边都认；
                # 接口没了（AttributeError / TypeError）就退回公开的两次请求，出错一样退避重试
                out = parse_summary(yf.Ticker(t)._quote._fetch(modules=MODULES))
            except (AttributeError, TypeError):
                out = _fetch_two_calls(t)
            brake.report(t, None)
            time.sleep(PAUSE)
            return t, out
        except Exception as ex:                              # noqa: BLE001
            err = str(ex).splitlines()[0][:120] if str(ex) else type(ex).__name__
            brake.report(t, err)
            brake.wait((20 if _throttled(err) else 2) * (attempt + 1))
    return t, {"err": err}


def _fetch_two_calls(t: str) -> dict:
    import yfinance as yf
    tk = yf.Ticker(t)
    e, i = tk.earnings_estimate, tk.info or {}
    est = {}
    if e is not None and not e.empty:
        for p in ("0y", "+1y"):
            if p in e.index:
                est[p] = {k: _num(e.loc[p, k]) for k in ("avg", "low", "high", "numberOfAnalysts")}
    # 这条路拿不到预期的币种：财报不是美元的就判不了，记 None 不计入
    fin = i.get("financialCurrency") or "USD"
    return {"est": est, "fye": i.get("lastFiscalYearEnd"),
            "price": _num(i.get("regularMarketPrice") or i.get("currentPrice")),
            "trailing_eps": _num(i.get("trailingEps")), "ccy": "USD" if fin == "USD" else None}


def fetch_all(tickers, fetch=fetch_one, brake: Brake | None = None) -> dict:
    names, brake = sorted(set(tickers)), brake or Brake()
    with ThreadPoolExecutor(WORKERS) as ex:
        data = dict(ex.map(lambda t: fetch(t, brake), names))
    lost = [t for t in names if not data[t].get("price")]
    if lost:
        print(f"成分股取到 {len(names) - len(lost)}/{len(names)} 只"
              + (f"，提前停了：{brake.why}" if brake.why else "")
              + f"；没取到的：{'、'.join(lost[:8])}{'…' if len(lost) > 8 else ''}", file=sys.stderr)
    for a, b in SHARE_CLASSES:      # 同一家公司的多类股：用分析师多的那类的预期
        if a in data and b in data and (data[b].get("est") or {}).get("+1y"):
            na = ((data[a].get("est") or {}).get("0y") or {}).get("numberOfAnalysts") or 0
            nb = ((data[b].get("est") or {}).get("0y") or {}).get("numberOfAnalysts") or 0
            if nb >= na:
                data[a] = {**data[a], "est": data[b]["est"]}
    return data


def fx_rates(ccys) -> dict:
    import yfinance as yf
    fx = {"USD": 1.0}
    for c in sorted(set(ccys) - {"USD", None}):
        try:
            fx[c] = float(yf.Ticker(f"{c}USD=X").history(period="5d")["Close"].dropna().iloc[-1])
        except Exception as e:                               # noqa: BLE001
            print(f"汇率 {c}USD 取不到，这些成分股不计入：{e}", file=sys.stderr)
    return fx


def etf_quote(etf: str) -> dict:
    import yfinance as yf
    i = yf.Ticker(etf).info or {}
    ts = i.get("regularMarketTime")
    return {"price": _num(i.get("regularMarketPrice")), "tpe": _num(i.get("trailingPE")),
            "px_date": datetime.fromtimestamp(ts, ET).date().isoformat() if ts else None}


# --------------------------------------------------------------------------
# 合成（纯函数）
# --------------------------------------------------------------------------

def fye(ts) -> tuple[int, int] | None:
    """lastFiscalYearEnd（秒）-> (年, 月)。月初 7 天内结账的算上个月（财年截止 2/1 的算 1 月）。"""
    if not ts:
        return None
    dt = datetime.fromtimestamp(ts, timezone.utc)
    y, m = dt.year, dt.month
    if dt.day <= 7:
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return y, m


def extrapolate(f0: float, f1: float) -> float:
    """分析师只给两年，再下一年按这两年的增速外推，增速夹在 ±EXTRAP_CAP。两年不都为正时没有增速，用 f1。
    不夹的话低基数公司会失控：SPCX 0.31 → 4.23 会推出 57 美元，占 QQQ 市值 2.5% 却占盈利约 15%，
    把 QQQ 的 PE 从 15 倍多拉到 13 倍。"""
    if not (f0 > 0 and f1 > 0):
        return f1
    return f1 * (1 + max(-EXTRAP_CAP, min(EXTRAP_CAP, f1 / f0 - 1)))


def cal_year(v: dict, Y: int, key: str, fx: dict) -> tuple[float | None, bool]:
    """一只成分股日历年 Y 的 EPS（美元）-> (eps, 是否用了近似)。算不出回 (None, False)。"""
    est, fe = v.get("est") or {}, fye(v.get("fye"))
    k = fx.get(v.get("ccy")) if v.get("ccy") else None     # 币种判不了的不计入
    if fe is None or k is None or "0y" not in est or "+1y" not in est:
        return None, False
    f0, f1 = est["0y"].get(key), est["+1y"].get(key)
    if f0 is None or f1 is None:
        return None, False
    yl, m = fe
    E0 = yl + 1
    fy = {E0: f0 * k, E0 + 1: f1 * k}
    if v.get("trailing_eps") is not None:
        fy[E0 - 1] = v["trailing_eps"]                 # 已报完的上一财年 ≈ TTM（Yahoo 已是美元）
    fy[E0 + 2] = extrapolate(f0, f1) * k
    need = [Y] if m == 12 else [Y, Y + 1]
    if any(e not in fy for e in need):
        return None, False
    eps = fy[Y] if m == 12 else (m / 12) * fy[Y] + (1 - m / 12) * fy[Y + 1]
    return eps, any(e in (E0 - 1, E0 + 2) for e in need)


def base_year(units: dict, data: dict) -> int | None:
    """两列取哪两个日历年：12 月结账成分股（按市值）多数的 0y 落在的那一年。"""
    votes: dict[int, float] = {}
    for t, u in units.items():
        v = data.get(t) or {}
        fe = fye(v.get("fye"))
        if fe and fe[1] == 12 and v.get("price"):
            votes[fe[0] + 1] = votes.get(fe[0] + 1, 0) + u * v["price"]
    return max(votes, key=votes.get) if votes else None


def _lost(units: dict, data: dict) -> list[str]:
    """没取到数（连价格都没有）的成分股。"""
    return [t for t in units if not (data.get(t) or {}).get("price")]


def gone_share(h: dict, data: dict) -> float:
    """没取到数的成分股占多少市值：按持仓里的权重；权重里没有的（刚调进来的）按平均一只算。纯函数。"""
    lost, w = _lost(h["units"], data), h.get("w") or {}
    return min(1.0, sum(w.get(t, 1 / len(h["units"])) for t in lost))


def _caps(units: dict, data: dict, gone: float) -> tuple[dict, float]:
    """({代码: 市值}, 总市值)。总市值含没取到数的那部分（gone = 它们的占比）。"""
    caps = {t: u * data[t]["price"] for t, u in units.items() if (data.get(t) or {}).get("price")}
    return caps, sum(caps.values()) / (1 - gone) if gone < 1 else 0.0


def synth(units: dict, data: dict, fx: dict, Y: int, key: str = "avg", gone: float = 0.0) -> dict | None:
    """-> {pe, cover, approx_w, contrib: [(代码, 盈利占比, 市值占比)]}；覆盖不足 MIN_COVER 回 None。
    gone = 没取到数的成分股占的市值（gone_share）：它们没有价格，不加回来分母就偏小，覆盖率虚高。"""
    caps, total = _caps(units, data, gone)
    if not total:
        return None
    cap = earn = apx = 0.0
    parts = {}
    for t, c in caps.items():
        eps, ap = cal_year(data[t], Y, key, fx)
        if eps is None:
            continue
        e = units[t] * eps
        cap += c
        earn += e
        parts[t] = e
        if ap:
            apx += c
    if cap / total < MIN_COVER or earn <= 0:
        return None
    contrib = sorted(((t, e / earn, caps[t] / cap) for t, e in parts.items()), key=lambda x: -x[1])
    return {"pe": cap / earn, "cover": cap / total, "approx_w": apx / cap, "contrib": contrib[:5]}


def ttm(units: dict, data: dict, gone: float = 0.0) -> dict | None:
    """TTM（GAAP，剔除亏损成分股）-> {pe, loss_w, na_w}：loss_w 亏损的占市值多少，na_w 没有 TTM 数的
    （Yahoo 没给，或整只没取到）占多少。na_w 超过 1 − MIN_COVER 时没有 pe：没有数不等于亏损。"""
    caps, total = _caps(units, data, gone)
    cap = earn = loss = 0.0
    for t, c in caps.items():
        e = data[t].get("trailing_eps")
        if e is None:
            continue
        if e > 0:
            cap += c
            earn += units[t] * e
        else:
            loss += c
    if not total or earn <= 0:
        return None
    na = 1 - (cap + loss) / total
    return {"pe": cap / earn if na <= 1 - MIN_COVER else None, "loss_w": loss / total, "na_w": na}


def build_row(etf: str, h: dict, data: dict, fx: dict, quote: dict) -> dict:
    """持仓 + 成分股数据 + ETF 报价 -> pe_rank 的一行（形状同 pe_rank.collect）。纯函数。"""
    units, close = h["units"], quote.get("price")
    Y = base_year(units, data)
    if close is None or Y is None:
        return {"ticker": etf, "skip": "成分股合成失败：取不到 ETF 价格或成分股财年"}
    gone, lost = gone_share(h, data), _lost(units, data)
    res = {(y, k): synth(units, data, fx, y, k, gone) for y in (Y, Y + 1) for k in ("avg", "low", "high")}
    if res[(Y + 1, "avg")] is None:
        return {"ticker": etf, "skip": "成分股合成失败：成分股预期覆盖不足"
                + (f"（{len(lost)} 只没取到数，约占市值 {gone:.0%}）" if lost else "")}

    def eps(y, k):
        r = res[(y, k)]
        return close / r["pe"] if r else None

    cons = {}
    for slot, y in (("fy1", Y), ("fy2", Y + 1)):
        if res[(y, "avg")]:
            cons[slot] = {"avg": eps(y, "avg"), "low": eps(y, "low"), "high": eps(y, "high"),
                          "n": len(units)}
    fwd = _forward(close, {k: {**c, "low": c["low"] if c["low"] is not None else math.nan,
                               "high": c["high"] if c["high"] is not None else math.nan}
                           for k, c in cons.items()})
    # 最低 / 最高预期覆盖不够（synth 回 None）：区间留空，均值照出
    for k in [k for k, v in fwd.items() if isinstance(v, float) and math.isnan(v)]:
        fwd[k] = None
    if "fy2" in cons and (cons["fy2"]["low"] is None or cons["fy2"]["high"] is None):
        fwd.pop("fy2_pe_lo", None), fwd.pop("fy2_pe_hi", None), fwd.pop("fy2_low_nonpos", None)
    t = ttm(units, data, gone)
    main = res[(Y + 1, "avg")]
    big = [f"{s} 占盈利 {e:.0%}（市值 {w:.1%}）" for s, e, w in main["contrib"][:3]]
    odd = [s for s, e, w in main["contrib"] if e >= 0.05 and e >= 2 * w]
    notes = [f"{INDEX_NAME[etf]} 成分股合成：持仓 {h.get('asof') or '?'}"
             + (f"（取自 {h['src']}）" if h.get("src") and not h["src"].endswith(etf) else "")
             + ("（今天没下载到，沿用之前的）" if h.get("stale") else "")
             + f"，{len(units)} 只，覆盖市值 {main['cover']:.1%}"
             + (f"（没取到数的：{'、'.join(lost[:5])}{f' 等 {len(lost)} 只' if len(lost) > 5 else ''}）"
                if lost else "")
             + f"；CY{Y + 1} 盈利最大的：" + "、".join(big)]
    age = _days(h.get("asof"), quote.get("px_date"))
    if age is not None and age > STALE_HOLDINGS_DAYS:
        notes.append(f"⚠ 持仓已是 {age} 天前的，中间可能调过仓：成分股和比例可能不准")
    if odd:
        notes.append(f"{'、'.join(odd)} 的盈利占比是市值占比的 2 倍以上，合成 PE 被它们明显拉低"
                     "（周期股的高峰预期要打折看）")
    fy1 = res[(Y, "avg")]
    rough = main["approx_w"] > APPROX_NOTE
    if fy1 and fy1["approx_w"] > APPROX_NOTE:
        notes.append(f"CY{Y} 有 {fy1['approx_w']:.0%} 的市值用了近似（财年错位、缺的月份用 TTM 顶）"
                     + ("" if rough else f"，以 CY{Y + 1} 为准"))
    if rough:
        notes.append(f"CY{Y + 1} 有 {main['approx_w']:.0%} 的市值还没有那一年的预期，按下财年增速外推"
                     f"（增速最多 ±{EXTRAP_CAP:.0%}）：偏粗，等这些公司出完年报才准")
    if t and t["loss_w"] > 0.005:
        notes.append(f"TTM PE 剔除了 TTM 亏损的成分股（占市值 {t['loss_w']:.1%}）")
    if t and t["na_w"] > 0.005:
        notes.append(f"占市值 {t['na_w']:.1%} 的成分股没有 TTM 盈利数据（不等于亏损），"
                     + ("TTM PE 没算它们" if t["pe"] else "太多了，TTM PE 这次不出"))
    return {
        "ticker": etf, "kind": "etf", "close": close, "px_date": quote.get("px_date"),
        "notes": notes,
        "gaap": ({"pe": t["pe"], "fresh": True, "date": quote.get("px_date"), "thin": False,
                  "r10": None, "r5": None, "r3": None, "p3": None, "etf": True}
                 if t and t["pe"] else {"err": "成分股合成：TTM 盈利取不全"}),
        "op": {"err": "ETF：成分股合成，没有营业线口径"},
        "fwd": {**fwd, "synthetic": True},
        "rev": {"err": "ETF 不适用"},
        "fy_labels": [f"CY{Y}(至{Y}-12)", f"CY{Y + 1}(至{Y + 1}-12)"],
        "yh": {"tpe": quote.get("tpe")},
        "etf": {"holdings_asof": h.get("asof"), "holdings_src": h.get("src"),
                "stale": bool(h.get("stale")), "n": len(units),
                "cover": main["cover"], "approx_w": main["approx_w"],
                "contrib": [{"ticker": s, "earn": e, "weight": w} for s, e, w in main["contrib"]]},
    }


def _days(a, b):
    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except (TypeError, ValueError):
        return None


def _forward(close, cons):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from pe_rank import forward               # 和个股同一个函数：区间方向、≤0 记亏损都一致
    return forward(close, cons)


# --------------------------------------------------------------------------
# 入口：每天跑一次写 etf_pe.json；读表的地方用 overlay() 把它叠到 ETF 那几行上
# --------------------------------------------------------------------------

OUT_FILE = "etf_pe.json"


def compute(etfs=None, out_dir: Path | None = None) -> dict[str, dict]:
    """算这些 ETF（默认全部 SUPPORTED）。成分股并集只取一遍（SPY 和 QQQ 大半重叠）。"""
    etfs = [e for e in (etfs or sorted(SUPPORTED)) if e in SUPPORTED]
    out, hs = {}, {}
    for e in etfs:
        try:
            hs[e] = holdings(e, out_dir)
        except Exception as ex:                              # noqa: BLE001
            out[e] = {"ticker": e, "skip": f"成分股合成失败：{str(ex)[:100]}"}
    if hs:
        data = fetch_all(set().union(*(h["units"] for h in hs.values())))
        fx = fx_rates(v.get("ccy") for v in data.values() if "err" not in v and v.get("ccy"))
        for e, h in hs.items():
            try:
                out[e] = build_row(e, h, data, fx, etf_quote(e))
            except Exception as ex:                          # noqa: BLE001
                out[e] = {"ticker": e, "skip": f"成分股合成失败：{str(ex)[:100]}"}
    return out


def run(out_dir: Path | None = None) -> list[str]:
    """算全部 SUPPORTED，写 reports/pe_rank/etf_pe.json（原子写），返回这次真算出来的那几只。
    一只都没算出来就不写，读表的地方继续用上一份（行里有自己的日期）。"""
    out_dir = out_dir or OUT_DIR
    res = compute(out_dir=out_dir)
    good = {e: r for e, r in res.items() if "skip" not in r}
    for e, r in res.items():
        if "skip" in r:
            print(f"{e}: {r['skip']}", file=sys.stderr)
    if not good:
        return []
    fresh = sorted(good)
    # 只算出一部分：没算出来的那只保留上一份的行（行里有自己的日期），不让它退回「SEC 没有 EPS」
    prev = load(out_dir) or {}
    for r in prev.get("rows") or []:
        if r.get("ticker") in res and r["ticker"] not in good:
            good[r["ticker"]] = r
    asof = max((r.get("px_date") or "") for r in good.values()) or date.today().isoformat()
    doc = {"asof": asof, "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
           "rows": [{**r, "asof": r.get("asof") or r.get("px_date") or asof} for r in good.values()]}
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / OUT_FILE
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    os.replace(tmp, path)
    return fresh


def load(out_dir: Path | None = None) -> dict | None:
    f = (out_dir or OUT_DIR) / OUT_FILE
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def overlay(table: dict | None, etf_doc: dict | None, add_missing: bool = False) -> dict | None:
    """把 etf_pe.json 的行叠到 PE 表上：表里同代码的行（多半是「ETF/指数：SEC 没有 EPS」的 skip 行）
    换成合成的那行。add_missing=True 时表里没有的也加进去（手机：用户自己加的 SPY）。纯函数。"""
    if not etf_doc or not etf_doc.get("rows"):
        return table
    by = {r["ticker"]: r for r in etf_doc["rows"]}
    if table is None:
        return {"asof": etf_doc.get("asof"), "rows": list(by.values())} if add_missing else None
    # 合成比表旧（没成功、沿用着旧的那行，或者主表刚写完、合成还没跑到）：和个股沿用旧行时一样标出来
    # （pe_rank.carry_over）
    for t, r in by.items():
        if r.get("px_date") and table.get("px_date") and str(r["px_date"]) < str(table["px_date"]):
            by[t] = {**r, "asof": r["px_date"], "carried": "成分股合成还没更新"}
    rows = [by.get(r.get("ticker"), r) for r in table.get("rows", [])]
    if add_missing:
        have = {r.get("ticker") for r in rows}
        rows = [r for t, r in by.items() if t not in have] + rows    # 基准 ETF 放最前面
    out = {**table, "rows": rows}
    if "skipped" in table:      # 表下那行「未纳入」是按 skip 行生成的，叠完要重算
        groups = {}
        for r in rows:
            if "skip" in r:
                groups.setdefault(r["skip"], []).append(r["ticker"])
        out["skipped"] = ("未纳入：" + "；".join(f"{'、'.join(ts)}（{why}）" for why, ts in groups.items())
                          if groups else None)
    notes = [f"{r['ticker']}: {n}" for r in rows if r.get("kind") == "etf" and "etf" in r
             for n in ([f"这一行停在 {r['asof']}：成分股合成还没更新，收盘价和 PE 是那天的"]
                       if r.get("carried") else []) + r.get("notes", [])]
    if notes:
        out["notes"] = [n for n in table.get("notes", []) if not any(n.startswith(f"{t}: ") for t in by)] + notes
    return out


if __name__ == "__main__":
    for s_ in (sys.stdout, sys.stderr):
        s_.reconfigure(encoding="utf-8", errors="replace")
    t0 = time.time()
    if len(sys.argv) > 1 and sys.argv[1] == "--write":
        print("、".join(run()) or "一只都没算出来，没写文件")
        sys.exit(0)
    etfs = sys.argv[1].upper().split(",") if len(sys.argv) > 1 else None
    for e, r in compute(etfs).items():
        if "skip" in r:
            print(e, r["skip"])
            continue
        fw, g = r["fwd"], r["gaap"]
        print(f"{e} {r['close']}  TTM {g.get('pe') or 0:.1f}  {r['fy_labels'][0]} {fw.get('fy1_pe') or 0:.1f} "
              f"(EPS {fw.get('fy1_eps') or 0:.2f})  {r['fy_labels'][1]} {fw.get('fy2_pe') or 0:.1f} "
              f"(EPS {fw.get('fy2_eps') or 0:.2f}, PE {fw.get('fy2_pe_lo') or 0:.1f}–{fw.get('fy2_pe_hi') or 0:.1f})")
        for n in r["notes"]:
            print("   ", n)
    print(f"{time.time() - t0:.0f}s", file=sys.stderr)
