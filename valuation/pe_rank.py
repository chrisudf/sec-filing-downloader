# -*- coding: utf-8 -*-
"""Watchlist 批量表：当前 PE 在近 10/5/3 年的历史分位 + 前瞻 PE，一票一行。

用法:
  python valuation/pe_rank.py [--tickers A,B] [--watchlist PATH] [--out-dir DIR]
  python valuation/pe_rank.py --ondemand A,B   # 手机加票时现算，并进 pe_rank_ondemand.json

票单是这张表自己的文件（app/core/pe_watchlist.py：网页上改过就读 reports/pe_rank/watchlist.txt，没改过读
valuation/watchlist.txt）；标了 etf 的跳过（SEC 无 EPS）。watchlist-scanner 的 watchlist.toml 是手机的默认名单，
里面有而票单没有的票算进「额外的票」，手机上照样有 PE。
结果写 reports/pe_rank/pe_rank_YYYY-MM-DD.{md,csv,json}（reports/ 已 gitignore），同时打印到终端；
json 供网页 /watchlist.html 读（app/services/pe_rank_service.py），原子写入。--tickers 的部分表写
pe_rank_YYYY-MM-DD-manual.*，网页不读，也不会覆盖当天的整表。
这次没取到数的票，json 里沿用上一份的那一行（带自己的 asof，carry_over）；一只个股都没取到就不写新表、
退出码非 0。
整表同一时间只跑一份（one_at_a_time）：定时任务遇到别人在跑就等它跑完，网页的「刷新」（--no-wait）
当场退出并说明原因。--tickers 和 --ondemand 不排队。
节奏：美股每个交易日收盘后跑一次（scripts/pe_rank_daily.ps1）。分母一季度才跳一次，但分子是
日收盘，当前 PE 和分位天天在动；按周跑的话急跌时分位最多落后 5 个交易日。
美股盘中跑的话 yfinance 末根是未收盘 K 线，「收盘」其实是盘中价——报告头会标出来。

列的口径:
  TTM PE / 分位 —— pe_band trailing 口径（XBRL 已公告 TTM EPS × yfinance 日收盘，
    防前视/拆股归一/畸变剔除/近零剔除全在 pe_band）。10y、5y 各用自己窗口重算的带
    （近零地板按窗口中位数定，与 pe_band CLI 一致）；3y = 5y 带里近 3 年那段的秩，
    与 pe_band 的 recent 子窗同源。有效样本 < MIN_DAYS 的不给分位（SOFI/HOOD 型刚转盈）。
  † —— 当前 TTM 窗口被剔（一次性畸变 / 近零 / 数据断档），显示的是末个有效点及其分位，后面跟着它的
    日期；TTM、营业线、P/S 三组都标。AMZN/GOOG 2026Q2 私募重估就是这种，看营业线那组。
  亏损 —— 最新收盘那天已公布的四季合计不为正：现在没有 PE，也没有分位，不拿旧的顶上（loss_end =
    这四季截至哪天）。MSTR 2020 年 7 月的 77 倍曾经一直挂在 2026 年的表上。
  营业线 PE —— metric=opeps，分母 = 营业利润×(1−21%)÷股数，营业线以下的一次性免疫。
  未来 12 个月 PE —— 收盘 ÷ NTM EPS，NTM = w × 本财年 + (1 − w) × 下财年，w = 本财年剩余
    年份比例（forward()）。表上替代了原来的「本财年 PE」列（本财年 PE 仍在 JSON 里）：12 月结账的
    公司到 12 月本财年几乎报完、≈ TTM，各家财年截止月份不同也没法横比。
  EPS 增速 —— 下财年 ÷ 本财年一致预期 − 1，两期都为正才算。和 2026-10-12 删掉的 Yahoo PEG
    不是一回事：那个分母是分析师 5 年增速，这里只用两年的一致预期。
  ⇡ —— 增速 ≥ HG_GROWTH 且 TTM 分位 < HG_RANK：分位低来自盈利涨得快，不是历史级别的便宜。
  P/S —— pe_band metric="rps"（市值 ÷ TTM 营收），带 10/5/3 年分位；亏损股（PE 全空）主要看它。
  营业线 PE —— 表上合成一列，分位进 JSON / 网页悬停；与 GAAP 10 年分位差 ≥ OP_DIVERGE 时标 ≠。
  本财年 / 下财年 PE —— 收盘 ÷ yfinance 一致预期 0y / +1y（分析师口径，通常是调整后，
    与 TTM 的 GAAP 不同口径）。Yahoo 的 forwardPE 就是「下财年」这一列，不是 NTM——
    错位财年（NVDA 1 月底）会领先约 16 个月，看起来特别便宜。区间 = 收盘÷预期 high …
    收盘÷预期 low，low ≤ 0 的上沿写「含亏损」。
  ⚠ —— 标在「本财年 PE」格上：本财年一致预期 90 天内大跳而下财年没动（ref_table 的
    一次性判据），疑似一次性收益进了预期。只污染这一格，不波及营业线分位。
    也标在「TTM PE」格上：当前 TTM 窗口的营业外收支 / 有效税率偏离自身常态，还原后
    GAAP PE 偏离超过 ONETIME_IMPACT（gaap_onetime / onetime_reading）。这时 GAAP 那组
    整组换成还原口径（≈ 标记、网页上分位格加斜纹）：当前值和历史逐窗用同一公式扣除
    一次性项后再算分位（clean_band），原值进脚注 / 悬停。
  下财年修正(30天) —— yfinance eps_revisions 的 +1y 行：近 30 天上调 / 下调下财年 EPS
    预期的分析师家数，加 eps_trend 的一致预期较 30 天前（两头为正报百分比；亏损或穿零报
    绝对值 a→b——−1.00→−0.50 是减亏，算百分比却是 −50%）。只做展示，未经回测、不进打分；
    快照只在 watchlist-scanner 存一份（data/eps_revisions.csv），这里不另存。
  ↓ —— 标在「下财年 PE」格上：家数和幅度同时朝下（30 天下调 ≥ REV_MIN_DOWN 家且多于上调，
    且一致预期较 30 天前下降）= 分母在被下修，下财年 PE 偏低、便宜得不实。只看家数会误标：
    2026-10-11 实跑 TSLA ↑1/↓4 但一致预期 +1.1%，RKLB ↑2/↓6 但亏损在收窄。下财年 PE 为空
    （亏损）不标——没有「便宜」可言。与 ⚠（本财年预期的一次性判据）是两个独立标记。
  ʸ —— 外国发行人（20-F，无季度 XBRL，TSM/ASML）：TTM PE 这组的分子换成 Yahoo 季度 EPS（币种逐年
    判定：美元或本币，本币按当日汇率换美元），经 20-F 年度 EPS 逐年核对（foreign_band.py）。整条带同一来源，不与 SEC 季度数拼接；只在外国发行人
    形态启用，取数失败不换源。营业线那组仍为 n/a（Yahoo 无季度营业利润长历史）。
  ADS 和分拆 —— 按 10-Q 申报、在美国以 ADS 交易的公司（ONC 1 ADS = 13 股），每股数折成每 ADS；分拆日
    之前的各季按 Yahoo 调低旧股价的同一比例折算（pe_band.ads_ratio / split_parts），脚注里说明。
    自算的 TTM PE、P/S 和 Yahoo 的差 MISMATCH 倍以上时加一句提醒：多半是每股数的口径不对。
  EPS 下修压力测试（三列，2026-12）—— 周期股看峰值 PE 会上当：利润在顶部时 PE 最便宜。
    隐含下修 = 1 − 收盘 ÷ (TTM EPS × 近 3 年 P25)：现价相当于 EPS 已经下修了多少、再给历史
    偏低的倍数（「无」= 现价高于 EPS 不变 × P25）。EPS−30/−50% 价 = TTM EPS × (1−c) × 近 3 年
    P10——盈利真下修时高成长溢价通常一起消失，所以用 P10 不用 P25；对卖 put 是「一次正常
    周期下行后」的参照价。营业利润最大回撤 = SEC 年报营业利润从正峰值起的最大跌幅（转亏 =
    跌穿零），判断 30–50% 的下修对这只票现不现实（半导体真转亏过，必需消费品 10–30%）。
    EPS 与带子同口径（一次性项还原过的行用还原后的 EPS 与 clean 带）；† 行不给。
    带子是 trailing 口径：高成长股的 P25/P10 里仍含增长溢价，读数偏乐观。
  分位与前瞻 PE 回答的是两个问题（历史位置 vs 预期兑现后的倍数），要一起读。
"""
import argparse
import csv
import json
import math
import os
import sys
import time
import tomllib
import traceback
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT))
import pe_band as pb  # noqa: E402
import foreign_band as fb  # noqa: E402
from ref_table import (fetch_consensus, fy_labels, next_year, one_time_warning,  # noqa: E402
                       year_labels)
from app.core import heartbeat, pe_watchlist  # noqa: E402
from app.core.edgar import contact_email  # noqa: E402

# 手机的默认名单（SCANNER_DIR 和手机接口认同一个变量）。网页这张表的票单是 pe_watchlist.path()
SCANNER_WATCHLIST = (Path(os.environ.get("SCANNER_DIR") or ROOT.parent / "watchlist-scanner")
                     / "watchlist.toml")
OUT_DIR = ROOT / "reports" / "pe_rank"
STALE_DAYS = 7    # 带子末点落后最新收盘超过这么多天 = 当前窗口被剔
MIN_DAYS = 250    # 与 pe_band 的 thin_coverage 同一门槛（约一个财年的交易日）
MISMATCH = 3      # 自算的倍数是 Yahoo 的这么多倍（或这么多分之一）就提醒：一次性项拉不出这么大的差
SKIP_KINDS = ("etf", "index")
METRICS = (("gaap", "eps", "pe_trailing"), ("op", "opeps", "peop_trailing"),
           ("ps", "rps", "ps_trailing"))
METRIC_NAMES = {"gaap": "TTM PE", "op": "营业线 PE", "ps": "P/S"}
# 高成长时 TTM 分位偏低的提示：下财年 EPS 预期增速 ≥ HG_GROWTH 且 TTM 分位 < HG_RANK。
# 盈利涨得比股价快，TTM PE 一路往下走，分位低主要来自分母变大（NVDA 12/04：增速 72%、P0），
# 不等于「历史级别的便宜」。只做提示，不改任何数
HG_GROWTH, HG_RANK = 0.40, 10
ET = ZoneInfo("America/New_York")
# GAAP TTM 窗口的一次性成分（gaap_onetime）
PRETAX_TAGS = pb.PRETAX_TAGS
TAX_TAGS = ["IncomeTaxExpenseBenefit"]
ONETIME_BASE_Q = 12   # 常态 = 截至窗口末 12 季的中位：窗口 4 季全畸变也拖不动
ONETIME_MIN_Q = 8
ONETIME_IMPACT = 0.10
# 下财年修正 ↓：30 天下调家数下限（还须多于上调，且一致预期较 30 天前下降——家数与幅度
# 两个都要，见文件头的 TSLA/RKLB）。拍的数、未经回测，只决定标不标，不进任何打分
REV_MIN_DOWN = 5
# (我们的键, Yahoo 列名小写)：upLast7days 小写 d、downLast7Days 大写 D，Yahoo 不统一
REV_FIELDS = (("up30", "uplast30days"), ("down30", "downlast30days"))
TREND_FIELDS = (("eps", "current"), ("eps_30d", "30daysago"))


def us_market_open(now=None):
    """美股常规时段（周一至五 9:30–16:00 ET，不计节假日）。"""
    t = (now or datetime.now(ET)).astimezone(ET)
    return t.weekday() < 5 and (9, 30) <= (t.hour, t.minute) < (16, 0)


def one_time_flag(trend):
    """ref_table 的一次性判据命中 -> {j0, j1}（本/下财年一致预期 90 天变动），否则 None。
    判据复用，文案不复用（那边的建议是钉 overrides，这张表不适用）。"""
    if not one_time_warning(trend):
        return None
    j0, j1 = (trend[p]["current"] / trend[p]["90daysAgo"] - 1 for p in ("0y", "+1y"))
    return {"j0": j0, "j1": j1}


def one_time_note(flag):
    return (f"本财年一致预期 90 天内 {flag['j0']:+.0%}、下财年仅 {flag['j1']:+.0%}——"
            "疑似一次性收益进了预期，本财年 PE 偏低不可信，看下财年")


# ---- 下财年分析师修正（逻辑照 watchlist-scanner revisions.py，不跨仓库 import）----

class EmptyRevisions(Exception):
    """个股拿到空表：ETF/指数没有 earningsTrend 模块，Yahoo 404 后 yfinance 吞掉异常、
    返回空表——个股遇到多半是取数失败被吞了，不能当成「没有修正」。"""


def _num(v):
    """表格单元 -> float；NaN / None / 非数字 -> None。"""
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _period_row(df, period, fields):
    """DataFrame（index = period）的一行 -> {我们的键: 值}，列名按小写比对；没有这行 -> {}。"""
    if df is None or getattr(df, "empty", True) or period not in df.index:
        return {}
    cols = {str(c).lower(): c for c in df.columns}
    row = df.loc[period]
    return {k: _num(row[cols[src]]) if src in cols else None for k, src in fields}


def parse_revisions(rev_df, trend_df):
    """eps_revisions / eps_trend 两张表 -> 下财年（+1y）{up30, down30, eps, eps_30d}。纯函数。
    缺上调 / 下调家数 -> None（调用方当取不到）；只缺一致预期时照给家数，变动留空。"""
    rev = _period_row(rev_df, "+1y", REV_FIELDS)
    if rev.get("up30") is None or rev.get("down30") is None:
        return None
    out = {k: int(round(v)) for k, v in rev.items()}
    out.update(dict.fromkeys(k for k, _ in TREND_FIELDS))
    out.update(_period_row(trend_df, "+1y", TREND_FIELDS))
    return out


def fetch_revisions(t, tk=None):
    """联网：两张表来自 earningsTrend 模块，yfinance 按 Ticker 实例缓存。tk = collect 里与
    fetch_consensus 共用的实例：一致预期已经把这个模块拉下来了，这里不再发请求。
    取不到抛异常，空表也算（EmptyRevisions）。"""
    if tk is None:
        import yfinance as yf
        tk = yf.Ticker(t)
    rev = parse_revisions(tk.eps_revisions, tk.eps_trend)
    if rev is None:
        raise EmptyRevisions("Yahoo 返回空表（无覆盖或取数失败）")
    return rev


def revisions(t, tk=None, fetch=fetch_revisions):
    """一只票的下财年修正 -> dict，取不到 -> {"err": 原因}。不抛：这一列缺了只显示「—」，
    不拖垮整张表。"""
    try:
        return fetch(t, tk)
    except Exception as e:  # noqa: BLE001
        msg = str(e).splitlines()[0][:80] if str(e) else ""
        if isinstance(e, EmptyRevisions):
            return {"err": msg}
        return {"err": f"{type(e).__name__}: {msg}" if msg else type(e).__name__}


def revised_down(rev):
    """家数和幅度同时朝下 -> True。纯函数。

    幅度看一致预期 EPS 较 30 天前的方向（current < 30daysAgo）：两头为正时等价于百分比 < 0；
    亏损股 −0.09→−0.07 是减亏（current 更大），不会被当成下修。"""
    if not rev or "err" in rev:
        return False
    cur, ago = rev.get("eps"), rev.get("eps_30d")
    if cur is None or ago is None:
        return False
    return rev["down30"] >= REV_MIN_DOWN and rev["down30"] > rev["up30"] and cur < ago


def consensus_change(rev):
    """一致预期较 30 天前：两头为正 -> 百分比，否则（亏损 / 穿零）-> 绝对值 a→b。纯函数。"""
    cur, ago = rev.get("eps"), rev.get("eps_30d")
    if cur is None or ago is None:
        return None
    s = f"{(cur / ago - 1) * 100:+.1f}%" if cur > 0 and ago > 0 else f"{ago:.2f}→{cur:.2f}"
    return s.replace("-", "−")


def revision_cell(rev):
    """「下财年修正(30天)」格：↑2/↓15 · −1.5%。ETF / 无覆盖 / 取数失败 / 旧结果没有这项 -> —。"""
    if not rev or "err" in rev:
        return "—"
    s = f"↑{rev['up30']}/↓{rev['down30']}"
    chg = consensus_change(rev)
    return f"{s} · {chg}" if chg else s


def revision_note(rev):
    return (f"下财年 30 天 {revision_cell(rev)}——分母在被下修，下财年 PE 偏低、便宜得不实"
            f"（家数与幅度同向才标：下调 ≥{REV_MIN_DOWN} 家且多于上调、一致预期较 30 天前下降；"
            "未经回测，只做提示）")


def apply_revisions(row, rev):
    """修正读数挂到行上（不联网）：取不到进脚注；家数和幅度同时朝下、且下财年 PE 有值
    -> fwd.fy2_down（「下财年 PE」格的 ↓）+ 脚注。与 fwd.fy1_suspect（⚠）各管各的格子。"""
    row["rev"] = rev
    fw = row.setdefault("fwd", {})
    if "err" in rev:
        row["notes"].append(f"下财年修正取不到：{rev['err']}")
    elif revised_down(rev) and fw.get("fy2_pe") is not None:
        fw["fy2_down"] = True
        row["notes"].append(revision_note(rev))


def _onetime_series(facts):
    """gaap_onetime 用到的四条季度序列，一次取好供逐窗复用。税前、税、营业利润都随剥离重述，
    三者不在同一段口径里的季不用（HON 剥离两次，各季重述到哪一次并不一样）。"""
    rev_br = pb.revenue_rows(facts)[2]
    hints = {b["filed"] for b in rev_br}
    op = pb.op_income_rows(facts)[1]
    op_br = pb.flow_rows(facts, pb.OP_TAGS, hints=hints)[2] or rev_br
    (_, pt, pt_br), (_, tx, tx_br) = (pb.flow_rows(facts, t, hints=hints)
                                      for t in (PRETAX_TAGS, TAX_TAGS))
    pt = {k: r for k, r in pt.items() if k not in op or pb.same_basis(r, pt_br, op[k], op_br)}
    tx = {k: r for k, r in tx.items() if k not in pt or pb.same_basis(r, tx_br, pt[k], pt_br)}
    return pb.net_income_rows(facts, hints)[1], pt, tx, op


def _onetime_at(S, ttm_end, impact):
    ni, pt, tx, opq = S
    keys = [k for k in sorted(pt) if k <= ttm_end and k in opq and k in tx][-ONETIME_BASE_Q:]
    win = keys[-4:]
    if (len(keys) < ONETIME_MIN_Q or win[-1] != ttm_end or any(k not in ni for k in win)
            or (date.fromisoformat(win[-1]) - date.fromisoformat(win[0])).days > 300):
        return None
    below = {k: pt[k]["val"] - opq[k]["val"] / (1 - pb.OP_TAX) for k in keys}
    base = median(below.values())
    excess = sum(below[k] - base for k in win)
    pre, tax, n = (sum(s[k]["val"] for k in win) for s in (pt, tx, ni))
    etrs = [tx[k]["val"] / pt[k]["val"] for k in keys if pt[k]["val"] > 0]
    if len(etrs) < ONETIME_MIN_Q or pre <= 0 or n <= 0:
        return None
    etr_n = median(etrs)
    clean = n + tax - excess - etr_n * (pre - excess)
    ratio = n / clean if clean > 0 else None
    if ratio is not None and abs(ratio - 1) <= impact:
        return None
    return {"ttm_end": ttm_end, "excess": excess, "base_q": base, "pretax": pre,
            "etr": tax / pre, "etr_norm": etr_n, "ratio": ratio}


def gaap_onetime(facts, ttm_end, impact=ONETIME_IMPACT):
    """GAAP TTM 窗口（截至 ttm_end 的四季）里营业线以下 / 税项的一次性成分 -> dict 或 None。

    为什么不靠 pe_band 的畸变守卫：它只看净利自身的形状，单季偏离同窗中位季 > 1.25 倍
    才整窗剔。低于门槛的收益照样进窗口（AMZN Q3'25 $10.2B、Q1'26 $15.7B Anthropic
    重估，† 停住的「末个有效点」本身仍含这两笔）；往下偏离的上限是 −100%（净利归零），
    要转成实打实的亏损才够得着门槛（META Q3'25 OBBBA 一次性税费，净利 −86% 仍放行）。
    改剔窗门槛会让 GAAP 列整年停在旧点，还会撞零售 Q4 的季节性——所以不剔，直接读造成
    畸变的两个科目，还原成「营业外取常态、税率取常态」的口径：

      营业外 = 税前利润 − 营业利润；常态 = 截至窗口末 12 季的中位（每季营业外、季度税率）
      干净净利 = 净利 + 税 − 超常营业外 − 常态税率 × (税前 − 超常营业外)
      ratio = 净利 ÷ 干净净利；GAAP PE × ratio = 干净口径 PE（clean ≤ 0 时 None）

    常态只用截至该窗口末的季度，逐窗算不偷看未来，所以同一公式能拿来还原整段历史
    （clean_band）。税后、线以下的项目（少数股东、权益法）原样保留。|ratio − 1| ≤ impact
    返回 None；科目取不齐（金融股没有营业利润、外国发行人没有季度序列、窗口缺季）也返回
    None——宁可不标也不瞎标。纯函数（facts = companyfacts 的 us-gaap 节）。
    """
    return _onetime_at(_onetime_series(facts), ttm_end, impact)


def clean_band(series, ratios, key, x):
    """还原口径的分位：历史每个交易日的 PE × 它所用窗口的 ratio，当前值 x 在其中的秩。纯函数。

    只还原当前点、拿它去比没还原的历史是两种口径相比：GOOG/AMZN 近两年的 GAAP 历史本身
    就被股权重估压低，还原后的当前值去比它会系统性偏高（GOOG P88/P100/P99，营业线才
    P51/P73/P48）。所以历史逐窗用同一公式还原（_onetime_at 的常态只看窗口末之前，不偷看）。
    取不到 ratio 的窗口（早年季度不足 8 季、还原后亏损）那几天不进分布。
    series = compute_band(include_series=True) 的逐日记录（带 ttm_period）。"""
    pts = [(s["date"], s[key] * ratios[s["ttm_period"]]) for s in series
           if key in s and ratios.get(s.get("ttm_period"))]
    out = {"days": len(pts)}
    for n in (10, 5, 3):
        start = pb.years_ago(n).isoformat()
        sv = sorted(v for d, v in pts if d >= start)
        ok = len(sv) >= MIN_DAYS
        out[f"r{n}"] = pb.rank_of(sv, x) if ok else None
        if n == 3:
            out["p3"] = {q: pb.pctile(sv, q) for q in (10, 25, 50, 75, 90)} if ok else None
    return pb.blank_redundant_windows(out, min((d for d, _ in pts), default=None))


def onetime_reading(facts, g, b10, close, px_date, key="pe_trailing"):
    """GAAP 读数 g -> 还原口径 dict（pe / asof / clean 分位）或 None。纯函数。

    † 行（当前窗口被 pe_band 剔了）优先还原**最新公布的那扇窗口**（latest_window）、用当前收盘：
    显示的末个有效点是旧窗口 × 旧价格（AMZN 7/30），拿它还原会差出一个季度和两个月的
    股价（AMZN 35.3x vs 最新窗口 33.9x、GOOG 33.6x vs 31.5x）。最新窗口还原不出偏离
    （畸变在营业线以内，这里管不到）才退回旧点——旧点本身也可能含门槛下的一次性项；这时 asof
    是旧点那天，表上照样标 †（stale_since）。最新窗口是亏损的（loss_end）不还原：更早的窗口
    再干净也不是现在（COIN 曾拿两季之前的窗口算出 48 倍）。
    b10 带 series 时附 clean（clean_band），否则只给还原后的 PE。"""
    if g.get("loss_end"):
        return None
    S = _onetime_series(facts)
    tries = []
    now = b10.get("latest_window")
    if not g["fresh"] and now and now["ttm_eps"] > 0:
        tries.append((now["period_end"], close / now["ttm_eps"], str(px_date)))
    tries.append((g["ttm_period"], g["pe"], g["date"]))
    for end, pe, asof in tries:
        ot = _onetime_at(S, end, ONETIME_IMPACT) if end else None
        if ot:
            break
    else:
        return None
    ot = dict(ot, pe=pe * ot["ratio"] if ot["ratio"] else None, asof=asof)
    if ot["pe"] and "series" in b10:
        ends = {s.get("ttm_period") for s in b10["series"]} - {None}
        ratios = {e: (r or {}).get("ratio") for e in ends for r in [_onetime_at(S, e, -1)]}
        ot["clean"] = clean_band(b10["series"], ratios, key, ot["pe"])
    return ot


def onetime_note(ot, g):
    """还原口径的脚注一句：一次性项明细 + 还原值 + 原值（表里这组显示的是还原口径）。"""
    def bn(v, plus=False):
        return f"{'−' if v < 0 else '+' if plus else ''}${abs(v) / 1e9:.1f}B"
    parts = []
    if abs(ot["excess"]) >= 0.03 * ot["pretax"]:
        parts.append(f"营业外超常 {bn(ot['excess'], True)}（税前，常态每季 {bn(ot['base_q'])}）")
    if abs(ot["etr"] - ot["etr_norm"]) >= 0.02:
        parts.append(f"有效税率 {ot['etr']:.0%}（常态 {ot['etr_norm']:.0%}）")
    adj = ("扣除后 TTM 亏损" if ot.get("pe") is None
           else f"扣除后约 {ot['pe']:.1f}x（{ot.get('asof') or '—'} 收盘）")
    raw = (f"{g['pe']:.1f}x" + ("" if g["fresh"] else f"†{g['date']}")
           + " · " + "/".join(_pc(g.get(k)) for k in ("r10", "r5", "r3")))
    return (f"TTM 窗口（至 {ot['ttm_end']}）疑含一次性项：{'；'.join(parts) or '营业外与税项合计'}"
            f"——{adj}。表中 GAAP 这组是还原口径（历史逐窗同样扣除后重算分位）；原值 {raw}")


def load_watchlist(path, tickers=None):
    """-> [(ticker, kind)]。--tickers 给了就按它（kind 仍从票单查，查不到当 stock）。
    .toml 按 scanner 的格式读，其余按 pe_watchlist 的一行一只读。"""
    wl = {}
    if Path(path).exists():
        if Path(path).suffix == ".toml":
            cfg = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("tickers", {})
            wl = {t: v.get("kind", "stock") for t, v in cfg.items()}
        else:
            wl = dict(pe_watchlist.read(Path(path)))
        if not wl and not tickers:
            raise SystemExit(f"票单 {path} 是空的")
    elif not tickers:
        raise SystemExit(f"找不到票单 {path}（用 --watchlist 指定，或 --tickers 直接给）")
    names = [t.strip().upper() for t in tickers.split(",") if t.strip()] if tickers else list(wl)
    return [(t, wl.get(t, "stock")) for t in names]


def summarize(b10, b5, last_px_date, key):
    """两条带（10y/5y，trailing）-> 当前值与三个窗口的分位。纯函数。

    b5 可为 None（5 年窗口样本不足时 compute_band 抛错）；b5 需带 series。
    fresh = 读数说的是现在：末点离最新收盘不超过 STALE_DAYS，而且用的就是最新公布的那扇窗口
    （新一扇被剔的话，哪怕公布才两天，旧窗口的 PE 也不算现在的）。
    最新窗口合计不为正：pe / eps / 分位全空，loss_end = 它截至哪天；date 留着，是上一次有 PE 的日子。"""
    cur = b10["current"]
    x = cur[key]
    r10 = None if b10["thin_coverage"] else pb.rank_of(b10["_sorted"], x)
    r5 = r3 = p3 = None
    if b5 is not None:
        if not b5["thin_coverage"]:
            r5 = pb.rank_of(b5["_sorted"], x)
        start3 = pb.years_ago(3).isoformat()
        sv3 = sorted(s[key] for s in b5["series"] if s["date"] >= start3)
        if len(sv3) >= MIN_DAYS:
            r3 = pb.rank_of(sv3, x)
        p3 = (b5.get("recent") or {}).get("pctiles")
    lag = (last_px_date - date.fromisoformat(cur["date"])).days
    now = b10.get("latest_window")
    moved = bool(now) and now["period_end"] != cur.get("ttm_period")
    series = b10.get("series")
    first = (b10.get("span") or {}).get("start") or (series[0]["date"] if series else None)
    m = pb.blank_redundant_windows({"pe": x, "date": cur["date"],
            "fresh": lag <= STALE_DAYS and not moved,
            # 当前窗口的 TTM 每股分母（GAAP 带 = 稀释 EPS）：EPS 下修压力测试（bear_reading）要用
            "eps": cur.get("ttm_eps"),
            "ttm_period": cur.get("ttm_period"), "days10": b10["days"],
            "thin": b10["thin_coverage"], "r10": r10, "r5": r5, "r3": r3, "p3": p3}, first)
    if moved and now["ttm_eps"] <= 0:
        m.update(pe=None, eps=None, r10=None, r5=None, r3=None, loss_end=now["period_end"])
    return m


def stale_since(m, px_date):
    """这组读数停在哪天（ISO）；说的是现在就返回 None。纯函数。
    † 行除非已经拿最新窗口 × 当天收盘还原过（onetime.asof = 价格日），都算停住的。网页（watchlist.js
    的 staleSince）和概况卡 / 手机（ticker_card_service._stale）各有一份同样的判断。"""
    if m.get("fresh") is not False:
        return None
    asof = m["onetime"].get("asof") if m.get("onetime") else m.get("date")
    return None if asof is None or str(asof) == str(px_date) else str(asof)


def band_reading(t, email, inputs, metric, key, last_px_date, series=False):
    try:
        b10 = pb.compute_band(t, email, 10, "trailing", metric=metric, inputs=inputs,
                              include_series=series)
    except RuntimeError as e:
        return {"err": str(e).splitlines()[0][:100]}, None
    try:
        b5 = pb.compute_band(t, email, 5, "trailing", include_series=True,
                             metric=metric, inputs=inputs)
    except RuntimeError:
        b5 = None
    return summarize(b10, b5, last_px_date, key), b10


def fy1_end_of(last_fy_end):
    """Yahoo lastFiscalYearEnd（ISO）-> 本财年（0y）的截止日 = 上个财年截止 + 1 年。纯函数。"""
    return next_year(date.fromisoformat(last_fy_end)) if last_fy_end else None


def _ok(v):
    return isinstance(v, (int, float)) and math.isfinite(v)


def forward(close, cons, fy1_end=None, asof=None):
    """收盘 ÷ 一致预期 -> 本财年/下财年 PE、下财年区间、未来 12 个月 PE、EPS 增速。纯函数。

    预期 ≤0 或 NaN（NaN 比较恒假）的 PE 记 None；区间两端方向相反：
    预期最高的分析师给出最低的 PE。
    未来 12 个月（NTM）EPS = w × 本财年 + (1 − w) × 下财年，w = 本财年还剩的年份比例
    （asof 到本财年截止的天数 ÷ 365.25，夹在 0–1），与 FactSet forward 12M 同一口径。
    各家财年截止月份不同，本财年 PE 没法横比（12 月结账的 12 月份几乎等于 TTM），NTM 可以。
    EPS 增速 = 下财年 ÷ 本财年 − 1，两期都为正才算（穿零的百分比没有意义）。"""
    pe = lambda eps: close / eps if eps is not None and eps > 0 else None  # noqa: E731
    out = {}
    for k in ("fy1", "fy2"):
        c = cons.get(k)
        if c:
            out[f"{k}_eps"], out[f"{k}_pe"], out[f"{k}_n"] = c["avg"], pe(c["avg"]), c["n"]
    f1, f2 = out.get("fy1_eps"), out.get("fy2_eps")
    if _ok(f1) and _ok(f2):
        if f1 > 0 and f2 > 0:
            out["growth"] = f2 / f1 - 1
        if fy1_end and asof:
            w = min(1.0, max(0.0, (fy1_end - asof).days / 365.25))
            out["ntm_eps"] = w * f1 + (1 - w) * f2
            out["ntm_pe"], out["ntm_w1"] = pe(out["ntm_eps"]), w
    c2 = cons.get("fy2")
    if c2:
        out["fy2_pe_lo"] = pe(c2["high"])
        out["fy2_pe_hi"] = pe(c2["low"])
        # NaN（无预期）不算亏损：NaN <= 0 恒假，区间上沿留「—」
        out["fy2_low_nonpos"] = c2["low"] <= 0
    return out


FY1_OT_TOL = 0.35


def fy1_onetime(gaap, close, fw, fy1_end):
    """本财年一致预期是否含 TTM 里那笔一次性项 -> {"ps", "fy1_adj", "growth_adj"} 或 None。纯函数。

    AMZN 2026：TTM 含 +$64B 营业外重估收益，分析师的 FY2026 预期（12.80）照单全收，FY2027
    （10.69）不含，于是「EPS 增速」算出 −16%，实际扣掉后约 +26%。
    每股一次性 = 含一次性的 TTM EPS − 扣除后的 TTM EPS（还原口径：clean = 收盘 ÷ 扣除后 PE，
    含一次性 = clean × ratio）。三个条件都成立才扣，宁可不扣也不错扣：
    - TTM 窗口末落在本财年后半段（TTM 四季里至少一半属于本财年。COHR 6 月财年：TTM 至 9 月只有
      一季在 FY2027，一次性大概率在上财年）；
    - 本财年预期离「含一次性」比离「扣除后」近——预期常是调整后口径，本来就不含（GOOG 2026：
      含一次性 TTM 19.2、扣除后 11.4，FY2026 预期 12.9，不扣）；
    - 本财年预期和含一次性的 TTM 相差 < FY1_OT_TOL（高增长时预期离两者都远，「近」没有意义）。"""
    ot = (gaap or {}).get("onetime") or {}
    f1, f2 = (fw or {}).get("fy1_eps"), (fw or {}).get("fy2_eps")
    pe, ratio, end = ot.get("pe"), ot.get("ratio"), ot.get("ttm_end")
    if not (_ok(f1) and _ok(f2) and pe and pe > 0 and ratio and end and close and fy1_end):
        return None
    e = date.fromisoformat(str(end))
    if not fy1_end - timedelta(days=183) <= e <= fy1_end:
        return None
    clean = close / pe
    ps = clean * ratio - clean
    gross = clean + ps
    if abs(f1 - gross) >= abs(f1 - clean) or not gross or abs(f1 - gross) / abs(gross) >= FY1_OT_TOL:
        return None
    adj = f1 - ps
    return {"ps": ps, "fy1_adj": adj,
            "growth_adj": f2 / adj - 1 if adj > 0 and f2 > 0 else None}


def growth_flag(row):
    """下财年 EPS 预期增速 ≥ HG_GROWTH 且 TTM 分位（还原口径优先，10y 缺就退 5y、3y）
    < HG_RANK -> {"growth", "rank"}，否则 None。纯函数。"""
    fw = row.get("fwd") or {}
    # 本财年预期含一次性项（fy1_onetime）时用扣除后的增速
    g = (fw.get("fy1_onetime") or {}).get("growth_adj", fw.get("growth"))
    m = row.get("gaap") or {}
    if g is None or g < HG_GROWTH or "err" in m:
        return None
    # 当前读数要是今天的：没还原的看 fresh（† = 显示的是旧的末个有效点，拿旧分位配今天的增速会误导）；
    # 还原口径是按当天收盘重算的（onetime.asof），不受原始带 fresh 的影响
    if m.get("onetime"):
        # collect() 里 px_date 是 date，读回来的 JSON 里是字符串：统一成 ISO 字符串再比
        if str(m["onetime"].get("asof")) != str(row.get("px_date")):
            return None
        src = m["onetime"].get("clean") or {}
    else:
        if not m.get("fresh"):
            return None
        src = m
    r = next((src.get(k) for k in ("r10", "r5", "r3") if src.get(k) is not None), None)
    if r is None or r >= HG_RANK:
        return None
    return {"growth": g, "rank": r}


BEAR_CUTS = (0.30, 0.50)   # EPS 下修压力测试的两档
BEAR_IMPLIED_Q = 25        # 「现价已隐含的下修」用近 3 年带的 P25 倍数
BEAR_PRICE_Q = 10          # 下修后价格用 P10 倍数：盈利真下修时高成长溢价通常一起消失


def op_max_drawdown(annual):
    """年度营业利润 {期末: {"val"}} -> 历史最大回撤 {"dd", "peak", "trough"} 或 None。纯函数。

    从正的峰值算起（峰值 ≤ 0 没有「回撤」可言）；dd < −1 = 跌穿零、转为营业亏损。
    用营业利润不用净利：净利的最大回撤多半是营业线以下的一次性项（KO 2010 的 CCE 重估、
    MO 2016 的百威英博换股、GOOG 2017 的税改），不代表业务本身会跌多深。"""
    peak = pk = None
    best = None
    for end, r in sorted(annual.items()):
        v = r["val"]
        if peak is None or v > peak:
            peak, pk = v, end
        elif peak > 0:
            dd = v / peak - 1
            if best is None or dd < best["dd"]:
                best = {"dd": dd, "peak": pk, "trough": end}
    return best if best and best["dd"] < 0 else None


OP_DD_TAGS = ("OperatingIncomeLoss", "ProfitLossFromOperatingActivities")   # US GAAP / IFRS


def op_annual_for_dd(inputs):
    """回撤用的年度营业利润 {期末: {"val"}}。

    候选 1：pe_band.op_income_rows（只认美元，会补推导年份；整体 ×(1−21%)，比值不受影响）。
    候选 2：按币种直接取年度行（20-F 外国发行人：TSM 新台币、ASML 欧元、IFRS 标签）——
    facts 与 facts_alt（另一套 taxonomy，换过准则的发行人历史分在两边）同币种合并、
    同一期末取 filed 较新的那条；不同币种不混成一条序列。
    回撤是比值、与币种无关：取年度行最多的候选，并列时美元优先、再按币种代码，结果稳定。
    取不到 -> {}。"""
    cands = [(pb.op_income_rows(inputs["facts"])[0], "USD")]
    by_unit = {}
    for f in (inputs.get("facts") or {}, inputs.get("facts_alt") or {}):
        units = {u for t in OP_DD_TAGS for u in ((f.get(t) or {}).get("units") or {})}
        for u in units:
            merged = by_unit.setdefault(u, {})
            for end, r in pb.pick(f, list(OP_DD_TAGS), "annual", {u}).items():
                if end not in merged or r["filed"] > merged[end]["filed"]:
                    merged[end] = r
    cands += [(dict(sorted(r.items())), u) for u, r in by_unit.items()]
    rows, _ = max(cands, key=lambda c: (len(c[0]), c[1] == "USD", c[1]))
    return rows


def bear_reading(row):
    """EPS 下修压力测试 -> dict 或 None。纯函数。

    implied_cut = 1 − 收盘 ÷ (TTM EPS × 近 3 年 P25)：现价相当于 EPS 下修了多少、再给历史
    偏低的倍数。≤ 0 = 现价比「EPS 不变 × P25」还高，没有反映任何下修。
    px[c] = TTM EPS × (1 − c) × 近 3 年 P10：EPS 下修 c 后、倍数也落到历史低位时的价格。
    EPS 与带子同口径：一次性项还原过的行用还原后的 EPS 和 clean 带；† 行（当前窗口被剔、
    没还原）不给——旧窗口的 EPS 配今天的价格没有意义。"""
    m = row.get("gaap") or {}
    close = row.get("close")
    if "err" in m or not close:
        return None
    ot = m.get("onetime")
    if ot:
        p3 = (ot.get("clean") or {}).get("p3")
        if not ot.get("pe"):
            return None
        if str(ot.get("asof")) == str(row.get("px_date")):
            eps = close / ot["pe"]
        elif m.get("fresh") and m.get("eps") and ot.get("ratio"):
            # 当前窗口还原（带子末点与收盘差几天）：同一扇窗口的 EPS 按同一比例还原。
            # † 行退回旧窗口还原的不给——旧窗口 EPS 配今天的价格没有意义（#79 评审）
            eps = m["eps"] / ot["ratio"]
        else:
            return None
    else:
        if not m.get("fresh") or not m.get("pe"):
            return None
        p3 = m.get("p3")
        eps = m.get("eps") or close / m["pe"]
    if not p3 or eps <= 0:
        return None
    q = lambda k: p3.get(k, p3.get(str(k)))        # 读回来的 JSON 键是字符串
    lo, mid = q(BEAR_PRICE_Q), q(BEAR_IMPLIED_Q)
    if not lo or not mid:
        return None
    return {"eps": eps, "p_lo": lo, "p_mid": mid,
            "implied_cut": 1 - close / (eps * mid),
            "px": {str(c): eps * (1 - c) * lo for c in BEAR_CUTS}}


def _cut_txt(v):
    return f"−{v * 100:.0f}%" if v > 0 else "无"


def _bear_cells(row):
    b, d = row.get("bear"), row.get("op_dd")
    if not b:
        cells = ["—", "—"]
    else:
        cells = [_cut_txt(b["implied_cut"]),
                 "/".join(f"{b['px'][str(c)]:.0f}" for c in BEAR_CUTS)]
    if not d:
        cells.append("—")
    else:
        # 幅度始终显示：−112% 转亏 与 −300% 转亏 含义不同（跌穿零 = 谷底是营业亏损）
        cells.append(f"−{-d['dd'] * 100:.0f}%" + (" 转亏" if d["dd"] < -1 else "")
                     + f"({d['peak'][:4]}→{d['trough'][:4]})")
    return cells


def growth_note(hg):
    return (f"下财年 EPS 预期增长 {hg['growth'] * 100:.0f}%，盈利涨得比股价快：TTM 分位 "
            f"P{hg['rank']:.0f} 主要来自分母变大，不等于历史级别的便宜，看未来 12 个月 / 下财年 PE")


def consensus_in_usd(row, cons, trend, foreign=False):
    """一致预期折成美元 -> (cons, trend, 脚注或 None)。纯函数。

    Yahoo 的一致预期跟公告值同币种，外国发行人不一定是美元（ASML 是欧元：FY27 €56.43，
    直接拿美元收盘去除，下财年 PE 24.5x，折美元后 22.3x）。币种取外国发行人兜底判定的
    最新一季币种（row["gaap"]["xcheck"]["eps_ccy"]），按当日汇率（1 美元 = fx 本币）折算；
    美股 / 兜底判定为美元的原样返回。外国发行人但币种判定不了 -> 不出前瞻 PE（cons=None），
    不带着可能混币种的数往下算。"""
    g = row.get("gaap") or {}
    x = g.get("xcheck") if g.get("src") == "yahoo" else None
    if x is None:
        if foreign:
            return None, trend, "外国发行人的一致预期币种无从判定（Yahoo 季度兜底未出数），前瞻 PE 不出"
        return cons, trend, None
    ccy, fx = x.get("eps_ccy"), x.get("fx_now")
    if ccy == "USD":
        return cons, trend, None
    if ccy is None:
        return None, trend, "一致预期的币种判定不了（近几季的公告值和 20-F 都对不上），前瞻 PE 不出"
    if not fx:
        return None, trend, f"一致预期是 {ccy}、取不到当日汇率，前瞻 PE 不出"

    def cv(v):
        return v / fx if isinstance(v, (int, float)) and v == v else v
    cons = {k: {f: (cv(v) if f in ("avg", "low", "high") else v) for f, v in c.items()}
            for k, c in cons.items()}
    if trend:
        trend = {p: {c: cv(v) for c, v in d.items()} for p, d in trend.items()}
    return cons, trend, (f"一致预期为 {ccy}（Yahoo 与公告值同币种），按当日汇率 1 美元 = "
                         f"{fx:.4f} {ccy} 折成美元后再算本财年 / 下财年 PE")


def yahoo_info(t):
    import yfinance as yf
    try:
        i = yf.Ticker(t).info
    except Exception:
        return {}
    fye = i.get("lastFiscalYearEnd")
    # tPE 只做对账（Yahoo 的 GAAP TTM，一次性项全在里面）。PEG 已删，见 docs/lessons/valuation.md 2026-10-12
    # _num：盈利刚好是 0 时 Yahoo 回的是字符串 "Infinity"，不能直接拿去比大小，按没有数处理。
    # P/S 只在财报也是美元时用：市值是美元，营收是本币，Yahoo 直接相除，不折汇率
    return {"tpe": _num(i.get("trailingPE")),
            "ps": _num(i.get("priceToSalesTrailing12Months")) if i.get("financialCurrency") == "USD" else None,
            "last_fy_end": date.fromtimestamp(fye).isoformat() if fye else None}


def mismatch_note(row):
    """自算的 TTM PE、P/S 和 Yahoo 的差 MISMATCH 倍以上 -> 提醒一句，否则 None。纯函数。
    差几倍不会是一次性项，多半是每股数的口径不对：这家在美国挂的是 ADS，而换股比我们不知道；或者上市公司
    只占集团一部分股权，营收是全集团的、股数只是上市的那部分（IBKR 自算 5.2、Yahoo 20.0，VIRT 1.0 对 3.2）。
    2026-12-26 拿 62 家真实数据核对过：除了这两家，PE 的比值在 0.92–1.05、P/S 在 0.69–1.09。
    只比说的是现在的读数（stale_since），外国发行人那组本来就是 Yahoo 的数，不比。"""
    yh, out = row.get("yh") or {}, []
    for lbl, m, ref in (("TTM PE", row.get("gaap") or {}, yh.get("tpe")), ("P/S", row.get("ps") or {}, yh.get("ps"))):
        x = None if "err" in m or m.get("src") == "yahoo" or m.get("fresh") is False else m.get("pe")
        if x and x > 0 and ref and ref > 0 and not 1 / MISMATCH < x / ref < MISMATCH:
            out.append(f"{lbl} 自算 {x:.1f}、Yahoo {ref:.1f}")
    return (f"⚠ 和 Yahoo 差 {MISMATCH} 倍以上：{'；'.join(out)}。多半是每股数的口径不对（在美国挂的是 ADS、"
            "1 份不等于 1 股，或者上市公司只占集团一部分股权），先别用这个数") if out else None


def basis_notes(row, ads, spins):
    """每股数折算过的，说一句：ADS 换股比、近四季里的分拆。纯函数。
    spins = {"gaap" / "op" / "ps": 那组的 spin_in_ttm}。外国发行人那组是 Yahoo 每 ADR 的数，没有折算。"""
    out = []
    ours = [n for n, _, _ in METRICS if "err" not in row[n] and row[n].get("src") != "yahoo"]
    if ads != 1 and ours:
        out.append(f"1 ADS = {ads:g} 股普通股，每股盈利和营收已折成每 ADS")
    hit = [n for n in ours if spins.get(n) and row[n].get("fresh")]
    if hit:
        s = spins[hit[0]]
        out.append(f"{s['date']} 分拆过业务：{'、'.join(METRIC_NAMES[n] for n in hit)} 里分拆前的几季还含分出去的部分，"
                   f"按股价的调整比例（÷{s['ratio']:.3g}）折掉，是估计值；四季都在分拆之后就准了")
    return out


def last_close(hist):
    """最后一个有效收盘 -> (close, date)。纯函数。

    yfinance 的当天日线在 Yahoo 结算前会给出 Open/Volume 齐全、Close=NaN 的残行
    （2026-10-02 全表实测：10/01 行 Close 全 NaN）。直接取 iloc[-1] 会让 close 与
    全部前瞻 PE 变 NaN -> JSON null，网页 toFixed 直接抛。退回上一个有效收盘。"""
    px = hist["Close"].dropna()
    if px.empty:
        raise RuntimeError("yfinance 历史价没有有效收盘")
    return float(px.iloc[-1]), px.index[-1].date()


def why(e):
    """异常 -> 一行给人看的原因。没有文字的异常给类名（取第一行时不能再抛一次）。"""
    lines = str(e).strip().splitlines()
    return (lines[0] if lines else type(e).__name__)[:100]


def failed(row):
    """这一行是「这次没取到」（限流、断网、出错），过一会儿再试可能就有。
    ETF/指数和 SEC 本来就没有数的票（nodata）不算：再试也没有。纯函数。"""
    return "skip" in row and not row.get("nodata") and row.get("kind") not in SKIP_KINDS


def collect(t, kind, email):
    """一只票的全部读数（联网）。一票失败不拖垮整张表：什么异常都在这里变成一行
    {"ticker", "skip": 原因}，包括没料到的和 SystemExit（它不是 Exception 的子类）。
    SEC 本来就没有数的另带 nodata=True，见 failed()。"""
    if kind in SKIP_KINDS:
        return {"ticker": t, "kind": kind, "skip": ETF_SKIP}
    try:
        inputs = pb.load_inputs(t, email, 10)
        close, px_date = last_close(inputs["hist"])
    except pb.NoSecData as e:
        return {"ticker": t, "skip": why(e), "nodata": True}
    except (SystemExit, Exception) as e:
        return {"ticker": t, "skip": why(e)}
    try:
        return readings(t, email, inputs, close, px_date)
    except (SystemExit, Exception) as e:            # 没料到的（数据形状变了之类）：日志里留全
        traceback.print_exc()
        return {"ticker": t, "skip": f"计算出错：{why(e)}"}


def readings(t, email, inputs, close, px_date):
    """取到 SEC 数据和价格之后的部分：历史带、前瞻 PE、修正、压力测试、脚注。"""
    row = {"ticker": t, "notes": [], "close": close, "px_date": px_date}
    b10_eps, spins = None, {}
    for name, metric, key in METRICS:
        # GAAP 带要逐日序列：一次性项还原口径的分位要逐窗还原整段历史（clean_band）
        row[name], b10 = band_reading(t, email, inputs, metric, key, row["px_date"],
                                      series=metric == "eps")
        spins[name] = (b10 or {}).get("spin_in_ttm")
        if metric == "eps":
            b10_eps = b10
            ot = None if "err" in row[name] else onetime_reading(
                inputs["facts"], row[name], b10, row["close"], row["px_date"], key)
            if ot:
                row[name]["onetime"] = ot
                row["notes"].append(onetime_note(ot, row[name]))
    row["notes"] += basis_notes(row, pb.ads_ratio(t, inputs.get("dei")), spins)
    sym = pb.hyphenated(t)
    row["yh"] = yahoo_info(sym)
    import yfinance as yf
    # 一致预期与下财年修正共用一个实例：earningsTrend 按实例缓存，一只票只请求一次
    tk = yf.Ticker(sym)
    if "err" in row["gaap"] and fb.foreign_shape(inputs):
        # 外国发行人兜底：只认形态（ifrs / 有年无季），取数失败等其它原因照旧报错
        m = fb.foreign_reading(t, inputs, tk, row["px_date"], STALE_DAYS, MIN_DAYS)
        if "err" in m:
            row["notes"].append(m["err"])
        else:
            m["src_note"] = fb.source_note(m)
            row["gaap"] = m
            row["notes"].append(m["src_note"])
    odd = mismatch_note(row)
    if odd:
        row["notes"].insert(0, odd)
    try:
        cons, trend, _ = fetch_consensus(t, tk)
        cons, trend, note = consensus_in_usd(row, cons, trend, foreign=fb.foreign_shape(inputs))
        if note:
            row["notes"].append(note)
        row["fwd"] = (forward(row["close"], cons, fy1_end_of(row["yh"].get("last_fy_end")),
                              row["px_date"]) if cons is not None else {})
        adj = fy1_onetime(row["gaap"], row["close"], row["fwd"],
                          fy1_end_of(row["yh"].get("last_fy_end")))
        if adj:
            row["fwd"]["fy1_onetime"] = adj
        flag = one_time_flag(trend)
        if flag:
            row["fwd"]["fy1_suspect"] = flag
            row["notes"].append(one_time_note(flag))
    except (SystemExit, Exception) as e:   # fetch_consensus 取不到时 raise SystemExit
        row["fwd"] = {}
        row["notes"].append(f"一致预期取不到：{why(e)[:80]}")
    rev = revisions(t, tk)
    x = (row["gaap"].get("xcheck") or {}) if row["gaap"].get("src") == "yahoo" else {}
    if x.get("eps_ccy") not in (None, "USD") and x.get("fx_now") and "err" not in rev:
        # 家数和百分比与币种无关；亏损股显示的绝对值 a→b 要和前瞻 PE 同一币种
        rev = {k: (v / x["fx_now"] if k in ("eps", "eps_30d") and v is not None else v)
               for k, v in rev.items()}
    apply_revisions(row, rev)
    try:
        row["op_dd"] = op_max_drawdown(op_annual_for_dd(inputs))
    except Exception:                       # 压力测试是附加列，取不到不拖累整行
        row["op_dd"] = None
    row["bear"] = bear_reading(row)
    hg = growth_flag(row)
    if hg:
        row["fwd"]["hg_low"] = hg
        row["notes"].append(growth_note(hg))
    # 财年标签：Yahoo 的 lastFiscalYearEnd 覆盖所有票（XBRL 带缺席的 TSM/RKLB 也有），而且和一致预期
    # 同一天换年（出业绩那天），所以直接加一年、两年，不看今天：财年刚结束、业绩还没出的几周里，
    # 0y 仍是刚结束的那个财年（2026-10 的 AAPL、V；每年 1 月到 2 月中的所有 12 月结账公司）
    fy1_end = fy1_end_of(row["yh"].get("last_fy_end"))
    row["fy_labels"] = year_labels(fy1_end) if fy1_end else fy_labels(b10_eps or {})
    return row


def _f(v, d=1, suffix=""):
    if v is None:
        return "—"
    # 分母趋零（RKLB/SPCX 型）的四位数倍数没有信息量，只说明「极高」
    return f">999{suffix}" if v >= 1000 else f"{v:.{d}f}{suffix}"


def _pc(v):
    return "—" if v is None else f"P{v:.0f}"


def _dagger(m, px_date):
    """停住的读数后面标 † 和完整日期（停在哪一年是关键信息，只写月日会被当成今年的）。"""
    d = stale_since(m, px_date)
    return f"†{d}" if d else ""


def _band_cells(m, px_date=None):
    if "err" in m:
        return ["n/a", "—", "—", "—", "—"]
    ot = m.get("onetime")
    if ot:      # 还原口径：PE、三窗分位、近 3 年带全换成扣除一次性项后的同一口径（≈ 标记）
        c = ot.get("clean") or {}
        pe = "亏损⚠" if ot["pe"] is None else f"≈{ot['pe']:.1f}x⚠"
        rs, p3 = [c.get(k) for k in ("r10", "r5", "r3")], c.get("p3")
    else:
        pe = ("亏损" if m.get("loss_end")
              else f"{m['pe']:.1f}x" + ("ʸ" if m.get("src") == "yahoo" else ""))
        rs, p3 = [m["r10"], m["r5"], m["r3"]], m["p3"]
    if not m.get("loss_end"):
        pe += _dagger(m, px_date)
    b = "—" if not p3 else f"{p3[10]:.0f}/{p3[50]:.0f}/{p3[90]:.0f}"
    return [pe] + [_pc(v) for v in rs] + [b]


def _fwd_cells(fw):
    if not fw:
        return ["—", "—", "—", "—"]
    lo, hi = fw.get("fy2_pe_lo"), fw.get("fy2_pe_hi")
    if "fy2_pe_lo" not in fw:
        rng = "—"
    elif fw.get("fy2_low_nonpos"):
        rng = f"{_f(lo)}–含亏损"
    else:
        rng = f"{_f(lo)}–{_f(hi)}"
    # NTM 权重 w = 0 时就是下财年，不含可疑的本财年预期，不标 ⚠
    ntm = _f(fw.get("ntm_pe"), suffix="x") + (
        "⚠" if fw.get("fy1_suspect") and (fw.get("ntm_w1") or 0) > 0 else "")
    fy2 = _f(fw.get("fy2_pe"), suffix="x") + ("↓" if fw.get("fy2_down") else "")
    g = fw.get("growth")
    adj = fw.get("fy1_onetime")
    if adj:                 # 本财年预期含一次性项：显示扣除后的增速，≈ 与 TTM 列的还原口径同一记号
        ga = adj.get("growth_adj")
        gs = "—" if ga is None else "≈" + f"{ga * 100:+.0f}%".replace("-", "−") + "⚠"
    else:
        gs = "—" if g is None else f"{g * 100:+.0f}%".replace("-", "−")
    return [ntm, fy2, rng, gs]


OP_DIVERGE = 20     # 营业线与 GAAP 的 10 年分位差 ≥ 这么多个百分点才提示（KO、MO 型）


def op_divergence(row):
    """GAAP（还原口径优先）与营业线的 10 年分位差（营业线 − GAAP），差不到 OP_DIVERGE、
    缺数、或者任意一边停在旧日期时 None。纯函数。"""
    g, o = row.get("gaap") or {}, row.get("op") or {}
    if stale_since(g, row.get("px_date")) or stale_since(o, row.get("px_date")):
        return None
    src = (g["onetime"].get("clean") or {}) if g.get("onetime") else g
    a, b = src.get("r10"), o.get("r10")
    if a is None or b is None or abs(b - a) < OP_DIVERGE:
        return None
    return b - a


def _op_cell(row):
    m = row.get("op") or {}
    if "err" in m:
        return "n/a"
    if m.get("loss_end"):
        return "亏损"
    d = op_divergence(row)
    return (_f(m.get("pe"), suffix="x") + _dagger(m, row.get("px_date"))
            + ("" if d is None else f"≠P{m['r10']:.0f}"))


def _hg(cells, row):
    """高成长分位提示 ⇡ 标在 TTM PE 格上（与网页同位置）。"""
    if (row.get("fwd") or {}).get("hg_low"):
        cells = [cells[0] + "⇡"] + cells[1:]
    return cells


def _ps_cell(m, px_date=None):
    if not m or "err" in m:
        return "—"
    r = m.get("r10")          # 只标 10 年分位（脚注口径）；10 年样本不足就不标，不拿 5 年冒充
    return _f(m.get("pe"), suffix="x") + ("" if r is None else f"·P{r:.0f}") + _dagger(m, px_date)


HEADER = ["票", "收盘", "TTM PE", "10y", "5y", "3y", "3y P10/50/90", "营业线 PE",
          "未来12个月 PE", "下财年 PE", "下财年区间", "EPS 增速", "下财年修正(30天)", "下财年",
          "P/S", "Yahoo tPE", "隐含下修", "EPS−30/−50% 价", "营业利润最大回撤"]


INTRADAY_NOTE = "⚠ 运行时美股在盘中：「收盘」列是盘中价，分位与前瞻 PE 随之浮动"
ETF_SKIP = "ETF/指数：SEC 没有 EPS"


def skipped_line(rows):
    """不进表格的票汇成一行（按原因分组）；没有则 None。ETF/指数和取数失败的票
    一整行全是「—」没有信息量，还把真正要看的行挤开。纯函数。"""
    groups = {}
    for r in rows:
        if "skip" in r:
            groups.setdefault(r["skip"], []).append(r["ticker"])
    if not groups:
        return None
    return "未纳入：" + "；".join(f"{'、'.join(ts)}（{why}）" for why, ts in groups.items())


def render(rows, asof, intraday=False):
    """-> (markdown 全文, 脚注列表)。纯函数。"""
    md = [f"# Watchlist PE 分位 · {asof}", "",
          "TTM PE 与分位 = SEC XBRL 已公告 TTM EPS × yfinance 收盘（pe_band trailing）；"
          "营业线 PE = P/NOPAT（市值 ÷ 营业利润×(1−21%)），≠Pxx = 它的 10 年分位和 GAAP 差 "
          f"≥{OP_DIVERGE} 个百分点；"
          "P10/50/90 = 近 3 年 10%/一半/90% 的交易日 PE 低于该值；"
          "† = 当前窗口被剔，显示末个有效点（后面是它的日期）；亏损 = 最近四季合计亏损，没有 PE；未来 12 个月 / 下财年 PE = 收盘 ÷ yfinance 一致预期"
          "（未来 12 个月 = 本财年与下财年按剩余月份加权；Yahoo forwardPE = 下财年列，不是 NTM）；"
          "EPS 增速 = 下财年 ÷ 本财年预期 − 1；⇡ = 增速 ≥40% 且 TTM 分位 <P10（分位低来自盈利涨得快）；P/S = 市值 ÷ TTM 营收，·Pxx 为 10 年分位；"
          "⚠ = 疑含一次性项（本财年预期 / "
          "GAAP TTM 窗口的营业外与税项，见脚注的还原值）；"
          "下财年修正 = 近 30 天上调/下调下财年 EPS 预期的分析师家数 · 一致预期较 30 天前"
          "（亏损股报绝对值），只做展示、未经回测；"
          f"↓ = 分母在被下修（下调 ≥{REV_MIN_DOWN} 家且多于上调、一致预期下降，两个都要）；"
          "Yahoo tPE = Yahoo 的 GAAP TTM PE，只做对账（和 TTM 原值差很多 = 有一次性项）；"
          f"隐含下修 = 1 − 收盘 ÷ (TTM EPS × 近 3 年 P{BEAR_IMPLIED_Q})，现价相当于 EPS 已下修多少"
          f"（无 = 现价高于 EPS 不变 × P{BEAR_IMPLIED_Q}）；EPS−30/−50% 价 = TTM EPS × (1−30%/50%) × 近 3 年 "
          f"P{BEAR_PRICE_Q}；营业利润最大回撤 = SEC 年报营业利润从峰值的最大跌幅（超过 −100% = 转亏，谷底是营业亏损；"
          "外国发行人按申报币种算，比值与币种无关），"
          "用来判断 30–50% 的下修对这只票现不现实；"
          "ʸ = 外国发行人（20-F 无季度 XBRL），TTM 分子为 Yahoo 季度 EPS（币种逐年判定）、经 20-F 年度数核对。"
          "口径细节见 valuation/pe_rank.py 文件头。", ""]
    if intraday:
        md += [f"**{INTRADAY_NOTE}**", ""]
    md += ["| " + " | ".join(HEADER) + " |", "|" + "---|" * len(HEADER)]
    notes = []
    for r in rows:
        t = r["ticker"]
        if "skip" in r:
            continue
        yh = r.get("yh", {})
        md.append("| " + " | ".join(
            [t, f"{r['close']:.2f}"] + _hg(_band_cells(r["gaap"], r.get("px_date")), r) + [_op_cell(r)]
            + _fwd_cells(r.get("fwd")) + [revision_cell(r.get("rev")), r["fy_labels"][1],
                                          _ps_cell(r.get("ps"), r.get("px_date")), _f(yh.get("tpe"))]
            + _bear_cells(r)) + " |")
        for lbl, m in (("TTM", r["gaap"]), ("营业线", r["op"])):
            if "err" in m:
                notes.append(f"{t} {lbl}: {m['err']}")
            elif m.get("loss_end"):
                notes.append(f"{t} {lbl}: 最近四季（至 {m['loss_end']}）合计亏损，没有 PE；"
                             f"上一次有 PE 是 {m['date']}")
            elif not m["fresh"]:
                notes.append(f"{t} {lbl}: 当前 TTM 窗口被剔（一次性畸变/近零/数据断档），"
                             f"末个有效点 {m['date']}")
            elif m["thin"]:
                notes.append(f"{t} {lbl}: 有效样本仅 {m['days10']} 天，不给分位")
        ps_old = stale_since(r.get("ps") or {}, r.get("px_date"))
        if ps_old:
            notes.append(f"{t} P/S: 当前 TTM 窗口取不到，末个有效点 {ps_old}")
        notes += [f"{t}: {n}" for n in r.get("notes", [])]
    sk = skipped_line(rows)
    if sk:
        md += ["", sk]
    md += ["", "## 脚注", ""] + [f"- {n}" for n in notes]
    return "\n".join(md) + "\n", notes


def csv_rows(rows):
    out = []
    for r in rows:
        rec = {"ticker": r["ticker"], "skip": r.get("skip"),
               "close": r.get("close"), "px_date": r.get("px_date")}
        for name, _, _ in METRICS:
            m = r.get(name) or {}
            for k in ("pe", "date", "fresh", "loss_end", "r10", "r5", "r3", "err"):
                rec[f"{name}_{k}"] = m.get(k)
            p3 = m.get("p3") or {}
            for q in (10, 50, 90):
                rec[f"{name}_3y_p{q}"] = p3.get(q)
        fw = r.get("fwd") or {}
        for k in ("fy1_eps", "fy1_pe", "fy1_n", "fy2_eps", "fy2_pe", "fy2_n",
                  "fy2_pe_lo", "fy2_pe_hi", "ntm_eps", "ntm_pe", "ntm_w1", "growth"):
            rec[k] = fw.get(k)
        rec["fy1_suspect"] = bool(fw.get("fy1_suspect"))
        adj = fw.get("fy1_onetime") or {}
        rec["fy1_onetime_ps"], rec["fy1_eps_adj"], rec["growth_adj"] = (
            adj.get("ps"), adj.get("fy1_adj"), adj.get("growth_adj"))
        rv = r.get("rev") or {}
        for k in ("up30", "down30", "eps", "eps_30d"):
            rec[f"fy2_rev_{k}"] = rv.get(k)
        rec["fy2_down"] = bool(fw.get("fy2_down"))
        rec["hg_low"] = bool(fw.get("hg_low"))
        ot = (r.get("gaap") or {}).get("onetime") or {}
        rec["gaap_src"] = (r.get("gaap") or {}).get("src") or ("sec" if "gaap" in r else None)
        rec["gaap_onetime"], rec["gaap_clean_pe"] = bool(ot), ot.get("pe")
        for k in ("r10", "r5", "r3"):
            rec[f"gaap_clean_{k}"] = (ot.get("clean") or {}).get(k)
        labels = r.get("fy_labels") or (None, None)
        rec["fy1_label"], rec["fy2_label"] = labels
        yh = r.get("yh") or {}
        rec["yahoo_tpe"] = yh.get("tpe")
        b, d = r.get("bear") or {}, r.get("op_dd") or {}
        rec["bear_implied_cut"] = b.get("implied_cut")
        for c in BEAR_CUTS:
            rec[f"bear_px_{c * 100:.0f}"] = (b.get("px") or {}).get(str(c))
        rec["op_max_dd"], rec["op_dd_peak"], rec["op_dd_trough"] = (
            d.get("dd"), d.get("peak"), d.get("trough"))
        out.append(rec)
    return out


def _jsonable(o):
    """NaN/inf -> None（JSON 规范没有 NaN，浏览器 JSON.parse 直接抛）、date -> ISO、
    tuple -> list。yfinance 的 info 字段偶发 NaN。"""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, date):
        return o.isoformat()
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    return o


def payload(rows, notes, asof, generated_at, intraday, watchlist):
    """网页读的 JSON（纯函数）。px_date = 各票最新价格日的最大值（=「数据截至」）。"""
    px = [str(r["px_date"]) for r in rows if r.get("px_date")]
    return _jsonable({"asof": asof, "generated_at": generated_at, "intraday": intraday,
                      "px_date": max(px) if px else None, "watchlist": str(watchlist),
                      "header": HEADER, "rows": rows, "notes": notes,
                      "skipped": skipped_line(rows)})


EXTRA_MAX = 80      # 额外的票最多算这么多只：每只约 10 秒，整表刷新限时 30 分钟（pe_rank_service.TIMEOUT）


def scanner_kinds():
    """手机的默认名单（scanner 的 watchlist.toml）-> {代码: kind}。读不到就是空，不能拖垮主表。"""
    try:
        return dict(load_watchlist(SCANNER_WATCHLIST))
    except (SystemExit, Exception) as e:                    # noqa: BLE001
        print(f"读不到 scanner 的名单，手机默认名单里的票这次不单独算：{e}", file=sys.stderr)
        return {}


def extra_tickers(known, limit=EXTRA_MAX, first=()):
    """手机上看得到、票单以外的代码：first（手机的默认名单）在前，然后是用户自己加的（看的人多的在前）。
    没有用户库就是空。

    这些票的结果单独写一个文件（extra_stem），不进主表：主表是网页 /watchlist.html
    那张，别人加的票不该出现在上面。读不到名单不能拖垮主表，所以整段兜住。"""
    try:
        from app.mobile import store as mobile_store
        if not mobile_store.db_path().exists():
            return []
        have = {str(t).upper() for t in known}
        names = dict.fromkeys([*first, *mobile_store.watched_tickers(limit + len(have))])
        return [t for t in names if t not in have][:limit]
    except Exception as e:                                  # noqa: BLE001
        print(f"读不到手机用户的名单，这次不算额外的票：{e}", file=sys.stderr)
        return []


def extra_stem(asof):
    """额外的票的结果文件名。和主表、--tickers 的部分表都不重名，网页不读。纯函数。"""
    return f"pe_rank_extra_{asof}"


ONDEMAND_FILE = "pe_rank_ondemand.json"
ONDEMAND_KEEP_DAYS = 7  # 第二天的定时任务就会把这些票并进 extra 那份；留一周兜底定时任务没跑的日子


def merge_ondemand(old, new_rows, asof, generated_at, keep_days=ONDEMAND_KEEP_DAYS):
    """现算的几只票并进 pe_rank_ondemand.json（只有手机接口读，优先级排在主表和 extra 之后）。

    同一代码新的覆盖旧的；每行带自己的 asof（这份文件是多次现算攒起来的，日期各不相同）；
    早于 asof − keep_days 的行丢掉。纯函数。"""
    from datetime import timedelta
    cutoff = (date.fromisoformat(asof) - timedelta(days=keep_days)).isoformat()
    fresh = {r["ticker"]: {**r, "asof": asof} for r in new_rows}
    kept = [r for r in (old or {}).get("rows", [])
            if r.get("ticker") not in fresh and (r.get("asof") or "") >= cutoff]
    return {"asof": asof, "generated_at": generated_at, "header": HEADER,
            "rows": kept + list(fresh.values())}


FUND_TYPES = ("ETF", "INDEX", "MUTUALFUND")    # Yahoo quoteType：这些没有 EPS，按 ETF_SKIP 记


def _quote_type(t):
    import yfinance as yf
    try:
        return (yf.Ticker(pb.hyphenated(t)).info or {}).get("quoteType")
    except Exception:                                   # noqa: BLE001
        return None


def collect_added(t, kind, email):
    """用户自己加的一只票（网页的票单、手机）。比 collect 多一步：取不到数时问一句 Yahoo 是不是基金 —— 用户加票时
    不会标 ETF，SEC 查不到的多半就是。整表、现算（run_ondemand）和每日的 extras 共用。"""
    row = collect(t, kind, email)
    if "skip" in row and row["skip"] != ETF_SKIP and _quote_type(t) in FUND_TYPES:
        return {"ticker": t, "kind": "etf", "skip": ETF_SKIP}
    return row


def save_ondemand(out, row):
    """现算好的一只并进 ONDEMAND_FILE。"""
    out.mkdir(parents=True, exist_ok=True)
    path = out / ONDEMAND_FILE
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        old = None
    gen = datetime.now().astimezone().isoformat(timespec="seconds")
    write_atomic(path, json.dumps(_jsonable(merge_ondemand(old, [row], date.today().isoformat(), gen)),
                                  ensure_ascii=False))


def run_ondemand(tickers, out, email, watchlist):
    """刚加进名单（网页的票单或手机用户自己的）、表里还没有的票：只算这几只，并进 ONDEMAND_FILE。
    由 app/services/pe_ondemand.py 起子进程调用（--ondemand A,B），不写 md/csv、不碰主表和 extra。
    算完一只写一只：后面的票超时被杀，前面算好的已经在盘上，手机也早几十秒看到。
    有票取数失败时返回非 0，让调用方冷却后重试。"""
    missed = []
    # kind 从票单查（标了 etf/index 的直接 skip，不去 SEC 白跑），票单里没标的再看 scanner 的名单，都没有当 stock
    phone = scanner_kinds()
    for i, (t, kind) in enumerate(load_watchlist(watchlist, ",".join(tickers)), 1):
        print(f"[{i}/{len(tickers)}] {t}", file=sys.stderr, flush=True)
        row = collect_added(t, phone.get(t, kind) if kind == "stock" else kind, email)
        if failed(row):         # 落盘就挡住重试：不写，让 pe_ondemand 冷却后再排
            missed.append(t)
            print(f"{t} 取数失败，不落盘：{row['skip']}", file=sys.stderr)
        else:
            save_ondemand(out, row)
    print(f"现算 {len(tickers)} 只，写出 {len(tickers) - len(missed)} 只", file=sys.stderr)
    return 3 if missed else 0


CARRY_DAYS = 7


def last_table(out, stem):
    """out 里最近一份 stem(日期).json 的内容 —— 网页和手机现在读的那份（文件名即日期，字典序 = 时间序）。
    没有、读不出来是 None：上一份坏了不能挡住这一份。"""
    files = sorted(out.glob(f"{stem('????-??-??')}.json"))
    try:
        return json.loads(files[-1].read_text(encoding="utf-8")) if files else None
    except (OSError, json.JSONDecodeError):
        return None


def carry_over(rows, prev, asof, days=CARRY_DAYS):
    """这次没取到的票，沿用上一份里同一只票的那一行，最多用 days 天前算的。纯函数。

    网页和手机只读最新的那份文件：不沿用的话，Yahoo 限流的那天，昨天算好的行会被一行「取不到」盖住。
    沿用的行带自己的 asof（哪天算的）和 carried（这次为什么没取到），页面据此标出来，不能当成今天的数。"""
    if not prev:
        return rows
    cutoff = (date.fromisoformat(asof) - timedelta(days=days)).isoformat()
    old = {r["ticker"]: {**r, "asof": r.get("asof") or prev.get("asof") or ""}
           for r in prev.get("rows", []) if "skip" not in r}
    out = []
    for r in rows:
        o = old.get(r["ticker"]) if failed(r) else None
        out.append({**o, "carried": r["skip"]} if o and o["asof"] >= cutoff else r)
    return out


def carried_notes(rows):
    """沿用的行的脚注：先说明是哪天算的，再带上它自己的（一次性项之类）—— render 只看这次取到的行。"""
    return [f"{r['ticker']}: {n}" for r in rows if r.get("carried")
            for n in (f"这次没取到数（{r['carried']}），这一行是 {r['asof']} 算的", *r.get("notes", []))]


def out_stem(asof, manual):
    """结果文件名（不含扩展名）。--tickers 的部分表加 -manual 后缀：网页只认
    pe_rank_YYYY-MM-DD.json（app/pe_rank_service.RESULT），不加的话部分表会
    覆盖当天整表、或成为「最近一份」把网页换成那几只票。纯函数。"""
    return f"pe_rank_{asof}" + ("-manual" if manual else "")


def write_atomic(path, text):
    """先写临时文件再 os.replace：读者不能读到半截文件。临时文件名带进程号：两个进程同时写同一份
    （--tickers 和整表、两次现算），不会互相踩掉对方的临时文件。"""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


LOCK_FILE = ".pe_rank.lock"
# 定时任务最多等别人这么久。整表连成分股合成最多约 20 分钟；线上的估值最慢（取数加三次模型各等到超时）约 50 分钟
LOCK_WAIT = 60 * 60
LOCK_POLL = 5


def _try_lock(fh):
    """锁住 fh -> True；别的进程占着 -> False。进程退出（包括被杀）系统自动放开。"""
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def one_at_a_time(out, wait=LOCK_WAIT):
    """整表同一时间只跑一份：网页刷新和定时任务（droplet 上在同一个容器里，内存上限 512 MB）撞上时，
    后来的等前面的跑完，最多 wait 秒，等不到就退出。锁文件一直留着，里面没有内容。"""
    out.mkdir(parents=True, exist_ok=True)
    with open(out / LOCK_FILE, "a+b") as fh:
        end, said = time.monotonic() + wait, False
        while not _try_lock(fh):
            if time.monotonic() >= end:
                sys.exit("另一份整表或一份估值报告正在跑（定时任务、另一次刷新），这次没有跑。过几分钟再刷新页面看看")
            if not said:
                print("另一份整表或估值报告正在跑，等它跑完", file=sys.stderr, flush=True)
                said = True
            time.sleep(min(LOCK_POLL, max(0.0, end - time.monotonic())))
        yield


def write_table(rows, out, stem, asof, gen, intraday, watchlist, prev=None):
    """主表落盘。md / csv 是这次真正取到的；json（网页和手机读）里没取到的票沿用上一份的行。"""
    text, notes = render(rows, asof, intraday)
    (out / f"{stem}.md").write_text(text, encoding="utf-8")
    recs = csv_rows(rows)
    with open(out / f"{stem}.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(recs[0]))
        w.writeheader()
        w.writerows(recs)
    rows = carry_over(rows, prev, asof)
    write_atomic(out / f"{stem}.json", json.dumps(
        payload(rows, notes + carried_notes(rows), asof, gen, intraday, watchlist),
        ensure_ascii=False))
    print(text)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", help="逗号分隔，覆盖票单")
    ap.add_argument("--watchlist", help="票单文件，默认是网页这张表自己的（app/core/pe_watchlist.py）")
    ap.add_argument("--out-dir", default=str(OUT_DIR))
    ap.add_argument("--no-extras", action="store_true",
                    help="不算手机 app 用户自己加的、票单以外的票")
    ap.add_argument("--no-etf", action="store_true",
                    help="不跑 SPY/QQQ 的成分股合成（etf_pe.py，约 600 只成分股、1–3 分钟）")
    ap.add_argument("--no-wait", action="store_true",
                    help="另一份整表正在跑时当场退出，不等它（网页的「刷新」用）")
    ap.add_argument("--ondemand", help="逗号分隔：只算这几只，并进 pe_rank_ondemand.json（手机加票时现算）")
    a = ap.parse_args()
    # Windows 控制台默认 cp1252，打印中文表会 UnicodeEncodeError（文件已写完也会丢终端输出）
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8", errors="replace")

    email = contact_email()
    if a.ondemand:
        sys.exit(run_ondemand([t.strip().upper() for t in a.ondemand.split(",") if t.strip()],
                              Path(a.out_dir), email, a.watchlist or pe_watchlist.path()))
    if a.tickers:
        return run_table(a, email)
    with one_at_a_time(Path(a.out_dir), 0 if a.no_wait else LOCK_WAIT):
        if run_table(a, email):
            heartbeat.ping("PE_RANK_HEARTBEAT_URL")


def run_table(a, email) -> bool:
    """整表（或 --tickers 的部分表）：逐只取数、落盘，再算额外的票和 SPY/QQQ 合成。
    返回这次算不算成（报不报平安）：过半的个股没取到、有 ETF 没合成出来都算没成，哪怕文件照写了——
    沿用旧行的表看着是好的，只有这里知道它没更新。一只个股都没取到就直接退出。"""
    intraday = us_market_open()
    watchlist = a.watchlist or pe_watchlist.path()
    tickers = load_watchlist(watchlist, a.tickers)
    # --tickers 是只看几只的手工跑法，不带额外的票
    extras = [] if (a.tickers or a.no_extras) else extra_tickers(
        [t for t, _ in tickers], first=[] if a.watchlist else scanner_kinds())
    total = len(tickers) + len(extras)
    rows = []
    for i, (t, kind) in enumerate(tickers, 1):
        # 「[i/n] 票」是 app/services/pe_rank_service.py 解析进度的格式，改这里要同步改那边
        print(f"[{i}/{total}] {t}", file=sys.stderr, flush=True)
        rows.append(collect_added(t, kind, email))      # 网页上加的 ETF 没有标 etf，也要认得出来
    ok = sum(map(failed, rows)) * 2 <= sum(kind not in SKIP_KINDS for _, kind in tickers)

    asof = date.today().isoformat()
    gen = datetime.now().astimezone().isoformat(timespec="seconds")
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = out_stem(asof, manual=bool(a.tickers))
    lost = None
    if not a.tickers and any(map(failed, rows)) and all("skip" in r for r in rows):
        # Yahoo 或 SEC 整体出故障：写一张全空的新表会把上一份好的顶掉
        lost = (f"一只个股都没取到（{next(r['skip'] for r in rows if failed(r))}）："
                "没有写新表，网页和手机继续用上一份")
    else:
        write_table(rows, out, stem, asof, gen, intraday, watchlist,
                    None if a.tickers else last_table(out, lambda d: out_stem(d, manual=False)))
        print(f"已写出 {out / stem}.md / .csv / .json"
              + ("（--tickers 部分表，网页不读）" if a.tickers else ""), file=sys.stderr)

    # 额外的票排在主表写完之后：它们再慢、再出错，主表也已经在盘上了
    if extras:
        xrows = []
        kinds = scanner_kinds()
        for j, t in enumerate(extras, len(tickers) + 1):
            print(f"[{j}/{total}] {t}", file=sys.stderr, flush=True)
            xrows.append(collect_added(t, kinds.get(t, "stock"), email))
        try:
            _text, xnotes = render(xrows, asof, intraday)
        except Exception:                                # noqa: BLE001 — 脚注做不出来不影响数
            xnotes = []
        # 没取到、上一份里也没有的，照写一行原因：不写的话，永远取不到的票（Yahoo 没有价格的）手机端
        # 每小时都会重排一次现算。它盖不住现算过的结果，手机端并表时有数的行优先（context.merge_pe）
        xrows = carry_over(xrows, last_table(out, extra_stem), asof)
        write_atomic(out / f"{extra_stem(asof)}.json", json.dumps(
            payload(xrows, xnotes + carried_notes(xrows), asof, gen, intraday, watchlist),
            ensure_ascii=False))
        print(f"额外的票 {len(xrows)} 只（{sum(map(failed, xrows))} 只没取到），"
              f"已写出 {out / extra_stem(asof)}.json（只有手机接口读）", file=sys.stderr)

    # SPY/QQQ 成分股合成排在最后：600 只成分股的请求不拖主表和额外的票；失败不影响前面已写的文件
    if not (a.tickers or a.no_etf or os.environ.get("PE_RANK_ETF") == "0"):
        try:
            import etf_pe
            missing = etf_pe.SUPPORTED - set(etf_pe.run(out))
            print("ETF 成分股合成：" + (f"{'、'.join(sorted(missing))} 没算出来，沿用上一份" if missing else "都算出来了"),
                  file=sys.stderr)
            ok = ok and not missing
        except Exception as e:                           # noqa: BLE001
            print(f"ETF 成分股合成失败：{e}", file=sys.stderr)
            ok = False

    if lost:        # 退出码非 0：网页的「刷新」报失败，定时任务那边也看得出来
        sys.exit(lost)
    return ok


if __name__ == "__main__":
    main()
