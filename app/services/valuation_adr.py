# -*- coding: utf-8 -*-
"""ADR 比例与股数口径的校准（纯函数，无 IO）：raw 比例、简单分数窗口、年报封面对拍、
股数序列停更判断。

从 valuation_service 拆出（2026-12）。封面比例的解析在 adr_cover.py。
"""
from __future__ import annotations

import csv
import io
import math
from datetime import date
from fractions import Fraction


# 真实 ADR 比例（1 ADR = raw 普通股）的量级边界。XBRL 股数量纲错把真实比例 r 乘上
# 10^±3/±6，边界不能压在 r×10^±3 上——压上去等于抛硬币，口径噪声动几个百分点
# 结论就翻（0.05 这个直觉值恰是 ENIC 的 50×10^-3，实测 raw = 0.050003）。
# 2026-09-30 用生产 fetch_facts + yfinance 对 69 只 ADR 实测，出得了数的 50 只：
# 真实比例最小 0.1025（BIDU：XBRL 稀释股数停在 2010 年，当时 10 ADS = 1 股），
# 最大 476（BLRX）；FENG 43、CMCM 49 之后下一只就是 NCTY 149，50~149 之间没有。
# 另两只是真量纲错：PAM 股数按百万入库（1360，raw 2.5e-05）、ENIC 按千股入库
# （raw 0.0500）。两个边界都取 70×10^∓3，落在 50 与 149 两簇的缝里：
# 下限 0.07：离最小真实比例 0.1 有 1.4 倍余量（TSLA 两侧口径噪声实测 10.4%）；
#   比例 < 70 的票少三个零、少六个零都抓得到（MCD、PAM、ENIC）。
# 上限 7×10^4：任何比例 >= 0.1 的票多六个零都 >= 10^5，抓得到；离实测最大的
#   476 有两个数量级。
# 盲区：比例 < 70 的票多三个零抓不到（本土票比例 1 → raw ≈ 1000）——真实比例
# 实测已到 476，这个方向在量级上与真 ADR 分不开；PR #27 对拍 114 只票查出的
# 量纲错全是少零的方向。
_ADR_RATIO_MIN, _ADR_RATIO_MAX = 0.07, 7e4

# (0.5, 2) 带内的非整数 ADR 比例。2026-09-30 核 20-F 封面：SKM「each representing
# five-ninths of one share」（raw 0.556）、GOTU「every three ADSs representing two
# Class A」（raw 0.694）；HDB 封面是 1 ADS = 3 股，但 XBRL 稀释股数停在 2025 年 1:1
# 送股之前，对 XBRL 口径就是 3/2（raw 1.490）。此前一律按「股数口径噪声」回退 1.0，
# 每股值差 1.5~1.8 倍，只剩一条黄旗。
# 候选：单位数分子分母的最简分数，且离 1:1 至少 1.35 倍（门槛落在 4/3 与 7/5 之间）。
# 更近的与股数口径噪声分不开：比例已核实的票，新鲜序列上的噪声实测到 13%（VOD）、
# 10.4%（TSLA）、9.3%（WB，1 ADS = 1 股）——TSLA 0.8963 离 8/9 只有 0.8%；4/3 的
# 窗口 (1.23, 1.44) 会吞掉 HMC 用停更季度股数算出的 1.32。
# 容差分两档，窗口内取最近：分母 <= 3 的（2/3、3/2、5/3）与整数/半数同为 8%；分母
# 4~9 的只认 1% 内的命中——1% 让这 9 个窗口互不重叠，SKM 离 5/9 只有 0.1%。不能一刀切
# 取最近：GOTU 0.694 离 2/3 4.1%、离 5/7 只有 2.8%，统一 5% 就判成 5/7（先写的版本
# 栽在这里）。CANF（封面 1 ADS = 2 股、股本一年内大幅扩张，raw 0.768）离 2/3 15%、
# 离 5/7 7.6%，两档都进不去，留在回退分支。
# 分母 <= 3 的窗口把 (0.61, 0.72) 与 (1.38, 1.80) 整段盖住，这两段里分数本身几乎不提供
# 证据——证据来自调用方的两道门：最新年报是 20-F（TSLA 这类 10-K 发行人不走这里）；
# XBRL 股数与财务数据同期——股数停在拆股/送股之前、财务数据却已过去，raw 就被拆股
# 倍数带偏（HMC 季度序列停在 2021 年拆股前，raw 1.32），落到哪个分数上都是巧合。
# HDB 过得了这道门：它的财务数据同样停在送股前，3/2 对这套口径是对的。
# 两道门都过、分数又对不上的，照旧回退 1.0 + 黄旗。
_ADR_FRAC_MIN_DEV = 1.35

_ADR_FRAC_TOL_SIMPLE, _ADR_FRAC_TOL_TIGHT = 0.08, 0.01

_ADR_FRACTIONS = tuple(sorted({
    Fraction(p, q) for p in range(1, 10) for q in range(2, 10)
    if 0.5 < p / q < 2 and Fraction(p, q).denominator > 1
    and max(p / q, q / p) >= _ADR_FRAC_MIN_DEV}))

def _adr_calibration(price: float, mcap: float, shares_ord_m: float, *,
                     files_20f: bool = False,
                     shares_current: bool = True) -> tuple[float, float | None]:
    """ADR 比例标定 -> (adr_multiple, 口径失配比例|None)。纯函数（0018 抽出可单测）。

    yfinance 价是 ADR 价、XBRL 股数是普通股（TTM 加权稀释）：mcap÷普通股数反推
    每普通股隐含价，price÷隐含价即 ADR 比例（TSM 1:5）。ADR 比例绝大多数是整数或
    半数（2 普通股=1 ADR → 2；1 ADR=0.5 普通股 → 0.5），(0.5, 2) 内既不落 1±8% 也
    不落半数容差的值多半不是 ADR，是两侧股数口径的噪声——yfinance 市值隐含股数与
    XBRL 加权稀释股数本就能差几个百分点（回购/增发期两口径结构性分叉）。此前这类值
    原样放行：TSLA 实测 0.8963 被当成「1 ADR=0.896 普通股」发货——美股普通票挂上
    假 ADR 口径、shares 被 rebase、带子与每股值口径混掉。现在回退 adr_multiple=1.0
    并返回失配比例（进 caliber 说明 + 引擎全局黄旗），shares 保持 XBRL 稀释口径。

    例外是 20-F 发行人的简单分数（SKM 5/9、GOTU 2/3，见 _ADR_FRACTIONS）：只在
    files_20f（最新年报是 20-F）且 shares_current（XBRL 股数与财务数据同期）时才试，
    落进候选窗口（分母 <= 3 为 ±8%，其余 ±1%）就按分数折股、不报失配。10-K 发行人
    即使挂 ADS（ONC 13、ZLAB 10）比例也是整数，整数分支照管，不需要分数。今天会被
    snap 的值一个不变：分数只接管原先落进回退分支的那部分。

    外圈 (0, 0.5] 与 [2, ∞) 只在真实 ADR 的量级内（_ADR_RATIO_MIN~MAX）维持原行为
    （整数 snap / 原样放行）；出了这个量级抛 RuntimeError。此前外圈无条件放行：
    MCD 的 XBRL 股数少六个零（711.1 股），raw = 1.005e-06 被当成「1 ADR = 1e-06
    普通股」，股数 rebase 后碰巧对、prompt 里多一条荒谬口径。两侧谁错这里分不清，
    回退 1.0 会让每股值差 10^6 倍，照旧放行是把错吸收成看似合理的输出——只能停。"""
    raw = _adr_raw(price, mcap, shares_ord_m)
    if not _ADR_RATIO_MIN <= raw <= _ADR_RATIO_MAX:  # NaN 也落这里
        raise RuntimeError(_adr_scale_message(price, mcap, shares_ord_m, raw))
    if abs(raw - 1) < 0.08:
        return 1.0, None
    snapped = round(raw)
    if snapped >= 2 and abs(raw / snapped - 1) < 0.08:
        return float(snapped), None
    # 半数 ADR（1 ADR = 0.5 普通股）真实存在——与整数分支同构的容差 snap
    if abs(raw - 0.5) < 0.04:
        return 0.5, None
    if 0.5 < raw < 2.0:
        if files_20f and shares_current:
            hits = [f for f in _ADR_FRACTIONS if abs(raw / f - 1) < (
                _ADR_FRAC_TOL_SIMPLE if f.denominator <= 3 else _ADR_FRAC_TOL_TIGHT)]
            if hits:
                return float(min(hits, key=lambda f: abs(raw / f - 1))), None
        return 1.0, abs(raw - 1)
    return raw, None

def _adr_raw(price: float, mcap: float, shares_ord_m: float) -> float:
    """XBRL 稀释股数 ÷ 市值隐含股数 = 每 ADS 折多少 XBRL 口径普通股（市值为 0 时按 1）。"""
    implied = mcap / (shares_ord_m * 1e6)
    return price / implied if implied > 0 else 1.0

# 年报封面比例（第二个证人）与 raw 对拍。封面是 ADS 与**当前**普通股的比例，raw 是
# ADS 与 **XBRL 口径**普通股的比例，两者之比 q 说明 XBRL 股数与现在差多少：
# - 8% 内：一致，用封面比例
# - 对不上、XBRL 股数又陈旧（BIDU 停在 2010，q = 1/78；FENG 停在 2011，q = 0.90）：
#   XBRL 口径本身已不代表今天，信市值隐含股数，黄旗说明。放在漂移档之前——否则
#   FENG 会按 15 年前的股数折算，黄旗还写「按 XBRL 股数口径」
# - 1.5 倍内：股本漂移（回购/增发/可转债摊薄，实测 JOYY 8.8%、VOD 13%、HMC 20%、
#   IMRN 28.5%），按封面比例 + XBRL 口径，失配比例进黄旗——与 TSLA 回退同一语义
# - 离拆股倍数 2/3/4/5/10（或其倒数）8% 内：XBRL 股数与封面不在同一股本口径上
#   （HDB 1:1 送股在 XBRL 期之后，q = 0.497），按 XBRL 口径折成 封面×倍数，黄旗说明。
#   封面自己也会错：MFG 2026-06 的 20-F 封面（dei:Security12bTitle）写 1 ADS = 2 股，
#   东京 8411.T 股价折算实为 0.198（疑为 2020 年 1 合 10 之前的旧比例没改，未核）——
#   q = 0.103，同样落在这一档：数值跟市场，旗把两边都说出来
# - 都不是（XBRL 股数与财务数据同期）（CANF 封面 2、raw 0.768，差 2.6 倍）：分不清哪边
#   错，押错了每股值就差这么多倍——停（与 _ADR_RATIO_MIN/MAX 越界同型）
_ADR_COVER_DRIFT = 1.5

_ADR_SPLIT_FACTORS = (2, 3, 4, 5, 10)

def _adr_cover_check(raw: float, cover: Fraction, *, shares_asof: str, shares_lag: int,
                     data_latest: str | None, quote: str = "") -> tuple[float, float | None, str | None]:
    """封面比例与 raw 对拍 -> (adr_multiple, 口径失配比例|None, 口径断层说明|None)。纯函数。
    quote 是解析出比例的封面原文片段：进断层说明和停止估值的报错——解析器读错时，
    人要能一眼看出来。"""
    c = float(cover)
    q = raw / c
    if abs(q - 1) < 0.08:
        return c, None, None
    lab = _adr_ratio_label(c)
    src = f"（原文「{quote[:80]}」）" if quote else ""
    if shares_lag > _SHARES_STALE_DAYS:
        return raw, None, (
            f"XBRL 稀释股数停在 {shares_asof}（比财务数据 {data_latest} 早 {shares_lag} 天），"
            f"与年报封面 1 ADS = {lab} 股对不上（每 ADS 折 {raw:.3g} 股）——shares 按市值隐含股数")
    if 1 / _ADR_COVER_DRIFT <= q <= _ADR_COVER_DRIFT:
        return c, abs(q - 1), None
    for k in _ADR_SPLIT_FACTORS:
        for f in (k, 1 / k):
            if abs(q / f - 1) < 0.08:
                m = c * f
                return m, None, (
                    f"年报封面载明 1 ADS = {lab} 股{src}，按 XBRL 稀释股数（{shares_asof}）反推每 ADS "
                    f"折 {raw:.3g} 股，{'少' if f < 1 else '多'}了约 {k} 倍——XBRL 股数与封面不在"
                    "同一股本口径上：拆股/送股/合股发生在 XBRL 期之后、股本大幅变动、"
                    "yfinance 市值口径错，或封面比例本身没更新。已按 XBRL 口径折成 "
                    f"1 ADR = {_adr_ratio_label(m)} 股（shares ≈ 市值隐含股数），请对照原始股价核实")
    raise RuntimeError(
        f"年报封面载明 1 ADS = {lab} 股{src}，按 XBRL 稀释股数（{shares_asof}）反推每 ADS 折 "
        f"{raw:.3g} 股，差 {max(q, 1 / q):.2g} 倍——不是拆股/送股的整数倍，XBRL 股数又与财务"
        "数据同期：分不清是 XBRL 期后股本大变（增发/回购）还是 yfinance 市值错。按封面比例"
        "折股、按市值隐含股数各押一边，押错了每股值就差这么多倍——停止估值、不进判断层；"
        "先核对 facts.json 的 shares_diluted_* 与 yfinance marketCap")

def _annual_report_file(manifest_csv: str) -> str | None:
    """filings 清单里最新一份年报主文档（10-K / 20-F，不含 EX-13 等附件）的文件名。"""
    rows = [r for r in csv.DictReader(io.StringIO(manifest_csv))
            if (r.get("form") or "").strip() in ("10-K", "20-F")]
    if not rows:
        return None
    return max(rows, key=lambda r: r.get("reportDate") or r.get("filingDate") or "")["file"]

def _share_caliber(adr_multiple: float, adr_mismatch: float | None,
                   shares_asof: str, shares_lag: int, data_latest: str | None,
                   cover: Fraction | None = None, basis_note: str | None = None) -> str:
    """股数/ADR 口径的 caliber 说明（进判断层 prompt）。纯函数，便于单测。
    cover 是年报封面载明的比例（adr_cover.parse_ads_ratio），basis_note 是
    _adr_cover_check 判出的口径断层说明。"""
    out = ""
    if cover is not None and (cover != 1 or adr_multiple != 1.0):
        out += f"\n口径说明：价格为 ADR 价（年报封面载明 1 ADS = {_adr_ratio_label(float(cover))} 普通股"
        if abs(adr_multiple - float(cover)) > 1e-9:
            out += f"，按 XBRL 股数口径折成 1 ADR = {_adr_ratio_label(adr_multiple)} 股"
        out += "），shares 已折为 ADR 等效股数；你输出的 fwd_shares 也用 ADR 等效口径。"
        if basis_note:
            out += basis_note
    elif adr_multiple != 1.0:
        out += (f"\n口径说明：价格为 ADR 价（1 ADR = {_adr_ratio_label(adr_multiple)} "
                "普通股），shares 已折为 ADR 等效股数；你输出的 fwd_shares 也用 ADR 等效口径。")
        if Fraction(adr_multiple).limit_denominator(9) in _ADR_FRACTIONS:
            out += ("该比例由市值隐含股数反推、取最近的简单分数（非 20-F 原文）；"
                    "SECTIONS 若载明不同的 ADS 比例，在 rationale 里指出。")
    if adr_mismatch is not None:
        why = ("按年报封面比例折算后" if cover is not None else
               "未落在可认定的 ADR 比例上，判定为股数口径噪声而非 ADR，已按 1 ADR=1 股处理")
        out += (f"\n口径说明：市值隐含股数与 XBRL 稀释股数差 {adr_mismatch:.1%}（{why}）"
                "——shares 取 XBRL 加权稀释股数，net_cash/每股值一律按 XBRL 股数口径。")
    if shares_lag > _SHARES_STALE_DAYS and not basis_note:
        out += (f"\n口径说明：XBRL 稀释股数最新一期是 {shares_asof}，比财务数据"
                f"（{data_latest}）早 {shares_lag} 天——期间的拆股/送股/回购"
                "都没进 shares；fwd_shares 以 SECTIONS 原文的最新股本推算。")
    return out

def _adr_ratio_label(m: float) -> str:
    """ADR 比例的展示文案：5/9、2/3 这类除不尽的分数写成 p/q，其余照 :g。
    0.555556 印在 prompt/报告里没人认得出是 20-F 封面上的 five-ninths。"""
    f = Fraction(m).limit_denominator(9)
    if f.denominator in (3, 6, 7, 9) and abs(float(f) - m) < 1e-9:
        return f"{f.numerator}/{f.denominator}"
    return f"{m:g}"

def _files_20f(latest: dict) -> bool:
    """最新一份年报是 20-F（外国私人发行人）而不是 10-K。latest 是
    edgar.company_info()["latest"]：{form: {"filingDate", "reportDate"}}。
    改报 10-K 的（ONC、ZLAB，仍挂 ADS）按最新一份算 10-K。"""
    f20 = (latest.get("20-F") or {}).get("filingDate") or ""
    f10 = (latest.get("10-K") or {}).get("filingDate") or ""
    return f20 > f10  # 没有 20-F 时 "" 不大于任何日期

# 股数序列「停更/陈旧」的门槛：落后一年以上（季度序列落后年度序列、股数落后财务数据）
_SHARES_STALE_DAYS = 366

def _diluted_share_series(facts: dict) -> dict:
    """估值用的稀释股数序列：季度优先（最近一季的加权），季度序列停更——最新一期
    落后年度序列一年以上——才改用年度。HMC 的季度序列停在 2021-12（拆股前 17.2 亿
    股）而年度到 2025-03，TM 停在 2020-12、IX 停在 2023-12；旧写法 quarterly or
    annual 拿停更的季度股数去算 ADR raw（HMC 1.32，真实比例 3）。
    只在停更时才换：10-K 公布后到下一份 10-Q 之前，年度期末本来就比季度新一个季度，
    但全年加权比最近一季的加权更旧，那时不能换。"""
    q = facts.get("shares_diluted_quarterly") or {}
    a = facts.get("shares_diluted_annual") or {}
    if q and a and _days_between(list(q)[-1], list(a)[-1]) > _SHARES_STALE_DAYS:
        return a
    return q or a

def _days_between(earlier: str, later: str) -> int:
    return (date.fromisoformat(later) - date.fromisoformat(earlier)).days

def _adr_scale_message(price: float, mcap: float, shares_ord_m: float,
                       raw: float) -> str:
    """_adr_calibration 越界时的报错文案：两侧股数原数照印（不许让格式把 10^-6
    舍成 0.00x，见 MCD 跳变哨兵的教训），并按是否落在千进制格点上区分病因。"""
    xbrl = shares_ord_m * 1e6
    if not (raw > 0 and math.isfinite(raw)):
        return (f"现价/市值/股数不是正的有限数（现价 {price!r}、市值 {mcap!r}、"
                f"XBRL 稀释股数 {xbrl!r}），无法标定 ADR 比例，停止估值、不进判断层")
    lg = math.log10(raw)
    on_grid = abs(lg - 3 * round(lg / 3)) <= 0.2
    if not on_grid:
        cause = ("不在千进制格点上，可能是 ADR 比例叠加量纲错、多类股/Up-C 两侧计入的"
                 "股本范围不同，或 yfinance 市值本身错")
    elif raw < 1:
        cause = ("恰落在千进制格点上，多半是 XBRL 股数量纲错（千股/百万股按原数入库、"
                 "iXBRL scale 漏标，如 MCD 2024 起的 732.3）")
    else:
        cause = ("恰落在千进制格点上，多半是量纲错（XBRL 股数多乘了一次 scale，"
                 "或 yfinance 市值少了同样的零）")
    return (f"市值与 XBRL 股数的量级对不上：XBRL 稀释股数 {xbrl:,.0f} 股，"
            f"市值÷现价隐含 {mcap / price:,.0f} 股，前者是后者的 {raw:.3g} 倍"
            f"（约 10^{round(lg) if on_grid else f'{lg:.1f}'}），超出真实 ADR 比例的"
            f"量级（本闸放行 1 ADR = {_ADR_RATIO_MIN:g}~{_ADR_RATIO_MAX:g} 普通股）。"
            f"{cause}。分不清哪一侧错：按这个比例折算股数、回退 1 ADR = 1 股各押一边，"
            "押错了每股值就差同样倍数——停止估值、不进判断层；"
            "先核对 facts.json 的 shares_diluted_* 与 yfinance marketCap")
