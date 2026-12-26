# -*- coding: utf-8 -*-
"""外国发行人（20-F，无季度 XBRL）的 TTM PE 带：Yahoo 季度 EPS 出数，SEC 20-F 年度 EPS 核对。

为什么要这条路：pe_band 的 TTM 需要季度净利，20-F 发行人（TSM、ASML）在 companyfacts 里只有
年度、本币的数。只用年度数 TTM 一年才跳一次，增速快的票（TSM 一年 +50%）PE 会被系统性
高估；解析 6-K 季报格式不固定。所以季度节奏取 Yahoo 的 earnings dates（每份 ADR、带公告日），
口径由 20-F 年度数把关。

口径规则（不是混用的前提）：
  - 一条带的分子从头到尾只用这一个来源，不和 SEC 季度数拼接；只在「外国发行人形态」
    （ifrs-full / 有年度无季度）时启用——取数失败、新上市票照旧报错，不悄悄换源。
  - Yahoo 的 EPS 币种不固定：TSM 是每 ADR 美元；ASML 2013 年起是欧元、之前是美元。所以
    逐财年判币种：20-F 年度摊薄 EPS（本币 / 普通股）× ADR 换股比，按「Yahoo 是美元」
    （÷ 该财年平均汇率）和「Yahoo 是本币」两种假设分别与 Yahoo 同一财年 4 季之和比，
    偏差小的那个假设 |偏差| ≤ XCHECK_TOL 才算过，并把这年的季度记成该币种；
    对不上、凑不齐 4 季的年份整年剔。
  - 本币季度换美元用**当日**汇率（收盘价是当日美元，分子分母同一天的汇率）；美元季度原样。
  - 最新一份 20-F 之后的季度无从核对，沿用最近一个可核对年份的币种，且该年
    通过才放行；最近一年就对不上 -> 整组不出（宁缺毋滥）。
  - 防前视：公告日（美东）当天不算已知，次一交易日起才进 TTM（TSM 常在美东凌晨 / 前一晚
    公告，保守一天）。近零剔除、250 天门槛、10y/5y 各自窗口与 pe_band 一致。
  - 营业线 / 一次性项还原不做：Yahoo 没有季度营业利润的长历史，不硬凑。
"""
import bisect
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # 与 pe_rank 同：同目录平级 import
import pe_band as pb  # noqa: E402

XCHECK_TOL = 0.05     # Yahoo 年度 4 季之和 vs 20-F 折算，汇率用年均价，季度汇率差在 1–2% 内
STMT_TOL_LOCAL = 0.015  # 公告值 vs 财报季度 EPS（同币种）：只差四舍五入，ASML Q3'26 差 8.6% 必须抓到
STMT_TOL_FX = 0.10      # 公告值是美元、财报是本币：按公告日汇率折算，汇率口径噪音几个点
STMT_MAX_FIX = 0.25     # 差在这以内且同号才改用财报值；更大 / 反号 -> 这一季剔除
Q_WIN_LAG = 70        # 财报季末之后这么多天内的公告 = 那一季的公告（reconcile_statement 配对用）
FY_LAG = 95           # 财年 (end−365+LAG, end+LAG] 内公告的季度归该财年。PDD 的第四季要到年末后 80 天才出；
                      # 下一财年第一季 90 天才结束，95 天内不可能公告
ANNUAL_MAX_AGE = 850  # 最新一份 20-F 的财年离今天超过这么多天 = 至少两份年报没跟上，核对没有意义
Q_GAP = (45, 140)     # 相邻两次公告的间隔（天）：超出 = 中间缺季，这扇 TTM 窗口不算
NICE_RATIOS = (0.1, 0.2, 0.25, 0.5, 1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 50, 100)
# 1 ADR = N 股普通股（20-F 封面，当前口径）；表外的票按年度数推断并标注。
# AZN 2026-02 起在纽交所直接挂普通股，不再是 1 ADS = 半股
ADR_RATIO = {"TSM": 5, "ASML": 1, "SAP": 1, "NVO": 1, "SONY": 1, "TM": 10, "BABA": 8,
             "INFY": 1, "NVS": 1, "HSBC": 5, "SHEL": 2, "AZN": 1, "UL": 1, "RIO": 1}
# 年度摊薄 EPS 科目：pe_band 的两个 + 只报持续经营口径的（SHEL）
EPS_TAGS = pb.EPS_TAGS + ["DilutedEarningsLossPerShareFromContinuingOperations"]
# 推断换股比：同一比例至少要在这么多年、且过半可比年份上就近落到整比例才认——SAP 的 Yahoo
# 是调整后 EPS，比值在 1.3–2 间漂，只靠「最多票」会挑出 2，并让两年碰巧过核对
INFER_MIN_YEARS = 3
# 放行门槛：最近 RECENT_N 个可核对财年里至少 RECENT_MIN_OK 年通过（另要求最近一年本身通过、
# 且就是最新一份 20-F 那年）
RECENT_N, RECENT_MIN_OK = 3, 2


def foreign_shape(inputs):
    """ifrs-full taxonomy，或净利有年度、无任何季度（20-F 年报节奏）-> True。纯函数。"""
    if inputs.get("taxonomy") == "ifrs-full":
        return True
    facts = inputs["facts"]
    tags = pb.NI_TAGS + pb.NI_FILL
    units = {u for t in tags for u in (facts.get(t) or {}).get("units", {})}
    return bool(pb.pick(facts, tags, "annual", units)) and \
        not pb.pick(facts, tags, "quarterly", units)


def parse_yahoo_quarters(df):
    """get_earnings_dates 的表 -> [{"date": 公告日(美东) ISO, "eps": 每 ADR}]，升序（币种待核对
    时判定）。没公布（Reported EPS 为 NaN）的未来行丢掉；同一天重复行保留一条。纯函数。"""
    if df is None or getattr(df, "empty", True) or "Reported EPS" not in df.columns:
        return []
    out = {}
    for ts, v in df["Reported EPS"].items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f != f:
            continue
        d = (ts.tz_convert("America/New_York") if getattr(ts, "tzinfo", None) else ts).date()
        out[d.isoformat()] = f
    return [{"date": d, "eps": v} for d, v in sorted(out.items())]


def annual_eps(facts, alt=None):
    """20-F 年度摊薄 EPS -> (币种, {财年末: {"val", "filed", "orig"}})。纯函数。

    取财年最新的那个币种，一样新时本币优先：TSM 同时申报一条 USD/shares，那是按年末汇率的便利折算，
    不是交易口径；UBS 2018 年起由瑞郎改报美元，只认本币会停在 2017 年。
    alt = 另一套 taxonomy（load_inputs 的 facts_alt）：SONY/TM 在 FY2021 由 US GAAP 换 IFRS，
    只看一套年度数就停在 2020/2021。两套按财年末合并，同一财年取申报更晚的那套。
    科目再兜一个「持续经营摊薄 EPS」（SHEL 只报这个）。没有 -> (None, {})。"""
    srcs = [f for f in (facts, alt) if f]
    units = {u for f in srcs for t in EPS_TAGS for u in (f.get(t) or {}).get("units", {})
             if u.endswith("/shares")}
    best = (None, {})
    for u in sorted(units, key=lambda u: (u == "USD/shares", u)):
        rows = {}
        for f in srcs:
            orig = _original_vals(f, u)
            for e, r in pb.pick(f, EPS_TAGS, "annual", {u}).items():
                r["orig"] = orig.get(e, r["val"])
                if e not in rows or r["filed"] > rows[e]["filed"]:
                    if e in rows:   # 原始值取两套里最早申报的
                        r["orig"] = rows[e]["orig"] if rows[e]["first_filed"] <= r["first_filed"] \
                            else r["orig"]
                    rows[e] = r
        if rows and max(rows) > max(best[1], default=""):
            best = (u.split("/")[0], dict(sorted(rows.items())))
    return best


SPLIT_TOL = 0.02


def load_annual(inputs):
    """load_inputs 的结果 -> (币种, 归一到当前股本的年度 EPS, 拆股事件)。"""
    ccy, annual = annual_eps(inputs["facts"], inputs.get("facts_alt"))
    annual, splits = split_adjust(annual)
    return ccy, annual, splits


def split_adjust(annual):
    """20-F 年度 EPS 归一到最新股本口径 -> (新 annual, [{"fy_end", "factor"}])。纯函数。

    Yahoo 的公告值按拆股追溯调整过（每 ADR、当前口径），老年报不会：NVO 2023 年 1 拆 2 后，
    2016–2020 年 Yahoo 恰好是 20-F 的一半；SONY 2024 年 1 拆 5、TM 2021 年 1 拆 5（ADR 换股
    比 2→10，ADR 本身没拆）。拆股后的第一份年报会把比较期按新股本重述，所以同一财年
    「最早申报值 ÷ 最新申报值」落在整数拆股比（±2%）上 = 拆股事件；比这批重述年份更早、
    没被重述到的年份统一除以该比例，重述年份的原始值（旧股本）作废。会计重述（ASML ASC 606，
    3.44→3.64）不是整数比，不受影响。多次拆股从新到旧逐次累乘。乘以**当前** ADR 换股比
    之后即与 Yahoo 同口径（TM：重述后每股 × 10 = 拆股前每股 × 2）。"""
    ends = sorted(annual)
    out = {e: dict(annual[e]) for e in ends}
    events = []
    i = len(ends) - 1
    while i >= 0:
        r = out[ends[i]]
        k = r["orig"] / r["val"] if r.get("orig") and r.get("val") else 1.0
        f = next((s for s in (1.5, 2, 3, 4, 5, 8, 10, 20, 1 / 2, 1 / 3, 1 / 4, 1 / 5, 1 / 10)
                  if abs(k / s - 1) <= SPLIT_TOL), None)
        if f is None:
            i -= 1
            continue
        j = i                               # 这次拆股重述到的最早一年
        while j - 1 >= 0 and out[ends[j - 1]].get("orig") and out[ends[j - 1]]["val"] and \
                abs(out[ends[j - 1]]["orig"] / out[ends[j - 1]]["val"] / f - 1) <= SPLIT_TOL:
            j -= 1
        for e in ends[j:i + 1]:
            out[e]["orig"] = out[e]["val"]
        for e in ends[:j]:
            out[e]["val"] /= f
            out[e]["orig"] /= f
        events.append({"fy_end": ends[j], "factor": f})
        i = j - 1
    return out, events


def _original_vals(facts, unit):
    """{财年末: 最早一份 20-F 申报的值}。pick 的 val 取最新申报（重述后）；季报公告值是原始
    口径，核对要能对原始值比——ASML 2018 年追溯采用 ASC 606，2016/2017 年 EPS 从 3.44/4.91
    重述成 3.64/4.79，Yahoo 的季度和是 3.44/4.91。纯函数。"""
    out = {}
    for t in EPS_TAGS:
        for f in ((facts.get(t) or {}).get("units") or {}).get(unit, []):
            s, e = f.get("start"), f.get("end")
            if not s or not e or f.get("fp", "FY") != "FY":
                continue
            if not 350 <= (date.fromisoformat(e) - date.fromisoformat(s)).days <= 380:
                continue
            k = (f.get("filed") or "9999", float(f["val"]))
            if e not in out or k < out[e]:
                out[e] = k
    return {e: v for e, (_, v) in out.items()}


def quarters_of_year(quarters, fy_end):
    """公告日落在 (fy_end−365+LAG, fy_end+LAG] 的季度。纯函数。"""
    e = date.fromisoformat(fy_end)
    lo, hi = (e - timedelta(days=365 - FY_LAG)).isoformat(), \
        (e + timedelta(days=FY_LAG)).isoformat()
    return [q for q in quarters if lo < q["date"] <= hi]


def _hypotheses(sec_local, fx, ccy):
    """20-F 每普通股本币 EPS -> {Yahoo 币种假设: 每普通股在该币种下的值}。美元申报只有一种。"""
    out = {"USD": sec_local / fx}
    if ccy != "USD":
        out[ccy] = sec_local
    return out


def _nice(k):
    best = min(NICE_RATIOS, key=lambda r: abs(k / r - 1))
    return best if abs(k / best - 1) <= XCHECK_TOL else None


def infer_ratio(quarters, annual, fx, ccy):
    """ADR 换股比推断：每个财年在两种币种假设下各算 Yahoo 4 季之和 ÷ 20-F，能就近落到「整」
    比例的记一票，取票数最多的比例；没有一年能落到整比例 -> None。纯函数。"""
    votes, n = Counter(), 0
    for end, a in annual.items():
        qs = quarters_of_year(quarters, end)
        if len(qs) != 4 or not fx.get(end) or not a["val"]:
            continue
        n += 1
        ys = sum(q["eps"] for q in qs)
        hits = set()
        for b in {a["val"], a.get("orig") or a["val"]}:
            for v in _hypotheses(b, fx[end], ccy).values():
                r = _nice(ys / v) if v else None
                if r:
                    hits.add(r)
        votes.update(hits)                  # 一年对一个比例只投一票
    if not votes:
        return None
    r, k = votes.most_common(1)[0]
    return r if k >= INFER_MIN_YEARS and k * 2 > n else None


def crosscheck(quarters, annual, fx, ratio, ccy):
    """逐财年核对 -> [{"fy_end", "unit", "basis", "sec", "yahoo", "dev", "ok", "why"}]：
    unit = 判定的 Yahoo 币种，basis = 对上的是原始申报值还是重述后的值（两种币种 × 两种口径
    取偏差最小的），sec = 20-F 折成该币种的每 ADR 值。凑不齐 4 季 / 缺汇率的年份 ok=False
    并写 why。纯函数。"""
    out = []
    for end, a in annual.items():
        qs = quarters_of_year(quarters, end)
        rec = {"fy_end": end, "unit": None, "basis": None, "sec": None, "yahoo": None,
               "dev": None, "ok": False}
        if len(qs) != 4:
            rec["why"] = f"Yahoo 该财年 {len(qs)} 季"
        elif not fx.get(end):
            rec["why"] = "缺年均汇率"
        else:
            ys = sum(q["eps"] for q in qs)
            vals = {"重述后": a["val"]}
            if a.get("orig") is not None and a["orig"] != a["val"]:
                vals["原始"] = a["orig"]
            cands = {(u, b): v * ratio for b, sv in vals.items()
                     for u, v in _hypotheses(sv, fx[end], ccy).items() if v}
            if not cands:
                rec["why"] = "20-F EPS 为 0"
            else:
                (u, b), sec = min(cands.items(), key=lambda kv: abs(ys / kv[1] - 1))
                dev = ys / sec - 1
                rec.update(unit=u, basis=b, yahoo=ys, dev=dev, sec=sec,
                           ok=abs(dev) <= XCHECK_TOL)
                if not rec["ok"]:
                    rec["why"] = "偏差超限"
        out.append(rec)
    return out


def accepted_quarters(quarters, checks):
    """核对通过的财年里的季度 + 最新 20-F 之后的季度（沿用最近可核对年份的币种，且该年通过
    才放）。-> ({公告日: 币种}, 最新 20-F 之后的季度数) 或 (None, 原因)。纯函数。"""
    checked = [c for c in checks if c["yahoo"] is not None]
    if not checked:
        return None, "没有一年凑齐 4 季可与 20-F 核对"
    last = checked[-1]
    newest = max(c["fy_end"] for c in checks)
    if last["fy_end"] != newest:
        # TM：Yahoo 在 FY2015–FY2025 一季都没有，「最近可核对年份」是 2013——拿它给 2025 年
        # 之后的季度放行等于没核对
        return None, (f"最新一份 20-F（FY 至 {newest}）Yahoo 凑不齐 4 季，最近能核对的是 "
                      f"{last['fy_end']}，尾部季度无从担保")
    if not last["ok"]:
        return None, (f"最近可核对财年（至 {last['fy_end']}）Yahoo 与 20-F 偏差 "
                      f"{last['dev']:+.1%}，超出 ±{XCHECK_TOL:.0%}")
    recent = checked[-RECENT_N:]
    if sum(c["ok"] for c in recent) < min(RECENT_MIN_OK, len(recent)):
        # SAP / SHEL：Yahoo 给的是调整后 EPS，前几年 +25%~+110% 对不上，最近一年碰巧在 5% 内
        return None, (f"最近 {len(recent)} 个可核对财年只有 {sum(c['ok'] for c in recent)} 年"
                      f"通过——Yahoo 口径不稳（多半是调整后 EPS），单年碰巧对上不算")
    ok = {q["date"]: c["unit"] for c in checks if c["ok"]
          for q in quarters_of_year(quarters, c["fy_end"])}
    tail_from = (date.fromisoformat(max(c["fy_end"] for c in checks))
                 + timedelta(days=FY_LAG)).isoformat()
    tail = [q["date"] for q in quarters if q["date"] > tail_from]
    ok.update(dict.fromkeys(tail, last["unit"]))
    return ok, len(tail)


def parse_statement_eps(df):
    """yfinance quarterly_income_stmt -> {季末 ISO: 摊薄 EPS}（财报币种，Yahoo 已按每 ADR 给）。
    NaN 丢掉；没有这一行 -> {}。纯函数。"""
    if df is None or getattr(df, "empty", True) or "Diluted EPS" not in df.index:
        return {}
    out = {}
    for c, v in df.loc["Diluted EPS"].items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f == f:
            out[c.date().isoformat() if hasattr(c, "date") else str(c)[:10]] = f
    return out


def reconcile_statement(quarters, ok, stmt, ccy, fx_at=None):
    """公告值（earnings dates）与 Yahoo 财报季度摊薄 EPS（另一路数据，覆盖最近约 5 季）逐季对照。

    为什么要：年度核对管不到最新 20-F 之后的季度，也藏得住单季误差（2026-11 实测 ASML
    Q3'26 公告值 11.82 欧元，6-K 与财报都是 12.93；Q4'21 公告值 3.93、6-K 4.38，那年合计
    只差 −3% 照样过了年度核对）。财报这一路与 6-K 原文吻合，所以对不上时以它为准。
    比较在公告值的币种里做：本币直接比（容差 STMT_TOL_LOCAL，只有四舍五入），美元按公告日
    汇率把财报值换过来（容差 XCHECK_TOL）。先看口径：过半对照季吻合才算同一口径（每 ADR /
    每股、币种都对），否则整路不用。纯函数。
    差得少（≤ STMT_MAX_FIX 且同号）才改用财报值；差太多或正负相反 -> 记进 dropped，调用方
    把这一季从放行集合里去掉。美元季的容差 STMT_TOL_FX 比年度核对宽：两路的汇率口径
    （季均 vs 公告日）本身就差几个点，SONY 实测 0.36 vs 0.40。
    -> (修正后的 quarters 副本, {"n", "fixed": [...], "dropped": [...], "skipped": 原因或 None})"""
    pairs = []
    for i, q in enumerate(quarters):
        u = ok.get(q["date"])
        if u is None:
            continue
        for end, s in stmt.items():
            if 0 < (date.fromisoformat(q["date"]) - date.fromisoformat(end)).days <= Q_WIN_LAG:
                if u == ccy:
                    s_u, tol = s, STMT_TOL_LOCAL
                else:
                    r = fx_at(date.fromisoformat(q["date"])) if fx_at else None
                    if not r:
                        break
                    s_u, tol = s / r, STMT_TOL_FX
                pairs.append((i, end, s_u, tol))
                break
    info = {"n": len(pairs), "fixed": [], "dropped": [], "skipped": None}
    if not pairs:
        return quarters, info
    agree = [abs(quarters[i]["eps"] / s - 1) <= tol for i, _, s, tol in pairs if s]
    if sum(agree) * 2 <= len(pairs):          # 严格过半：2/4 吻合不足以证明同口径
        info["skipped"] = f"财报季度 EPS 与公告值口径对不上（{sum(agree)}/{len(pairs)} 季吻合），未用"
        return quarters, info
    out = [dict(q) for q in quarters]
    for i, end, s, tol in pairs:
        if not s or abs(out[i]["eps"] / s - 1) <= tol:
            continue
        rec = {"date": out[i]["date"], "period_end": end, "yahoo": out[i]["eps"], "stmt": s,
               "unit": ok[out[i]["date"]]}
        if out[i]["eps"] * s > 0 and abs(out[i]["eps"] / s - 1) <= STMT_MAX_FIX:
            info["fixed"].append(rec)
            out[i]["eps"] = s
        else:
            # SONY 季末 2025-12：公告值 +0.40 美元、财报 −169 日元——差太多 / 正负相反，两路
            # 都不敢信：这一季剔除（含它的 TTM 窗口不出点，网页 †），不拿哪一路去猜
            info["dropped"].append(rec)
    return out, info


def fx_lookup(fx_daily):
    """[(date, 1 美元 = ? 本币)] 升序 -> fn(date) = 当日或之前最近一个汇率（之前没有 -> None）。"""
    ds = [d for d, _ in fx_daily]

    def at(d):
        i = bisect.bisect_right(ds, d) - 1
        return fx_daily[i][1] if i >= 0 else None
    return at


def build_series(quarters, ok, closes, fx_at=None, key="pe_trailing"):
    """逐日 TTM PE：公告日之后的交易日才知道这季；最近 4 季必须全部放行且相邻公告间隔在
    Q_GAP 内；最后一次公告离这天超过 Q_GAP 上限 = 后面的季度没给全，也不出（不然旧窗口会一直当成
    现在的）。ok = {公告日: 币种}；本币季度按当日汇率 fx_at(date) 换美元（取不到汇率的日子
    跳过）。closes = [(date, close)]。-> [{"date", key, "ttm_eps", "ttm_period"}]。纯函数。"""
    out, i = [], 0
    for d, px in closes:
        ds = d.isoformat()
        while i < len(quarters) and quarters[i]["date"] < ds:
            i += 1
        win = quarters[max(0, i - 4):i]
        if len(win) < 4 or any(q["date"] not in ok for q in win):
            continue
        said = [date.fromisoformat(q["date"]) for q in win]
        if (d - said[-1]).days > Q_GAP[1] or any(
                not Q_GAP[0] <= (b - a).days <= Q_GAP[1] for a, b in zip(said, said[1:])):
            continue
        ttm = 0.0
        for q in win:
            if ok[q["date"]] == "USD":
                ttm += q["eps"]
                continue
            r = fx_at(d) if fx_at else None
            if not r:
                ttm = None
                break
            ttm += q["eps"] / r
        if not ttm or ttm <= 0:
            continue
        out.append({"date": ds, key: px / ttm, "ttm_eps": ttm, "ttm_period": win[-1]["date"]})
    return out


def _window(series, start, key):
    """窗口内按 pe_band 规则剔近零（EPS < 窗口中位 25%）后的序列。"""
    s = [x for x in series if x["date"] >= start]
    if not s:
        return s
    floor = 0.25 * pb.pctile(sorted(x["ttm_eps"] for x in s), 50)
    return [x for x in s if x["ttm_eps"] >= floor]


def summarize_series(series, last_px_date, key="pe_trailing", stale_days=7, min_days=250):
    """-> 与 pe_rank.summarize 同形的 dict（pe/date/fresh/ttm_period/days10/thin/r10/r5/r3/p3）。
    10y、5y 各自窗口剔近零；3y = 5y 剔后序列的近 3 年段（与 pe_band recent 子窗同源）。纯函数。"""
    s10 = _window(series, pb.years_ago(10).isoformat(), key)
    if not s10:
        raise RuntimeError("Yahoo 季度 EPS 排出的有效 TTM 序列为空")
    cur = s10[-1]
    x = cur[key]
    sv10 = sorted(v[key] for v in s10)
    s5 = _window(series, pb.years_ago(5).isoformat(), key)
    sv5 = sorted(v[key] for v in s5)
    start3 = pb.years_ago(3).isoformat()
    sv3 = sorted(v[key] for v in s5 if v["date"] >= start3)
    ok3 = len(sv3) >= min_days
    lag = (last_px_date - date.fromisoformat(cur["date"])).days
    return pb.blank_redundant_windows({"pe": x, "date": cur["date"], "fresh": lag <= stale_days,
            "ttm_period": cur["ttm_period"], "days10": len(sv10), "thin": len(sv10) < min_days,
            "r10": pb.rank_of(sv10, x) if len(sv10) >= min_days else None,
            "r5": pb.rank_of(sv5, x) if len(sv5) >= min_days else None,
            "r3": pb.rank_of(sv3, x) if ok3 else None,
            "p3": {q: pb.pctile(sv3, q) for q in (10, 25, 50, 75, 90)} if ok3 else None},
        s10[0]["date"])


# ---- 联网 ----

def fx_history(ccy, start, end):
    """[(date, 1 美元 = ? 本币)] 日序列（yfinance 的 {ccy}=X）。USD -> []。

    方向：Yahoo 的 {ccy}=X 对所有币种都是「1 美元 = ? 本币」（2026-11-18 实测 EUR=X 0.911、
    TWD=X 32.9、GBP=X 0.759、JPY=X 159.4；对应 {ccy}USD=X 是倒数 1.097 / 0.0304 / 1.317）。
    本模块一律「本币 ÷ 汇率 = 美元」。fetch_facts 用的是 {ccy}USD=X（美元/本币，乘）——两边
    方向相反但各自自洽，不要混用；sanity_fx 兜住拿错报价的情况。"""
    if ccy == "USD":
        return []
    import yfinance as yf
    px = yf.Ticker(f"{ccy}=X").history(start=start, end=end)["Close"].dropna()
    out = [(d.date(), float(v)) for d, v in px.items()]
    if out:
        inv = yf.Ticker(f"{ccy}USD=X").history(period="5d")["Close"].dropna()
        sanity_fx(out[-1][1], float(inv.iloc[-1]) if len(inv) else None, ccy)
    return out


def sanity_fx(local_per_usd, usd_per_local, ccy, tol=0.05):
    """{ccy}=X 与 {ccy}USD=X 应互为倒数：不是 -> 报价方向拿错了，抛 RuntimeError（整组不出，
    不带着反向汇率往下算）。对照取不到时不拦。纯函数。"""
    if usd_per_local and abs(local_per_usd * usd_per_local - 1) > tol:
        raise RuntimeError(f"{ccy} 汇率方向对不上：{ccy}=X {local_per_usd:.5g} × "
                           f"{ccy}USD=X {usd_per_local:.5g} ≠ 1")


def fx_annual(annual, fx_daily, ccy):
    """各财年平均汇率（1 美元 = ? 本币）。USD -> 1；该财年日数据不足 200 天的不给。纯函数。"""
    if ccy == "USD":
        return {e: 1.0 for e in annual}
    out = {}
    for e in annual:
        a = date.fromisoformat(e) - timedelta(days=365)
        seg = [v for d, v in fx_daily if a < d <= date.fromisoformat(e)]
        if len(seg) >= 200:
            out[e] = sum(seg) / len(seg)
    return out


def foreign_reading(t, inputs, tk, last_px_date, stale_days=7, min_days=250):
    """外国发行人的 TTM PE 读数 -> summarize 同形 dict + src/xcheck，或 {"err": 原因}。不抛。"""
    try:
        quarters = parse_yahoo_quarters(tk.get_earnings_dates(limit=100))
        if len(quarters) < 4:
            return {"err": f"{t} Yahoo 季度 EPS 不足 4 季"}
        ccy, annual, splits = load_annual(inputs)
        if not annual:
            return {"err": f"{t} 20-F 没有年度摊薄 EPS，无从核对 Yahoo 季度数"}
        if (last_px_date - date.fromisoformat(max(annual))).days > ANNUAL_MAX_AGE:
            return {"err": f"{t} 最新一份 20-F 只到 {max(annual)}，太旧，核对不了 Yahoo 最近几季"}
        lo = (date.fromisoformat(min(annual)) - timedelta(days=370)).isoformat()
        fx_daily = fx_history(ccy, lo, (last_px_date + timedelta(days=1)).isoformat())
        fx = fx_annual(annual, fx_daily, ccy)
        ratio, inferred = ADR_RATIO.get(t), False
        if ratio is None:
            ratio, inferred = infer_ratio(quarters, annual, fx, ccy), True
            if ratio is None:
                return {"err": f"{t} 推不出 ADR 换股比（Yahoo 与 20-F 换算对不上）"}
        checks = crosscheck(quarters, annual, fx, ratio, ccy)
        ok, tail = accepted_quarters(quarters, checks)
        if ok is None:
            return {"err": f"{t} Yahoo 季度 EPS 未通过 20-F 核对：{tail}"}
        fx_at = fx_lookup(fx_daily)
        try:
            stmt = parse_statement_eps(tk.quarterly_income_stmt)
        except Exception:  # noqa: BLE001 —— 财报这一路取不到只是少一道对照
            stmt = {}
        quarters, recon = reconcile_statement(quarters, ok, stmt, ccy, fx_at)
        ok = {d: u for d, u in ok.items() if d not in {r["date"] for r in recon["dropped"]}}
        closes = [(d.date(), float(v)) for d, v in inputs["hist"]["Close"].dropna().items()]
        m = summarize_series(build_series(quarters, ok, closes, fx_at),
                             last_px_date, stale_days=stale_days, min_days=min_days)
    except Exception as e:  # noqa: BLE001
        msg = str(e).splitlines()[0][:100] if str(e) else type(e).__name__
        return {"err": f"{t} Yahoo 季度兜底失败：{msg}"}
    m["src"] = "yahoo"
    sup = inputs.get("supplement") or {}
    m["xcheck"] = {"ccy": ccy, "ratio": ratio, "ratio_inferred": inferred, "tail": tail,
                   "years": checks[-6:], "n_ok": sum(c["ok"] for c in checks),
                   "n": len(checks), "units": sorted({c["unit"] for c in checks if c["ok"]}),
                   "splits": splits,
                   "stmt": recon,
                   # 最新 20-F 是否取自申报原文（companyfacts 漏收，filing_xbrl 补的）
                   "supplement": ({k: sup[k] for k in ("form", "report_date", "filed")}
                                  if sup.get("accession") else None)}
    # 一致预期（earnings_estimate / eps_trend）与公告值同属 Yahoo 分析师口径、币种相同（ASML
    # 季度预期 10.76 vs 实际 12.93 都是欧元；TSM 4.52 vs 4.60 都是每 ADR 美元）：最新一季的币种
    # 就是前瞻 PE 分母的币种。pe_rank 用它把一致预期折成美元，不然美元收盘 ÷ 欧元 EPS。
    # 最新一季被剔了（公告值和财报差太多）就看再前一季的：币种没变，变的只是那一季的数不可信
    last_unit = next((ok[q["date"]] for q in reversed(quarters) if q["date"] in ok), None)
    m["xcheck"]["eps_ccy"] = last_unit
    m["xcheck"]["fx_now"] = (fx_at(last_px_date) if last_unit and last_unit != "USD" else None)
    return m


def source_note(m):
    """来源脚注一句（md 与网页悬停同源）。纯函数。"""
    x = m["xcheck"]
    yrs = [c for c in x["years"] if c["yahoo"] is not None]
    last = yrs[-1] if yrs else None
    units = x.get("units") or ["USD"]
    loc = [u for u in units if u != "USD"]
    unit_s = ("美元" if not loc else
              f"币种逐年判定：{'美元与 ' if 'USD' in units else ''}{'/'.join(loc)}，"
              f"{'/'.join(loc)} 季度按当日汇率换美元")
    s = (f"外国发行人（20-F 无季度 XBRL）：TTM 分子 = Yahoo 季度 EPS（每 ADR，{unit_s}），"
         f"经 20-F 年度 EPS 核对 {x['n_ok']}/{x['n']} 年通过（±{XCHECK_TOL:.0%}，"
         f"{x['ccy']} 按年均汇率、1 ADR = {x['ratio']:g} 股{'（推断）' if x['ratio_inferred'] else ''}）")
    for sp in x.get("splits") or []:
        s += f"；20-F 年度数已按拆股归一（{sp['fy_end'][:4]} 年起重述，比例 {sp['factor']:g}）"
    if last:
        s += (f"；最近核对 FY 至 {last['fy_end']}：Yahoo {last['yahoo']:.2f} vs 20-F "
              f"{last['sec']:.2f} {last.get('unit') or ''}").rstrip()
    if x["tail"]:
        # 只写事实（手上最新 20-F 是哪年、之后几季没核对），不断言「年报未出」：SEC 接口漏收
        # 年报时（2026-04-09 起的 IFRS 20-F），旧写法让 TSM 显示「7 季年报未出」，而 FY2025
        # 20-F 4/16 就交了。带上年份，补数失败时读者也看得出手上的年报旧了
        fy = max((c["fy_end"] for c in x.get("years") or []), default=None)
        s += f"；20-F{f'（FY 至 {fy}）' if fy else ''}之后的 {x['tail']} 季暂未核对"
    sup = x.get("supplement")
    if sup:
        s += (f"；FY 至 {sup['report_date']} 的 {sup['form']}（{sup['filed']} 交）SEC 数据接口"
              "未收录，取自申报原文 XBRL")
    st = x.get("stmt") or {}
    if st.get("skipped"):
        s += f"；{st['skipped']}"
    elif st.get("n"):
        s += f"；最近 {st['n']} 季已与 Yahoo 财报季度摊薄 EPS 逐季对照"
        for f in st["fixed"]:
            s += (f"，季末 {f['period_end']} 公告值 {f['yahoo']:.2f} ≠ 财报 {f['stmt']:.2f}"
                  f" {f['unit']}，采用财报")
        for f in st.get("dropped") or []:
            s += (f"，季末 {f['period_end']} 公告值 {f['yahoo']:.2f} 与财报 {f['stmt']:.2f}"
                  f" {f['unit']} 差太多，该季剔除（含它的 TTM 窗口不出点）")
    return s + "。营业线 / 一次性项还原不适用"
