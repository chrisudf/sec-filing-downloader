# -*- coding: utf-8 -*-
"""手机接口 · 个股数据：财务图表、分部、内部人、增发、13F、logo、报价、K 线、实时报价（WebSocket）、
给 scanner 的 /scan-tickers。

路由前缀 /api/m 在 app/mobile/api.py 里统一加；接口一览见那个文件的说明和 docs/mobile-api.md。
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os

from fastapi import APIRouter, Depends, Header, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from app.core import edgar
from app.core.common import FREQ_PATTERN, YEARS_MAX, YEARS_MIN, validate_ticker
from app.mobile import chart as mobile_chart
from app.mobile import f13 as mobile_13f
from app.mobile import limit as mobile_limit
from app.mobile import logo as mobile_logo
from app.mobile import quotes as mobile_quotes
from app.mobile import store
from app.mobile import stream as mobile_stream
from app.services import financials_service
from app.services import insider_service
from app.services import offering_service
from app.services import segments_service
from app.services import ticker_card_service as tc
from app.mobile.context import mobile_default_tickers, scanner_config
from app.mobile.deps import auth_gate, current_user, sec_user, throttle

router = APIRouter()


# --------------------------------------------------------------------------
# 财务图表：口径全在 financials_service / segments_service，这里只裁字段
# --------------------------------------------------------------------------

def waterfall_items(d: dict, i: int) -> list[dict] | None:
    """第 i 期的利润瀑布：营收一路减到净利润。[{"name", "val", "total"}]，total=True 是小计
    （营收 / 营业利润 / 净利润），其余是增减项。营收或净利缺了返回 None。纯函数。

    和网页端 dashboard.js 的 wfItems 逐行对应（tests 里拿 node 跑那边的函数对拍）。
    网页端 hover 里「营业外损益按 XBRL 组件拆解」那层手机上没做。"""
    inc = d["income"]

    def v(key):
        col = inc.get(key)
        return col[i] if col and col[i] is not None else None

    rev, cogs, rnd, sga, opex = v("revenue"), v("cogs"), v("rnd"), v("sga"), v("opex")
    op, pretax, tax, ni = v("op_income"), v("pretax_income"), v("income_tax"), v("net_income")
    if rev is None or ni is None:
        return None
    items = [{"name": "营收", "val": rev, "total": True}]
    run = rev
    floor = abs(rev) * 0.001            # 小于营收千分之一的对账差不单列

    def push(name, delta):
        nonlocal run
        items.append({"name": name, "val": delta, "total": False})
        run += delta

    if cogs is not None:
        push("营业成本", -cogs)
    if rnd is not None:
        push("研发", -rnd)
    if sga is not None:
        push("销售及管理", -sga)
    if opex is not None:
        other = opex - (rnd or 0) - (sga or 0)
        # 银行没有「其他运营费用」概念：整块是非利息支出
        label = (("非利息支出(其他)" if (rnd or sga) else "非利息支出")
                 if d.get("bank_format") else "其他运营费用")
        if abs(other) > floor:
            push(label, -other)
    if op is not None:
        if abs(op - run) > floor:
            push("其他(经营)", op - run)
        items.append({"name": "营业利润", "val": op, "total": True})
        run = op
    if pretax is not None:
        if abs(pretax - run) > floor:
            # 银行的税前桥接项主体是信贷损失拨备，不是「营业外」；没有营业利润这个小计时，
            # 没列出来的经营费用也在里面（CVX 的折旧和税费，JNJ 口径不一致而空着的销管）
            push("拨备及其他" if d.get("bank_format") else "营业外损益" if op is not None
                 else "其他费用及营业外", pretax - run)
        run = pretax
    if tax is not None:
        push("所得税", -tax)
    if abs(ni - run) > floor:
        push("其他(税后)" if pretax is not None else "其他(营业外+税后)" if op is not None
             else "其他费用及营业外", ni - run)
    items.append({"name": "净利润", "val": ni, "total": True})
    return items


def trim_financials(d: dict) -> dict:
    """网页端那份 payload -> 手机五张图要的几列。纯函数。

    TTM 四个数在这里取好：手机上只当大数字显示，不需要网页端那些注记字段。"""
    inc, cf, bal, ttm = d["income"], d["cashflow"], d["balance"], d.get("ttm") or {}
    bank = bool(d.get("bank_format"))

    def tv(name):
        return (ttm.get(name) or {}).get("value")

    ocf, capex = tv("cfo"), tv("capex")
    notes = []
    if d.get("warning"):
        notes.append(d["warning"])
    notes += financials_service.ttm_notes(
        {k: v for k, v in ttm.items() if not bank or k not in ("cfo", "capex")})
    fx = d.get("fx")
    if fx:
        notes.append(f"原始申报币种 {fx.get('currency')}，按 {fx.get('asof') or '取数时'} 的汇率"
                     f"统一折成美元；柱子的涨跌是本币口径，不含汇率变动")
    sup = d.get("supplement")
    if sup:
        notes.append(f"{sup.get('label')} 这一期取自 {sup.get('form')} 申报原文（SEC 汇总接口还没收录）")
    if d.get("splits"):
        how = "、".join(
            f"{e['filed'][:4]} 年 " + (f"1 拆 {e['ratio']:g}" if e["ratio"] >= 1
                                     else f"{1 / e['ratio']:g} 合 1")
            for e in d["splits"]["events"])
        notes.append(f"每股收益已换算到现在的股本口径（{how}）；"
                     f"换算过的 {len(d['splits']['periods'])} 期和当年申报上印的数不一样")
    if d.get("gaps"):
        notes.append("这家公司的申报里没有：" + "、".join(d["gaps"]))
    if bank:
        notes.append("银行格式报表：没有毛利；经营现金流含贷款发放，不算自由现金流")
    return {
        "ticker": d["ticker"], "name": d.get("name") or "", "freq": d["freq"],
        "years": d["years"], "periods": d["periods"], "bank_format": bank,
        "taxonomy": d.get("taxonomy"), "adr_ratio": d.get("adr_ratio"),
        "income": {"revenue": inc["revenue"], "op_income": inc["op_income"],
                   "net_income": inc["net_income"], "eps_diluted": inc["eps_diluted"],
                   "margins": inc["margins"]},
        "cashflow": {"ocf": cf["ocf"], "fcf": None if bank else cf["fcf"],
                     "buyback": cf["buyback"], "dividends": cf["dividends"]},
        "balance": {"cash": bal["cash"], "securities": bal["securities"],
                    "total_debt": bal["total_debt"]},
        # 每一期一份利润瀑布（和 periods 等长）
        "waterfall": [waterfall_items(d, i) for i in range(len(d["periods"]))],
        "ttm": {"revenue": tv("revenue"), "net_income": tv("net_income"),
                "fcf": (ocf - capex) if not bank and ocf is not None and capex is not None
                else None,
                "eps_diluted": tv("eps_diluted")},
        "notes": notes,
    }


CONC_KEYS = ("party", "type", "benchmark", "aggregate", "pct", "pct_lo", "end", "annual")


def trim_segments(d: dict) -> dict:
    """分部营收只留画堆叠柱要的；客户集中度只给最新披露的那几行（不要历史趋势）。纯函数。"""
    keep = ("key", "label", "periods", "members", "series", "other", "total",
            "reconciled", "derived", "note")
    conc = d.get("concentration")
    return {"ticker": d["ticker"], "name": d.get("name") or "", "freq": d["freq"],
            "axes": [{k: a.get(k) for k in keep} for a in d.get("axes") or []],
            "concentration": ({"risk": conc.get("risk"),
                               "latest": [{k: r.get(k) for k in CONC_KEYS}
                                          for r in conc.get("latest") or []]} if conc else None),
            "warning": d.get("warning")}


@router.get("/financials/{ticker}")
async def m_financials(
    ticker: str,
    freq: str = Query(default="quarterly", pattern=FREQ_PATTERN),
    years: int = Query(default=3, ge=YEARS_MIN, le=YEARS_MAX),
    user: dict = Depends(sec_user),
):
    ticker = validate_ticker(ticker)
    facts, info = await financials_service._facts_and_info(ticker, edgar.contact_email())
    return trim_financials(financials_service._reshape(facts, info, freq, years))


@router.get("/segments/{ticker}")
async def m_segments(
    ticker: str,
    freq: str = Query(default="quarterly", pattern=FREQ_PATTERN),
    years: int = Query(default=3, ge=YEARS_MIN, le=YEARS_MAX),
    user: dict = Depends(sec_user),
):
    return trim_segments(await segments_service.segments(validate_ticker(ticker), freq, years))


# --------------------------------------------------------------------------
# 内部人交易明细 / 增发：数据和口径都在 insider_service / offering_service
# --------------------------------------------------------------------------

# 和网页端 dashboard.js 的 INS_KIND 同一套叫法
INSIDER_KIND = {"buy": "公开市场买入", "private": "私募/认购", "sell": "自主卖出",
                "sell_plan": "10b5-1 计划卖出", "espp": "员工购股计划", "tax": "扣税",
                "exercise": "行权/转换", "grant": "授予", "gift": "赠与", "other": "其他"}
INSIDER_ROW_KEYS = ("date", "filed", "owner", "role", "kind", "shares", "price", "value",
                    "indirect", "url")


def trim_insider(d: dict) -> dict:
    """手机上是一张表：不要股价序列和图上的点。纯函数。"""
    rows = [{**{k: r.get(k) for k in INSIDER_ROW_KEYS},
             "kind_label": INSIDER_KIND.get(r.get("kind"), INSIDER_KIND["other"])}
            for r in d["rows"]]
    return {"ticker": d["ticker"], "name": d.get("name") or "", "since": d["since"],
            "summary": d["summary"], "rows": rows, "warning": d.get("warning")}


def _usd_cn(v: float) -> str:
    """和网页端 fmtUsdCn 同口径：≥1 亿用「亿」，否则「万」。"""
    if v >= 1e8:
        return f"${v / 1e8:.2f}".rstrip("0").rstrip(".") + " 亿"
    return f"${round(v / 1e4):,} 万"


def _shares_cn(n: float | None) -> str | None:
    if not n:
        return None
    return f"{n / 1e8:.2f} 亿股" if n >= 1e8 else f"{round(n / 1e4):,} 万股"


def offering_summary(d: dict) -> dict:
    """网页端那一行「增发」信息，拆成手机上一句话 + 几行明细。纯函数。

    文案和网页端 dashboard.js 的 renderOffering / atmSummary / saleWhat 对齐，
    改那边的说法时这里要同步。发行价「不是压力/支撑位」那句是 2015–25 全样本
    4,058 笔事件研究的结论（见 offering_service 文件头），不能省。"""
    o = d.get("offering")
    atms = d.get("atm_programs") or []
    fresh = [a for a in atms if not a["amendment"] and not a["rollover"]]
    lines: list[dict] = []
    caveats: list[str] = []
    none = (f"近 {d['lookback_years']} 年" + ("读到的招股书里" if d.get("unread") else "") + "没有定价增发")

    def size(a):
        return (f"上限 {_usd_cn(a['usd'])}" if a.get("usd")
                else f"上限 {_shares_cn(a['shares'])}" if a.get("shares") else "额度未注明")

    if o:
        parts = [None if o["date_kind"] == "定价日" else f"（{o['date_kind']}）",
                 o.get("who_label"), _shares_cn(o.get("shares"))]
        if o.get("discount_pct") is not None:
            parts.append(f"较前收 {'+' if o['discount_pct'] > 0 else '−'}{abs(o['discount_pct']):.1f}%")
        if o.get("block"):
            parts.append("大宗（承销商买入价）")
        if o.get("concurrent_buyback"):
            parts.append("含公司同步回购")
        newest = (f"更新的 {d['unread']} 份招股书没读到，读到的最近一次定价增发" if d.get("unread")
                  else "最近定价增发")
        headline = f"{newest} {o['date']} · ${o['price']:,.2f}"
        lines.append({"text": " · ".join(p for p in parts if p) + f" · {o['form']}",
                      "url": o.get("url")})
        n = o.get("trading_days_since")
        caveats.append(
            f"发行后第 {n} 个交易日：发行价不托底（前 30 日跌破反而多约 6pp），120 日平均跑输约 9pp"
            if o.get("stabilizing") else
            f"发行价不是压力/支撑位；增发后 120 日平均跑输约 9pp（现为第 {n} 个交易日）"
            if o.get("drift_window") else
            "发行价不是压力/支撑位（2015–25 全样本 4,058 笔）")
    elif fresh:
        headline = f"{none}；开过 {len(fresh)} 次 ATM 额度"
    elif atms:
        n_roll = sum(1 for a in atms if a["rollover"] and not a["amendment"])
        kinds = [f"{n} 次{what}" for n, what in ((n_roll, "旧额度续展"), (len(atms) - n_roll, "修订")) if n]
        headline = f"{none}；没有新开 ATM 额度，有 {'、'.join(kinds)}"
    else:
        headline = f"{none}，也没有开 ATM（发债、员工计划不计）"

    if atms:
        sold = {a["prior_date"]: a["prior_sold_usd"] for a in atms
                if a.get("prior_date") and a.get("prior_sold_usd")}
        for a in atms:
            text = ("修订既有额度" if a["amendment"]
                    else f"旧额度续展（{size(a)}）" if a["rollover"]
                    else size(a) + (f"，后实卖 {_usd_cn(sold[a['date']])}" if a["date"] in sold else ""))
            lines.append({"text": f"ATM {a['date']}  {text}", "url": a.get("url")})
        for e in (d.get("atm_sales") or {}).get("entries") or []:
            window = (f"{e['window_start']} → {e.get('window_end') or ''}" if e.get("window_start")
                      else f"截至 {e['window_end']}" if e.get("window_end") else "期间不详")
            what = (f"领口远期 {_shares_cn(e['shares'])}，价格区间 ${e['avg_price']:.2f}"
                    + (f"–{e['avg_high']:.2f}" if e.get("avg_high") else "") + "（交割时定）"
                    if e["kind"] == "collar"
                    else f"卖出 {_shares_cn(e['shares'])}，均价 ${e['avg_price']:.2f}")
            lines.append({"text": f"实际成交 {window} · {what}", "url": e.get("source_url")})
        caveats.append("ATM 按市价陆续卖出：申报日价格不是成交价，以定期报告为准")

    return {"ticker": d["ticker"], "headline": headline, "lines": lines,
            "caveats": caveats, "warning": d.get("warning")}


@router.get("/insider/{ticker}")
async def m_insider(ticker: str, user: dict = Depends(sec_user)):
    return trim_insider(await insider_service._load(validate_ticker(ticker), 1,
                                                    edgar.contact_email()))


@router.get("/offering/{ticker}")
async def m_offering(ticker: str, user: dict = Depends(sec_user)):
    return offering_summary(await offering_service.offering(validate_ticker(ticker)))


@router.get("/13f/{ticker}")
async def m_13f(ticker: str, user: dict = Depends(current_user)):
    """读批量跑好的 reports/f13/latest.json，不去 SEC；只有查拆股会问一次 Yahoo（按季缓存）。
    数据文件还没生成回 503，app 不显示这张卡。"""
    data = await mobile_13f.ticker_view(validate_ticker(ticker))
    if data is None:
        raise edgar.EdgarError(503, "13F 数据还没准备好")
    return data


# --------------------------------------------------------------------------
# 给 watchlist-scanner：用户们加的、默认名单以外的票
# --------------------------------------------------------------------------

LOGO_MAX_AGE = 7 * 86400


@router.get("/logo/{ticker}")
async def m_logo(ticker: str, request: Request):
    """标的图标，128×128 PNG。**不用登录**：网页上的图片标签带不了 token，图标也不是谁的数据。
    按来源 IP 限流；去上游取图另有全局上限（见 mobile_logo）。没有图标回 404，app 显示字母方块。"""
    who = mobile_limit.client_ip(request)
    throttle(mobile_limit.LOGO, who)
    data = await mobile_logo.get(validate_ticker(ticker), who)
    if data is None:
        raise edgar.EdgarError(404, "没有图标")
    return Response(data, media_type=mobile_logo.media_type(data),
                    headers={"Cache-Control": f"public, max-age={LOGO_MAX_AGE}"})


@router.get("/quotes")
async def quotes(tickers: str = Query(..., max_length=1000), user: dict = Depends(current_user)):
    """自选页每 15 秒左右来取一次。代码用逗号隔开，最多 MAX_TICKERS 只；取不到的回 null。"""
    wanted = quote_tickers(tickers.split(","))
    return {"quotes": await mobile_quotes.get_quotes(wanted), "source": "yahoo"}


@router.get("/chart/{ticker}")
async def chart(ticker: str, range: str = Query(mobile_chart.DEFAULT_RANGE, pattern="^(3M|6M|1Y|5Y)$"),
                user: dict = Depends(current_user)):
    """个股页的价格走势图。取不到（代码不对、上游不通）回 502，app 显示一句话。"""
    data = await mobile_chart.get_chart(validate_ticker(ticker), range)
    if data is None:
        raise edgar.EdgarError(502, "暂时取不到价格历史")
    return data


def quote_tickers(raw: list) -> list[str]:
    """要报价的代码：校验格式、大写、去重保序，至少 1 只、最多 MAX_TICKERS 只。"""
    wanted: list[str] = []
    for r in raw:
        if not isinstance(r, str):
            raise edgar.EdgarError(400, "股票代码格式不对")
        if r.strip():
            t = validate_ticker(r)
            if t not in wanted:
                wanted.append(t)
    if not wanted:
        raise edgar.EdgarError(400, "没给股票代码")
    if len(wanted) > mobile_quotes.MAX_TICKERS:
        raise edgar.EdgarError(400, f"一次最多 {mobile_quotes.MAX_TICKERS} 只")
    return wanted


STREAM_AUTH_TIMEOUT = 10.0      # 连上后多久内要发 token
STREAM_RECHECK = 300.0          # 多久重查一次 token（退出登录 / 改密码后别的设备要断）


async def _receive(ws: WebSocket):
    """收一条消息并解析。二进制帧、不是 JSON、嵌套太深都算格式不对，抛 ValueError。"""
    try:
        return json.loads(await ws.receive_text())
    except (KeyError, TypeError, RecursionError) as e:
        raise ValueError("消息格式不对") from e


@router.websocket("/stream")
async def stream(ws: WebSocket):
    """推送报价。协议见 mobile_stream 文件头。token 走第一条消息而不是 URL：
    URL 会进 Caddy 和 uvicorn 的访问日志。"""
    await ws.accept()
    if not mobile_stream.enabled() or not mobile_stream.hub.ready():
        await ws.close(4403)
        return
    try:
        first = await asyncio.wait_for(_receive(ws), STREAM_AUTH_TIMEOUT)
        token = str(first.get("token") or "") if isinstance(first, dict) else ""
        token.encode()                  # 带孤立代理字符的转不了 UTF-8，这里就抛 ValueError
    except ValueError:
        await ws.close(1003)
        return
    except (asyncio.TimeoutError, WebSocketDisconnect):
        token = ""
    user = store.user_for_token(token)
    if user is None:
        await ws.close(4401)
        return
    client = mobile_stream.Client(ws.send_json, user, close=lambda: ws.close(4429),
                                  kick=lambda: ws.close(4401))
    try:
        mobile_stream.hub.join(client)
    except mobile_stream.Full:
        await ws.close(4429)
        return
    try:
        while True:
            try:
                msg = await asyncio.wait_for(_receive(ws), STREAM_RECHECK)
            except asyncio.TimeoutError:
                msg = None
            if store.user_for_token(token) is None:
                await ws.close(4401)
                return
            if msg is None:
                continue
            try:
                throttle(mobile_limit.USER, str(user["id"]))
                raw = msg.get("tickers") if isinstance(msg, dict) else None
                wanted = quote_tickers(raw if isinstance(raw, list) else [None])
            except edgar.EdgarError as e:
                await ws.send_json({"type": "error", "message": e.msg})
                continue
            try:
                await mobile_stream.hub.set_tickers(client, wanted)
            except mobile_stream.TooMany:
                await ws.send_json({"type": "error", "message": "服务器上同时看的票太多了，稍后再试"})
    except ValueError:
        await ws.close(1003)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        await mobile_stream.hub.leave(client)


SCAN_TICKERS_MAX = 200      # 和 scanner 那边 extras.MAX_EXTRA 一致


@router.get("/scan-tickers", dependencies=[Depends(auth_gate)])
def scan_tickers(authorization: str | None = Header(default=None)):
    """scanner 每次扫描前来取。只回代码，不回是谁加的。

    用单独的密钥（MOBILE_SCANNER_KEY），不是用户 token：scanner 不是某个用户，
    密钥泄露了也只能看到一份代码列表。没配密钥 = 这个接口不存在。"""
    key = os.environ.get("MOBILE_SCANNER_KEY", "").strip()
    if not key:
        raise edgar.EdgarError(404, "未启用")
    scheme, _, given = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
            given.strip().encode(), key.encode()):         # 比 bytes：带非英文字符的 str 会抛错
        raise edgar.EdgarError(401, "密钥不对")
    known = set(scanner_config(tc.SCANNER_DIR)["tickers"])
    # 手机默认名单里 scanner 没有的排最前：跟随默认的人在库里没有名单行，watched_tickers 数不到
    tickers = [t for t in mobile_default_tickers() if t not in known]
    # 多取一些再去掉 scanner 名单里已有的，免得被它们占满名额
    for t in store.watched_tickers(SCAN_TICKERS_MAX + len(known) + len(tickers)):
        if t not in known and t not in tickers:
            tickers.append(t)
    return {"tickers": tickers[:SCAN_TICKERS_MAX]}
