# -*- coding: utf-8 -*-
"""估值引擎：facts JSON + 假设 config JSON -> valuation JSON。

用法: python engine.py CONFIG.json FACTS.json OUT.json [MANIFEST.csv]

config 由分析者（人或 LLM 判断层）编写，schema 见 valuation/README.md：
所有数字计算在此确定性完成——LLM 只负责定假设并注明出处，不碰算术。
standard 模式：PE 法（下一财年 EPS × 目标 PE）、十年两段式 FCFF DCF、SOTP/倍数法。
financials 模式（银行/券商/fintech）：PE 法 + P/TBV 法（附 Gordon 公式
justified P/TBV = (ROTE−g)/(WACC−g) 交叉参考）；DCF/SOTP 对金融股不适用。
"""
import csv
import io
import json
import math
import os
import re
import sys
from datetime import date, timedelta

import holdings_evidence
from xbrl_basis import consecutive

cfg = json.load(open(sys.argv[1], encoding="utf-8"))
facts = json.load(open(sys.argv[2], encoding="utf-8"))
OUT = sys.argv[3]
manifest = open(sys.argv[4], encoding="utf-8").read() if len(sys.argv) > 4 else ""
# argv[5]（0025，可选）：sections.json 路径。引擎此前看不到财报摘录，于是
# accounting_estimate_changes 这类"必填字段"只能查形状、无法与原文对账。
# 可选参数 = 老调用点（含全部测试）四参数照常工作。读不到就当没有，不阻断。
SECTIONS_RAW = ""
if len(sys.argv) > 5:
    try:
        SECTIONS_RAW = open(sys.argv[5], encoding="utf-8").read()
    except OSError:
        SECTIONS_RAW = ""
# argv[6]（可选）：财报全文纯文本 {文件名: 正文}，核对战略持股金额的出处用。没传 = 不核对
# （老调用点逐位不变）；传了却读不出来 = None，有持股申报时打黄旗，不装作核对过。
FILING_TEXTS, FILING_TEXTS_GIVEN = None, len(sys.argv) > 6
if FILING_TEXTS_GIVEN:
    try:
        FILING_TEXTS = json.load(open(sys.argv[6], encoding="utf-8"))
        FILING_TEXTS = FILING_TEXTS if isinstance(FILING_TEXTS, dict) and FILING_TEXTS else None
    except (OSError, ValueError):
        FILING_TEXTS = None

MODE = cfg.get("mode", facts.get("mode", "standard"))

# ★ blend 权重政策（数字须按自己的纪律定；默认全 1 = 等权，历史行为逐位不变）。
# 「95% 的情况实际用的是倍数」的立场 argue 倍数腿占大头——但 DCF 腿留着有实证
# 价值（终值占比红旗、tv_pv 阈值巡航都是它抓的），所以做成权重而不是砍腿。
# 环境变量覆盖（非负，按当次参与综合的腿归一化）：
#   standard: VALUATION_BLEND_W_PE / _DCF / _SOTP；financials: _PE / _PTBV
# 权重随 valuation.json（blend_weights）进 Excel 综合公式与 compare/trend——
# 改权重 = 改口径，跨运行对比必须可见，不允许只活在环境变量里。
def _isnum(x):
    """数字判据：**排除 bool**，也排除 NaN 和无穷大。

        isinstance(True, (int, float))  ->  True    # Python 里 bool 是 int 的子类
        _isnum(True)                    ->  False   # 本函数存在的全部理由

    不排除的后果：JSON 里写 `"net_cash_impact_musd": true` 会悄悄通过校验、
    `float(True)` 变成 1.0、再被渲染成 "+1M"。校验器与引擎的金额/序列判断
    本来全踩这个洞（Copilot 在 PR #14 上点出两处，全仓实有 17 处，数处早于本轮）。

    ⚠️ 这段 docstring 自己被误伤过：批量把 `isinstance(..., (int, float))` 换成
    `_isnum(...)` 的正则扫全文件，把这里作为**反例**引用的 isinstance 也改了，
    于是解释变成了字面相反的意思（Copilot 在 PR #15 上点出）。
    改这类东西时正则不要扫注释和文档串。
    """
    return isinstance(x, (int, float)) and not isinstance(x, bool) and abs(x) < float("inf")


def _env_w(name):
    # nan/inf 必须挡在这里：float("nan") 不抛异常，max(nan, 0.0) 也照样返回 nan，
    # 于是 _wsum 变 nan、blend 变 nan，一路写进 valuation.json 并让 Excel 收到
    # 一个 `nan` 公式。非有限权重没有任何合法语义，直接退回 1.0（等权）。
    try:
        w = float(os.environ.get(name, 1) or 1)
    except ValueError:
        w = 1.0
    if not math.isfinite(w):
        print(f"⚠️  {name} 为非有限值（{os.environ.get(name)!r}），已退回等权 1.0")
        w = 1.0
    return max(w, 0.0)


BLEND_W = {"pe": _env_w("VALUATION_BLEND_W_PE"), "dcf": _env_w("VALUATION_BLEND_W_DCF"),
           "sotp": _env_w("VALUATION_BLEND_W_SOTP"), "ptbv": _env_w("VALUATION_BLEND_W_PTBV")}

# PE 锚口径声明（0029）：band=沿用历史 NTM 带中枢 / recent=按最近一年定价 / blend=折中。
# 必须与 app/services/valuation_checks.PE_REGIMES 逐字一致（tests/valuation/test_regime_gate.py 钉住）
PE_REGIMES = ("band", "recent", "blend")

# 营业线口径带的展示用常数税率（0031）：必须与 pe_band.OP_TAX 一致——同一常数用于
# 带子分母与这里的前瞻分母时在目标价里严格约掉（tests/valuation/test_op_band.py 钉住）
OP_TAX = 0.21


def _vintage(manifest_text, run_date, report_end=None):
    """从 manifest 提取"这份估值基于哪个报告期"——价值投资的第一个检查项就是数据新鲜度。

    report_end 只看定期报告(10-K/10-Q/20-F/6-K)——8-K 新闻稿附件的
    reportDate 是公布日,混进来会让时效块在 XBRL 还停留在上季度时显示
    "1 天前",把警示反向变成误导。8-K 行单独输出 pending_8k_announced。
    6-K 的 reportDate 也常填提交日（阿斯利康），看不出讲到哪一季；服务层认得出来，把算好的
    期末放进 cfg.report_end 传过来。"""
    try:
        rows = [r for r in csv.DictReader(io.StringIO(manifest_text)) if r.get("reportDate")]
        if not rows:
            return {}
        periodic = [r for r in rows if not r["form"].startswith("8-K")]
        if not periodic:
            return {}
        latest = max([r for r in periodic if r["reportDate"] == report_end] or periodic,
                     key=lambda r: (r["reportDate"], r["filingDate"]))
        age = (date.fromisoformat(run_date) - date.fromisoformat(latest["reportDate"])).days
        out = {"report_end": latest["reportDate"], "filed": latest["filingDate"],
               "age_days": age}
        pend = [r for r in rows if r["form"].startswith("8-K")
                and r["filingDate"] > latest["filingDate"]]
        if pend:
            out["pending_8k_announced"] = max(r["filingDate"] for r in pend)
        return out
    except Exception:
        return {}


def vintage_warnings(cfg, vintage, dividends_quarterly=None):
    """报告期口径 与 当前值 混用的时点一致性护栏 -> [[level, msg], ...]。

    net_cash 与整张资产负债表停在 report_end，而 fwd_shares / price 是当前值。
    报告期后的增发/回购/并购/分拆只进股数和股价，不进 net_cash——两个时点混用，
    龄越大偏差越大，方向随事件而反：
      增发 = 股数↑已计、现金↑未计 -> 系统性**低估**
      回购 = 股数↓已计、现金↓未计 -> 系统性**高估**
    实测（INTC 2026-08-30，龄 64 天）：8/18 完成的 $20B 增发，210.5M 股已进
    fwd_shares，$19.7B 现金没进 net_cash，净债务少算 4.2% 市值；该偏差又把 bear
    推出 P/FCF 界外触发假红旗，判断层为消红旗上修 bear.margins，越过 base 破坏排序。

    **一律 yellow，绝不 red**：red 会把这条打回判断层，而它是*数据事实*不是假设，
    判断层能"修"它的唯一途径就是扭曲假设——那正是上面那条级联的成因。
    v4（2026-09-06）加一档 **info**：事件已逐笔 reflected_in_net_cash=true 确认
    计入 net_cash 时降级为 info 留痕行——那是对账记录不是隐患，vintages 的
    yellows 计数不含它。

    dividends_quarterly：facts 里的季度分红序列。分红是股数差检查唯一的盲区
    （分红不改股数），所以近四季有没有分红决定文案分叉——对不分红的标的
    （AMZN 实测该序列为空、INTC 2024-08 起停发）再提"请确认分红流出"是噪音。
    判据放在函数内而不是调用点，接线才一起被测到（此前调用点恒传 True
    的变异逃过了全部用例）。措辞用"未见分红记录"而非"无分红"：这是证据不是
    事实断言——抽取真出洞时不该由这条替它打包票。

    纯函数（不读全局、不写 out），便于按 test_pure 的 ast 抽取手法直接单测。
    """
    vt = vintage or {}
    age = vt.get("age_days")
    declared = "post_period_capital_events" in cfg
    ppce = cfg.get("post_period_capital_events") or []
    mcap = cfg.get("mcap") or 0
    end = vt.get("report_end", "?")
    # financials cfg 没有 net_cash 假设（2026-09-06 起 fin 分支也走本护栏）——
    # 停在报告期的是整张资产负债表（TBV）。时点混用逻辑同构（TBV 停在
    # report_end，price/fwd_shares 是当前值；增发=权益已流入未计入 TBV →
    # P/TBV 腿系统性低估，回购反向），只是锚的名字不同。standard 文案逐字不变。
    _nc = cfg.get("net_cash")
    bs = f"net_cash={_nc:,.0f}M" if _isnum(_nc) else "TBV（报告期股东权益口径）"
    bs_name = "net_cash" if _isnum(_nc) else "TBV"

    if ppce:
        # amount_musd 是**现金流向**，不等于对 net_cash（现金−负债）的影响：
        # 发债现金 +25,000 而债务同增，净现金影响是 0。首版把两者混为一谈，
        # AMZN 2026-08-31 实测印出"净 +3,700M"（= 25,000 − 21,300），
        # 而真实的 net_cash 变化是 −21,300（判断层自己算对了，是警告在裸求和）。
        # 所以净额只认判断层显式给的 net_cash_impact_musd；缺了就不假装能算，
        # 明说这是现金流向合计。——"这笔钱对净现金影响多少"本身就是判断，
        # 不该由引擎按 kind 去猜（同 post_period_capital_events 的原始裁决）。
        def _amt(e):
            return float(e.get("amount_musd") or 0)

        def _impact(e):
            v = e.get("net_cash_impact_musd")
            return float(v) if _isnum(v) else None

        missing = [e for e in ppce if _impact(e) is None]
        parts = []
        for e in ppce:
            seg = f"{e.get('date', '?')} {e.get('kind', '?')} {_amt(e):+,.0f}M"
            imp = _impact(e)
            # 只在两者不一致时并列，避免每条都拖一个重复数字
            if imp is not None and round(imp) != round(_amt(e)):
                seg += f"（净现金 {imp:+,.0f}M）"
            parts.append(seg)
        desc = "；".join(parts)
        # v4 泄压阀（2026-09-06）：判断层已逐笔以 reflected_in_net_cash=true 确认
        # 计入 net_cash 时，「请确认已算进去」就从提醒变成了无法解除的噪音
        # （AAPL/MSFT 实测：net_cash_note 里已对完账，这条黄旗照样响）。有金额的
        # 事件全部确认 → 降级为 info 短行（build_report 仍渲染为 ⚠ 行，但 vintages
        # 的 yellows 计数不含 info——「可解除」就体现在这）；任何一笔有金额的事件
        # 缺确认 → 黄旗照旧。纯或有（担保或有 amount=0）无现金可对账，不要求确认。
        # 只认布尔 True："true"（字符串）不算，校验层已拒绝非布尔。
        material = [e for e in ppce
                    if abs(_amt(e)) > 0 or abs(_impact(e) or 0) > 0]
        # 纯或有清单（0022 C5）：material 为空时 all([]) 空真，旧文案照说「已逐笔
        # 确认计入 net_cash」——对从未确认过（甚至显式 reflected_in_net_cash=false）
        # 且无现金可对账的或有事件，这是凭空捏造的对账记录。降级 info 本身是对的
        # （或有事件无须确认），只有措辞要分叉：说清"无现金可对账"。
        if not material:
            note = str(cfg.get("ppce_note") or "").strip()
            return [["info",
                     f"期后资本事件 {len(ppce)} 笔均为或有/零现金事件（无现金可对账，"
                     f"无需 {bs_name} 确认）：{desc}"
                     + (f"。{note}" if note else "")]]
        if all(e.get("reflected_in_net_cash") is True for e in material):
            note = str(cfg.get("ppce_note") or "").strip()
            return [["info",
                     f"期后资本事件 {len(ppce)} 笔已声明并逐笔确认计入 "
                     f"{bs}：{desc}"
                     + (f"。{note}" if note else "")]]
        if missing:
            head = (f"现金流向合计 {sum(_amt(e) for e in ppce):+,.0f}M"
                    f"——{len(missing)}/{len(ppce)} 笔未给 net_cash_impact_musd，"
                    "**不等于净现金影响**（发债即现金增、债务同增、净现金不变）")
        else:
            net = sum(_impact(e) for e in ppce)
            head = (f"对净现金影响 {net:+,.0f}M"
                    + (f"，占市值 {abs(net) / mcap:.1%}" if mcap else ""))
        return [["yellow", f"期后资本事件已声明（{head}）：{desc}。"
                           f"请确认 {bs} 已把它们算进去——"
                           f"引擎不自动调整，{bs_name} 的最终值由判断层负责"]]
    if age is None or age <= 45:
        return []

    # 声明 [] 不足以静默：AAPL 2026-08-31 实测——判断层把 fwd_shares 从 14,715 减到
    # 14,560（明确建模了净回购），net_cash 却停在报告期 +62,173M 一分没扣，然后写 []
    # 把警告关掉。10-Q 摆着九个月回购 $62,094M + 分红 $11,778M（约 $24.6B/季）。
    # 所以不听声明，改看**可机械证明的自相矛盾**：股数侧建模了回购/增发，
    # 现金侧却用报告期口径——同一件事只记了一半。
    d = cfg["shares"] - cfg["fwd_shares"]      # >0 净回购，<0 净增发
    # 阈值 1.5%（v4，2026-09-06）：fwd_shares 是「前瞻加权稀释股本、考虑回购趋势」
    # （schema 原文），与报告期股数差 ~1% 属常规前瞻建模——SBC 摊薄或回购趋势的
    # 外推，不是期后离散资本事件。TSLA 实测 +0.8% 被当成「现金流入未计入 net_cash」
    # 的增发报出来，纯噪声；AAPL 1.05% 回购形态自此改由下方分红盲区条继续覆盖。
    # 已声明增发/发债事件时不豁免（防御式：当前控制流里声明非空在上方已 return）。
    _issuance_declared = any(isinstance(e, dict) and e.get("kind") in ("增发", "发债")
                             for e in ppce)
    if cfg["shares"] and abs(d) / cfg["shares"] > (0.005 if _issuance_declared else 0.015):
        what = "净回购" if d > 0 else "净增发"
        direction = (f"现金流出未从 {bs_name} 扣除 → 系统性**高估**" if d > 0
                     else f"现金流入未计入 {bs_name} → 系统性**低估**")
        # 补救指令按 bs_name 分叉（0022 C6）：fin cfg 既没有 net_cash 也没有
        # post_period_capital_events（fin schema 不含该字段），指着两个不存在的
        # 字段让判断层"反映最终值"是不可执行的指令——fin 改指 notes 与 TBV 口径。
        # standard 文案逐字不变。
        if declared:
            tail_msg = "post_period_capital_events 声明为空，与股数侧的假设矛盾，请复核"
        elif bs_name == "net_cash":
            tail_msg = "请在 post_period_capital_events 里声明并让 net_cash 反映最终值"
        else:
            tail_msg = ("fin 配置无 post_period_capital_events 字段——请在 notes 里"
                        "说明该期后资本事件，并核对 TBV 是否已反映最终值")
        def m(x):                       # 股数少的公司（NVR 278 万股）取整就看不出差别了
            return f"{x:,.0f}M" if abs(cfg["shares"]) >= 100 else f"{x:,.2f}M"
        return [["yellow", f"时点不一致：fwd_shares {m(cfg['fwd_shares'])} 较报告期股数 "
                           f"{m(cfg['shares'])} 差 {m(abs(d))}（{abs(d) / cfg['shares']:.1%}，"
                           "超过 1.5% 的常规建模阈值——SBC 摊薄/回购趋势到不了这个量级，"
                           f"已建模{what}），但 {bs} 仍是 "
                           f"{end} 口径（龄 {age} 天）——{direction}。" + tail_msg]]

    # 股数差不显著只排除了增发/大额回购，**排不掉分红**——分红不改股数，上面那条
    # 机械检查对纯分红股完全失明。KO 2026-08-31 实测：股数只降 0.21%（低于阈值，
    # 不触发），但季度分红 $2.28B、龄 59 天 ≈ $1.5B 已流出 net_cash=-29,500M 却没扣，
    # 占净负债 5%。所以这条不设静默开关。
    _dq = dividends_quarterly or {}
    _pays_div = any(v for _, v in sorted(_dq.items())[-4:])
    if not declared:
        # fin cfg 无 post_period_capital_events 字段（0022 C6）：让它"填写"是不可
        # 执行的指令，改指 notes；standard 文案逐字不变
        tail_msg = ("期后资本事件未声明，请核对增发/回购/并购/分拆/分红后填写"
                    if bs_name == "net_cash" else
                    "请核对期后增发/回购/并购/分拆/分红——发现事件请在 notes 里说明"
                    "（fin 配置无 post_period_capital_events 字段）")
    elif _pays_div:
        tail_msg = ("期后资本事件已声明为无——但分红不改股数，"
                    "机械检查看不见它，请自行确认分红流出是否重大")
    else:
        # 两条可自动排除的路径都排除了：股数差不显著（无重大回购/增发）、
        # 该标的不分红。剩下的只有并购/分拆/发债偿债——它们既不进股数也不进
        # 分红，只能靠人看。说清楚"还剩什么"，比笼统提醒更有用。
        tail_msg = ("期后资本事件已声明为无，且近四季未见分红记录——"
                    "股数与分红两条路径均已排除，仅剩并购/分拆/发债偿债需人工确认")
    return [["yellow", f"报告期末已 {age} 天"
                       + ("（>100 天，严重滞后）" if age > 100 else "")
                       + f"，{bs} 仍是 {end} 口径；" + tail_msg]]

def trailing_basis_position(band, today_iso):
    """trailing 无滞后带里的当前位置 -> dict|None。与 NTM 分位**并列**，不可相减。

    存在的理由（0026）：ntm 口径结构性滞后一年上下，四标的实测 305/325/415/423
    天 —— 整个 2026 年的 AI 重定价不在任何一个分布里，而报告给出的"带内第 46
    百分位"看起来像个确定结论。band_lag_warnings 此前已经把这件事写进黄旗，
    但只是一句话；读者拿到的**唯一一个分位数字**仍然来自滞后一年的分布。

    trailing 带没有这个滞后（分母是过去 12 个月，当天就算得出），同样经过畸变
    过滤，数据引擎早就算好了（band.trailing_nolag），只是从没被当成一个读数。
    本函数把它提成一等公民。实测两个读数分歧很大，值得摆上台面：

        AMZN   NTM ≈P46   trailing 28.1x vs 29.5/32.6/34.1 -> 低于 P25   滞后 52 天
        META   NTM ≈P48   trailing 25.1x vs 22.3/26.2/28.1 -> ≈P43       滞后  2 天
        GOOGL  NTM ≈P85   trailing 26.1x vs 26.6/28.1/30.3 -> 低于 P25   滞后 60 天
        NVDA   NTM ≈P23   trailing 28.1x vs 32.9/41.0/46.6 -> 低于 P25   滞后  2 天

    **两个分位不可相减、更不可合并成一个数**。trailing_PE/NTM_PE 的比值就是 EPS
    增速因子，取生产带里两者都有值的重叠日实测，极差 1.47x(AMZN) / 3.76x(META) /
    1.80x(GOOGL) / 1.55x(NVDA)，META 逐年中位在 0.71~2.16 之间摆动 —— 用任何单一
    标量把一个折算成另一个，引入的误差和要测的东西同量级。所以这里刻意**不**提供
    任何"折算后分位"或"两者之差"字段：能算的字段最终都会被人当成可用的。

    精度的诚实交代：trailing_nolag 只给 P25/P50/P75 三档，所以带内位置是这三点
    之间的线性插值，标 `interpolated=True`；带外只给关系不给数值（同 NTM 侧对
    `_pctile_rank` 只在 [P10,P90] 内给数的裁决）。

    自身的滞后也要报：AMZN/GOOGL 的 trailing 同样被那笔 Anthropic 重估堵住 52/60
    天（畸变过滤器剔掉了含它的窗口），而且要堵到 2027 年年中那笔滚出 TTM 窗口为止。
    只有 META/NVDA 是真的 2 天。**"无滞后"是相对的，数字必须自己说话。**
    """
    tn = (band or {}).get("trailing_nolag") or {}
    p = {k: v for k, v in (tn.get("pctiles") or {}).items()
         if _isnum(v) and v == v}          # NaN 守卫，同 band_lag_warnings
    cur = tn.get("current")
    if not p or not (_isnum(cur) and cur == cur):
        return None
    cd = tn.get("current_date")
    lag = None
    if cd:
        try:
            lag = (date.fromisoformat(today_iso) - date.fromisoformat(cd)).days
        except (ValueError, TypeError):
            lag = None
    ks = sorted(int(k) for k in p)
    lo, hi = p[str(ks[0])], p[str(ks[-1])]
    if cur < lo:
        rank, rel = None, f"below_p{ks[0]}"
        pos = f"低于 P{ks[0]}（{lo:.1f}x）"
    elif cur > hi:
        rank, rel = None, f"above_p{ks[-1]}"
        pos = f"高于 P{ks[-1]}（{hi:.1f}x）"
    else:
        rank, rel = round(_pctile_rank(p, cur), 1), "in_band"
        pos = f"带内第 {rank:.0f} 百分位（P{ks[0]}/P{ks[-1]} 间插值）"
    return dict(basis="trailing", current=round(cur, 2), current_date=cd,
                lag_days=lag, span=tn.get("span"), pctiles=p,
                pctile=rank, vs_band=rel, position=pos, interpolated=True,
                note="分母=过去12个月；与 NTM 分位口径不同，**不可相减、不可合并**"
                     "（两者之比即 EPS 增速因子，实测极差 1.5~3.8x）")


def dual_basis_warning(ntm_pos, ntm_lag, tr):
    """两个口径的分位并排给出 -> [[level, msg]]。只在两者都有、且 NTM 确实滞后时出。

    不打分歧大小的阈值：分歧本身不是错误，是两个口径在回答不同问题（"相对
    一年前的前瞻估值分布"vs"相对最近一年的滞后估值分布"）。读者需要的是**同时
    看到两个数**，不是引擎替他判哪个对。
    """
    if not tr or not ntm_pos or not ntm_lag:
        return []
    _l = f"（滞后 {tr['lag_days']} 天）" if tr.get("lag_days") is not None else ""
    return [["yellow",
             f"双口径分位（**不可相减**）：① NTM 口径 {ntm_pos}，但该分布滞后 "
             f"{ntm_lag} 天，最近一年不在里面；② trailing 无滞后口径 "
             f"{tr['current']:.1f}x → {tr['position']}{_l}。"
             "两者分母不同（未来12个月 vs 过去12个月），差着一个 EPS 增速因子"
             "（实测极差 1.5~3.8x，无法用单一标量折算），"
             "请**分别读**：①回答『相对一年前的前瞻估值分布贵不贵』，"
             "②回答『相对最近一年的估值水平贵不贵』。两者分歧大时，"
             "多半说明这一年里发生了重定价 —— 那正是 ① 看不见的东西。"]]


def regime_conflict_warnings(trw, trp, pe_regime, pe_regime_note, price,
                             adj_eps, gaap_ttm_eps, min_lag=270):
    """双口径**方向冲突**时要求判断层对 PE 锚口径表态 -> [[level, msg]]。（0029）

    dual_basis_warning 只把两个分位并排摆出、不判分歧（分歧本身不是错）。但有一种
    分歧会直接决定 base 目标价的方向，不能只摆着：
      NTM 分位 ≥P60（相对**旧** regime 偏贵）且 trailing 无滞后 < P25（相对**最近
      一年**偏便宜），或反过来 NTM ≤P40 且 trailing > P75。
    这恰好是「带子盲区里发生过重定价、价格又部分回撤」的形态——锚旧中枢等于假设
    重定价全部回吐，锚最近一年等于假设它成立。选哪个是判断，但必须**显式**选。

    IBM 2026-09-23 实测：NTM 带内 P68、trailing 26.8x 低于 P25（30.9x）、带子滞后
    576 天；判断层写"锚未过时"，依据是 现价÷$11.25=20.5x——$11.25 含 2025Q4 约
    $2B 税收利得，按它自己的 adj_ni 是 25.3x，结论相反。所以本函数把两个 trailing
    倍数（GAAP / 调整后）一起算好摆出来，不再让判断层自己除。

    缺 pe_regime → red（服务层打回一次）。打回的最省力解是填一个字段，而不是改
    g/opm——旗只看字段在不在，所以不会诱导"扭曲假设消红旗"（TUNING 的警告）。
    已表态 → yellow 留痕，把选择的后果（相对现价的纯倍数变动）写明。
    判据只读引擎已有读数，不引入新阈值以外的口径；两个分位仍然不相减、不合并。
    """
    if not trw or not trp:
        return []
    lag = (trw.get("span") or {}).get("lag_days") or 0
    if lag <= min_lag:
        return []
    rel, rank = trw.get("fwd_pe_now_vs_band"), trw.get("fwd_pe_now_pctile")
    ntm_high = rel == "above_p90" or (_isnum(rank) and rank >= 60)
    ntm_low = rel == "below_p10" or (_isnum(rank) and rank <= 40)
    tr_rel = str(trp.get("vs_band") or "")
    if not ((ntm_high and tr_rel.startswith("below"))
            or (ntm_low and tr_rel.startswith("above"))):
        return []
    now_pe, tgt = trw.get("fwd_pe_now"), trw.get("target_pe")
    mrt = trw.get("mult_reversion_to_target")
    p50 = (trw.get("pe") or {}).get("50")

    def _x(v):
        return f"{v:.1f}x" if _isnum(v) and v > 0 else "n/a"
    tr_gaap = price / gaap_ttm_eps if _isnum(gaap_ttm_eps) and gaap_ttm_eps > 0 else None
    tr_adj = price / adj_eps if _isnum(adj_eps) and adj_eps > 0 else None
    tr_lag = trp.get("lag_days")
    facts_line = (
        f"① NTM：现价隐含 {_x(now_pe)} → {trw.get('fwd_pe_now_position') or '?'}"
        f"（带子中枢 P50 {_x(p50)}，滞后 {lag} 天，最近一年不在分布内）；"
        f"② trailing 无滞后：{_x(trp.get('current'))} → {trp.get('position') or '?'}"
        + (f"（该读数本身停在 {trp.get('current_date')}，滞后 {tr_lag} 天）"
           if _isnum(tr_lag) and tr_lag > 30 else "") + "。"
        f"现价 ÷ 过去 12 个月 EPS：GAAP {_x(tr_gaap)} / 调整后(adj_ni) {_x(tr_adj)}"
        + ("——两者差 >10%，与 trailing 带比较请用调整后口径（带子已剔除畸变窗口）"
           if tr_gaap and tr_adj and abs(tr_gaap / tr_adj - 1) > 0.10 else "")
        + "。")
    consequence = (f"base 目标 PE {_x(tgt)} 相对现价隐含 {mrt:+.0%} 的纯倍数变动"
                   if _isnum(mrt) else f"base 目标 PE {_x(tgt)}")
    if pe_regime not in PE_REGIMES:
        return [["red",
                 "双口径方向冲突，PE 锚口径未表态：" + facts_line
                 + "一边说相对旧 regime 偏贵、一边说相对最近一年偏便宜——这是带子盲区里"
                 "发生过重定价的形态，锚哪个口径直接决定 base 方向（" + consequence
                 + "）。请补 pe_regime（band=沿用历史带中枢，等于假设重定价全部回吐 / "
                 "recent=按最近一年定价 / blend=折中）与 pe_regime_note（引用上面两组"
                 "倍数与财报/定价证据）。**只需补这两个字段**；本旗只看字段是否给出，"
                 "不要为消旗去改 g/opm。连续性基准里的 pe 在本次不构成约束（属失锚重建）。"]]
    what = {"band": "沿用历史带中枢（等于假设重定价全部回吐）",
            "recent": "按最近一年定价", "blend": "两口径折中"}[pe_regime]
    note = str(pe_regime_note or "").strip()
    # 声明与数字的一致性：band 却偏离中枢 >15%，或 recent/blend 却仍贴着中枢 ±5%
    mismatch = ""
    if _isnum(tgt) and _isnum(p50) and p50 > 0:
        d = tgt / p50 - 1
        if pe_regime == "band" and abs(d) > 0.15:
            mismatch = f"；⚠ 声明 band，但 base 目标 PE 偏离带中枢 {d:+.0%}——声明与数字不一致"
        elif pe_regime != "band" and abs(d) < 0.05:
            mismatch = (f"；⚠ 声明 {pe_regime}，但 base 目标 PE 仍贴着带中枢 P50"
                        f"（偏离 {d:+.0%}）——声明与数字不一致")
    return [["yellow",
             f"双口径方向冲突，判断层已表态 pe_regime={pe_regime}（{what}）："
             + facts_line + consequence + mismatch + "。理由：" + note[:200]
             + ("…" if len(note) > 200 else "")]]


def op_band_reading(opb, op1, fwd_shares, eps1, price, gaap_lag=None):
    """营业线口径 NTM 带的读数（0031）-> dict|None。**参考，不是锚**。

    分母 = 营业利润 × (1 − OP_TAX) ÷ 稀释股数：营业线以下的一次性项目（养老金结算、
    税务结案、股权重估）不再打断分母，畸变过滤器不必整窗剔除，滞后回到结构下限
    （IBM 实测 576 → 336 天，2025 年的重定价进入分布）。
    这条带的倍数**不能**与 GAAP PE 直接比（分母口径不同），所以这里把它的分位
    换算成两样可比的东西：① 按 base 前瞻营业利润的**每股价格**；② 该价格对应的
    **等价 GAAP PE**（÷ base eps1）。OP_TAX 在 ① 里严格约掉，只影响倍数的外观。
    窗口选择与 GAAP 交易区间同一规则：近 3 年子窗优先，回退全窗。
    """
    if not opb or opb.get("thin_coverage"):
        return None
    rc = opb.get("recent") or {}
    use = {str(k): v for k, v in (rc.get("pctiles") or opb.get("pctiles") or {}).items()}
    qs = ("10", "25", "50", "75", "90")
    if not all(_isnum(use.get(q)) for q in qs) or not fwd_shares or op1 <= 0:
        return None
    fwd_opeps = op1 * (1 - OP_TAX) / fwd_shares
    now = price / fwd_opeps
    pe = {q: round(float(use[q]), 2) for q in qs}
    if now < pe["10"]:
        rank, rel, pos = None, "below_p10", f"低于带子下沿 P10（{pe['10']:.1f}x）"
    elif now > pe["90"]:
        rank, rel, pos = None, "above_p90", f"高于带子上沿 P90（{pe['90']:.1f}x）"
    else:
        rank = round(_pctile_rank(use, now), 1)
        rel, pos = "in_band", f"带内第 {rank:.0f} 百分位"
    px = {q: round(v * fwd_opeps, 1) for q, v in pe.items()}
    span = (rc.get("span") if rc.get("pctiles") else None) or opb.get("span") or {}
    lag = span.get("lag_days")
    return dict(
        basis=opb.get("basis"), metric="opeps", tax_display=OP_TAX,
        window=(f"近{rc['years']}年" if rc.get("pctiles") else f"近{opb.get('years')}年"),
        days=(rc.get("days") if rc.get("pctiles") else opb.get("days")), span=span,
        fwd_opeps=round(fwd_opeps, 2), pe=pe, px=px,
        gaap_pe_equiv=({q: round(v / eps1, 1) for q, v in px.items()}
                       if eps1 and eps1 > 0 else None),
        now_pe=round(now, 1), now_pctile=rank, now_vs_band=rel, now_position=pos,
        lag_days=lag,
        lag_gain_days=(gaap_lag - lag if _isnum(gaap_lag) and _isnum(lag) else None),
        note="参考读数、不是锚：分母=营业利润×(1−21%)÷股数，21% 仅为展示常数；"
             "倍数不可与 GAAP PE 直接比，看每股价格与等价 GAAP PE")


def band_lag_warnings(band, span, now_pe, min_lag=270):
    """PE 带子滞后的时效提示 -> [[level, msg], ...]。

    已实现 NTM PE 的分母是**未来 12 个月真的发生的 EPS**，必须等它发生：
    最后可算日 ≈ 最新已披露季末 − 365，所以 ntm 口径的滞后天然在一年上下
    （2026-08-31 实测 AMZN 395 天、KO 404、AAPL 305）。**这不是 bug，改不掉。**

    但读者拿到的是"现价隐含 32.3x 落在带内第 82 百分位"这种看起来很确定的
    结论，而带子恰好看不见最近一年。此前只有现价跌出 P10/P90 时才提示去看
    无滞后对照，落在带内（最常见的情形）反而一声不吭——AMZN 2026-08-30 那份
    报告整篇只有一条"方法离散度"黄旗，395 天只出现在交易区间正文里。

    引哪个数：**盲区的 trailing 中位 + 现价 trailing**。第一版引的是
    gap_since_main_band.p50 与 trailing_nolag.pctiles[50]，但这两个窗口几乎
    完全重合（AMZN 实测 2025-08-01~2026-07-30 vs 2025-07-30~2026-07-30），
    等于拿一段时间跟它自己比，读者只会更困惑。现价 trailing 才是新信息。

    纯函数，便于按 test_pure 的 ast 抽取手法直接单测。
    """
    sp = span or {}
    lag = sp.get("lag_days")
    if not lag or lag <= min_lag:
        return []
    tn = (band or {}).get("trailing_nolag") or {}
    gap = tn.get("gap_since_main_band") or {}
    def _num(x):
        # NaN 守卫：KO/AAPL 实测 trailing_nolag.current 为 NaN，
        # 直接格式化会渲染出 "现价 nanx"。NaN != NaN 是唯一可靠判据。
        return x if _isnum(x) and x == x else None

    pos = f"（现价 {now_pe:.1f}x）" if _num(now_pe) else ""
    msg = (f"带子止于 {sp.get('end', '?')}（滞后 {lag} 天）：已实现 NTM PE 要等未来 12 "
           "个月盈利落地才算得出，滞后约一年是口径下限、非数据缺失。"
           f"**最近一年不在这个分布里**，带内分位{pos}是拿一年前的分布定位今天。")
    if _num(gap.get("p50")):
        g_sp = gap.get("span") or {}
        now_tr = _num(tn.get("current"))
        msg += (f"最近一年改看无滞后的 trailing："
                f"盲区 {g_sp.get('start', '?')[:7]}~{g_sp.get('end', '?')[:7]} 中位 "
                f"{gap['p50']:.1f}x"
                + (f"、现价 {now_tr:.1f}x" if now_tr else "")
                + "（分母是过去 12 个月，与分位差一个增长率，不可直接比）。")
    return [["yellow", msg]]

def ttm_musd(facts, name):
    """最近四季合计，$M；凑不齐是 None。facts 存原始美元，cfg 一律 $M。
    四季要连着、末季离最新数据不超过 120 天，否则不是 TTM（SPCX 缺两季、META 停在 2012 年）"""
    q = sorted(((facts or {}).get(name + "_quarterly") or {}).items())[-4:]
    if len(q) != 4 or not all(_isnum(v) for _, v in q) or not consecutive([k for k, _ in q]):
        return None
    anchor = (facts or {}).get("data_latest")
    if anchor and (date.fromisoformat(anchor) - date.fromisoformat(q[-1][0])).days > 120:
        return None
    return sum(v for _, v in q) / 1e6


def net_interest_check(facts, other_income, eps1, fwd_shares, rel_gate=0.02):
    """other_income 和净利息（利息收入 − 利息支出）差得多 -> [[level, msg]]。

    正常化后的 other_income 主要就是净利息。other_income_crosscheck 比的是含一次性项目的
    原始合计，合计本身很大时，猜错的净利息会被它盖住（MSFT 2026-09-30：TTM 净利息
    −154M，判断层给 +3,000M，而原始合计有 9,773M，看着反而保守）。只提示，不改数。"""
    ii, ie = ttm_musd(facts, "interest_income"), ttm_musd(facts, "interest_expense_nonop")
    if ii is None or ie is None or not fwd_shares or not eps1:
        return []
    gap = other_income - (ii - ie)
    if abs(gap / fwd_shares) < rel_gate * abs(eps1):
        return []
    return [["yellow", f"other_income={other_income:,.0f}M，而 TTM 净利息是 {ii - ie:+,.0f}M（利息收入 "
                       f"{ii:,.0f} − 利息支出 {ie:,.0f}），差 {gap:+,.0f}M，占前瞻 EPS "
                       f"{abs(gap / fwd_shares / eps1):.0%}：请看 other_income_note 有没有说清差在哪"]]


def other_income_warnings(facts, other_income, eps1, fwd_shares):
    """两项核对合在一起：和原始合计已经比出差额时，那句话里有利息收支，不再重复说。"""
    args = (facts, other_income, eps1, fwd_shares)
    got = other_income_crosscheck(*args)
    if got and all(ttm_musd(facts, k) is not None
                   for k in ("interest_income", "interest_expense_nonop", "other_nonop")):
        return got
    return got + net_interest_check(*args)


def other_income_crosscheck(facts, other_income, eps1, fwd_shares,
                            rel_gate=0.10, abs_eps_gate=0.05):
    """判断层给的 other_income 与财报原始行的对照 -> [[level, msg], ...]。

    **只做对照，不覆盖**。理由是 AMZN/INTC 两个实测反例：
      AMZN  other_nonop 的 TTM 是 +$80,425M（Anthropic/OpenAI 私募股权向上重估），
            参考值 +$81,754M vs 判断层 $1,000M —— 自动采纳会把 EPS 抬 $7.4/股。
      INTC  $13,619M 托管股重估藏在 10-Q 的「Interest and other, net」里（但没落到
            这三个 XBRL 标签上），naive 口径同样离谱。
    「哪些是一次性」需要读原文判断，自动化不了 —— 与 post_period_capital_events
    同一个裁决（见 PR #9）。所以这里只把差额顶到台面上，让 other_income_note 去解释。

    覆盖不全时**显式说明对照没跑成**，不静默跳过：AAPL 不标
    InvestmentIncomeInterest，TTM 凑不齐四个季度 —— 那正是 PR #9 Lesson 3
    点名的静默失效陷阱。

    纯函数（TTM 也在函数内算，接线才一起被测到）。
    """
    ii, ie, on = (ttm_musd(facts, k) for k in
                  ("interest_income", "interest_expense_nonop", "other_nonop"))
    missing = [n for n, v in (("利息收入", ii), ("利息支出", ie), ("其他非经营", on))
               if v is None]
    if missing:
        return [["yellow", f"other_income={other_income:,.0f}M 无法与财报对照："
                           f"{'/'.join(missing)}的 XBRL 序列凑不齐最近四个季度"
                           "（标签未收录或期数不足）。该字段全靠判断层给数，"
                           "请按 other_income_note 的推导自行复核"]]
    ref = ii - ie + on
    if not fwd_shares:
        return []
    gap = other_income - ref
    eps_gap = gap / fwd_shares
    if abs(eps_gap) < abs_eps_gate:
        return []
    # eps1 假值时不做相对门槛、不给占比：None=PE 腿 n.m.；0.0=近盈亏平衡标的
    # 的 round(ni1/fwd_shares, 2) 把 |eps1|<0.005 抹成零——正是 pe_nm 人群。
    # 此前 rel_gate×0=0 放行后占比除法 ZeroDivisionError，在全部 LLM 花费之后
    # 炸掉整个 engine 子进程。差额仍是真实信息，只去掉占比子句，不静默跳过。
    if eps1 and abs(eps_gap) < rel_gate * abs(eps1):
        return []
    # 指出差额主要落在哪一项，读者一眼看出被剔掉的是什么
    parts = {"利息收入": ii, "利息支出": -ie, "其他非经营": on}
    top = max(parts, key=lambda k: abs(parts[k]))
    pct = (f"，占前瞻 EPS {abs(eps_gap) / abs(eps1):.0%}" if eps1
           else "；前瞻 EPS≈0，占比无意义")
    return [["yellow",
             f"other_income={other_income:,.0f}M 与财报原始行差 {gap:+,.0f}M"
             f"（≈ EPS {eps_gap:+.2f}{pct}）："
             f"TTM 利息收入 {ii:,.0f} − 利息支出 {ie:,.0f} + 其他非经营 {on:,.0f} "
             f"= {ref:,.0f}M，其中「{top}」{parts[top]:+,.0f}M 权重最大。"
             "差额来自一次性项目属正常——引擎不自动采纳原始行（股权重估/衍生品"
             "重估/减值常混在这一行里），但 other_income_note 必须能解释它"]]


def seg_share_crosscheck(seg1_share, seg_rev_share, n_seg, sotp_in_blend,
                         gate=0.25):
    """seg1_share（判断层的利润集中度）vs 发行人 XBRL 分部营收集中度 -> [[lv, msg]]。

    呈现层的对照（0023）。校验层（valuation_checks._check_seg1_share）只拦
    「关掉 SOTP 腿又不给理由」这一种形态，其余偏离一律放行——利润集中度本来就
    可以显著高于/低于营收集中度。但放行不等于不说：两个口径差多少、SOTP 腿因此
    在不在综合里，读者必须能在报表上看见，否则「这票为什么只有两条腿」无处可查。

    分两档措辞：SOTP 已被降级时点明「整条腿退出综合」（这是有后果的那一种），
    否则只作口径提示。缺对照物（单一分部发行人 / 分部取数失败）时不出旗——
    没有对照就没有对照结论。
    """
    if not _isnum(seg1_share) or not _isnum(seg_rev_share) or not n_seg:
        return []
    gap = seg1_share - seg_rev_share
    if abs(gap) < gate:
        return []
    head = (f"分部口径差 {gap:+.0%}：判断层给的主分部**利润**占比 {seg1_share:.0%}，"
            f"而发行人按 {n_seg} 个分部申报的主分部**营收**占比是 {seg_rev_share:.0%}")
    if not sotp_in_blend:
        return [["yellow", head + f"——因 seg1_share >= {SOTP_SEG1_CAP:.0%}，"
                                  "SOTP 腿已降级为参考项、**整条腿退出综合**"
                                  "（综合 = PE/DCF 两法）。利润比营收更集中是可能的，"
                                  "依据见 rationale.sotp"]]
    return [["yellow", head + "——两个口径不同（低利润率分部拉低利润占比是常态），"
                              "SOTP 腿照常入综合；此处只作口径提示"]]


def hist_fcf_margins(facts):
    """历年 FCF 利润率（年度 CFO−capex / 营收）-> [(财年末, 利润率), ...] 按年排序。

    capex 周期股的当期 FCF 可以为负（AMZN TTM −1.5%），拿它当锚会让所有基于
    "当前 FCF 率"的护栏直接失效——而 FCF 为负恰恰是 DCF 最不可靠的时候。
    历史序列是这类标的唯一还能用的锚。
    """
    out = []
    facts = facts or {}          # 测试抓到：facts=None 时原写法 AttributeError
    rev = facts.get("revenue_annual") or {}
    cfo = facts.get("cfo_annual") or {}
    cap = facts.get("capex_annual") or {}
    for k in sorted(rev):
        r, c, x = rev.get(k), cfo.get(k), cap.get(k)
        if all(_isnum(v) for v in (r, c, x)) and r:
            out.append((k, (c - x) / r))
    return out


PE_OPM_FLOOR = 0.02      # 营业利润率、FCF 率低于 2% 视为近零，PE 腿、DCF 腿不进综合


def steady_thin_margin(margins, latest, years=5, floor=PE_OPM_FLOOR):
    """天生薄利、但年年稳定为正的公司（药品分销、超市）自己的界线 -> 小数，或 None（按 2% 判）。

    2% 是给「接近不赚钱」的公司设的。麦克森营业利润率十年都在 1.5% 上下，每股盈利 30 多美元，
    照 2% 判就成了「没有定价意义」。近 5 个财年都为正、最差一年不低于中位数的一半，才算稳定；
    界线取中位数的一半。只看申报的历史，不看情景假设——判断层改假设不能把腿投票回来。
    latest = 最近一个财年末：那年已经不报这个数的（伯克希尔的营业利润停在 2012 年）不算。"""
    last = margins[-years:]
    if len(last) < 4 or last[-1][0] != latest or int(latest[:4]) - int(last[0][0][:4]) > years:
        return None
    m = [v for _, v in last]
    if min(m) <= 0:
        return None
    med = sorted(m)[len(m) // 2]
    if min(m) < med / 2 or med / 2 >= floor:
        return None
    return med / 2


def hist_op_margins(facts):
    """历年营业利润率 -> [(财年末, 利润率), ...]，只用公司自己申报的营业利润。"""
    facts = facts or {}
    rev, op = facts.get("revenue_annual") or {}, facts.get("op_income_annual") or {}
    derived = set((facts.get("op_income_derived") or {}).get("annual", ()))
    return [(k, op[k] / rev[k]) for k in sorted(rev)
            if k not in derived and _isnum(op.get(k)) and _isnum(rev[k]) and rev[k] > 0]


def no_fcf_anchor(fcf_base, rev0, fcf_floor=None):
    """TTM 自由现金流小到当不了锚。dcf_nm_check 和 dcf_diag_warnings 共用这一条，不能各写各的。"""
    return not fcf_base > (PE_OPM_FLOOR if fcf_floor is None else fcf_floor) * rev0


def terminal_margin_warnings(hist, scenarios, gate=1.0, window=10, tol=0.005):
    """终值 FCF 利润率 vs 该公司自己的历史最好年份 -> [[level, msg], ...]。

    终值那一个数字决定 DCF 的大头（AMZN 实测终值折现占 EV 74%），却是整份
    假设里最不受约束的：引擎原有的三道 DCF 护栏——第10年营收倍数（阈值 8x）、
    终值占比（>75%）、P/FCF 界外——都管不到它。
    AMZN base 终值 9% > 历史八年最高 7.7%、bull 12% = 峰值 1.56 倍，
    此前一声不吭。**超越自己的历史峰值不是错，但要交待理由。**
    """
    if not hist:
        return []
    # 只取近 window 个财年：全历史会混进另一个 regime 的公司。AMZN 全 19 年
    # 峰值是 2009 的 11.9%——那时它营收 $24B、AWS 还没成型、capex 极轻，
    # 拿它当 2036 年终值的基准没有意义（近 10 年峰值 7.7%，才是可比的锚）。
    # 与 pe_band 的"近 3 年子窗避开 2021 regime"是同一个思路。
    recent = hist[-window:]
    peak = max(m for _, m in recent)
    if peak <= 0:
        # RKLB 型 pre-FCF 发行人：近窗年年 FCF 为负，逐情景 continue 等于整条护栏
        # 静默关闭——而"终值利润率无任何历史锚"恰是这类票最该说出口的事实。
        # 不逐情景判罚（没有锚就没有"超越锚"可言），给一条黄旗留痕
        return [["yellow",
                 f"近 {len(recent)} 个财年（{recent[0][0][:4]}~{recent[-1][0][:4]}）"
                 "无正 FCF 年份——终值利润率无历史锚，谷底深度与修复斜率需在 "
                 "rationale.dcf_margin 给出可比公司或结构性依据"]]
    med = sorted(m for _, m in recent)[len(recent) // 2]
    out = []
    for name in ("bear", "base", "bull"):
        sc = (scenarios or {}).get(name) or {}
        m = (sc.get("margins") or [None])[-1]
        # tol 是绝对容差（0.5pp）：没有它，AAPL bear 的 0.2800 vs 峰值 0.2799
        # 会渲染成"28% 高于 28%"——四舍五入造出的假阳性比漏报更伤信任。
        if (not _isnum(m) or peak <= 0
                or m <= gate * peak + tol):
            continue
        # 差距在 1pp 以内时给一位小数，避免两个数看起来一样
        _p = "%.1f%%" % (m * 100) if m - peak < 0.01 else "%.0f%%" % (m * 100)
        _k = "%.1f%%" % (peak * 100) if m - peak < 0.01 else "%.0f%%" % (peak * 100)
        out.append(["yellow",
                    f"{name} 终值 FCF 利润率 {_p} 高于该公司近 {len(recent)} 个财年"
                    f"的最好年份 {_k}（{recent[0][0][:4]}~{recent[-1][0][:4]}，"
                    f"中位 {med:.0%}）"
                    + (f"，为峰值的 {m / peak:.2f} 倍" if m > 1.2 * peak else "")
                    + "——终值那一个数字撑起 DCF 的大头，超越自身历史峰值需要在 "
                      "rationale.dcf_margin 里给出依据"])
    return out


def terminal_sensitivity(dcf_fn, tv_pv_share, margins, base_ps, delta=0.02, gate=0.65):
    """终值占比过高时，把"终值那一个数字值多少钱"显性化 -> [[level, msg], ...]。

    不动 tv_pv_share 的 75% 红旗线：三档都落在 72-74% 不是漏网，是
    wacc−tg=6% 下终值倍数 16.7x 的数学必然，调阈值会对所有标的刷屏。
    该做的是让读者看见这 74% 建立在哪一个数上——AMZN 实测只把第 10 年
    从 9% 改到 6%（前九年一动不动），DCF/股 161.4 -> 118.6，**-27%**。
    """
    if not tv_pv_share or tv_pv_share <= gate or not base_ps:
        return []
    lo, hi = list(margins), list(margins)
    lo[-1] = margins[-1] - delta
    hi[-1] = margins[-1] + delta
    ps_lo, ps_hi = dcf_fn(lo), dcf_fn(hi)
    if ps_lo is None or ps_hi is None:
        return []
    return [["yellow",
             f"终值折现占 EV {tv_pv_share:.0%}（>{gate:.0%}）——DCF 的大头压在第 10 年"
             f"那一个 FCF 利润率上。敏感性：终值 {margins[-1]:.0%} ±{delta:.0%} "
             f"→ 每股 {ps_lo:.0f} / {base_ps:.0f} / {ps_hi:.0f}"
             f"（±{max(abs(ps_hi - base_ps), abs(base_ps - ps_lo)) / abs(base_ps):.0%}）。"
             "读 DCF 腿之前先确认这个数有依据"]]


def inverted_blends(scenarios):
    """三档综合价没有按 bear ≤ base ≤ bull 排 -> [[level, msg]]。

    校验层只管假设的排序。某一档的腿被剔掉以后，各档其实在用不同的方法，bear 可能高过 base。
    只打黄旗：打红旗会退回判断层，最省力的消法是去凑假设。"""
    v = [(n, scenarios[n]) for n in ("bear", "base", "bull") if n in scenarios]
    if all(a["blend"] <= b["blend"] for (_, a), (_, b) in zip(v, v[1:])):
        return []
    legs = "；".join(f"{n} {s['blend']:,.1f}（{'+'.join(m.upper() for m in s['blend_methods'])}）" for n, s in v)
    return [["yellow", f"三档综合价倒挂：{legs}——各档参与综合的方法不同或假设互相抵消，"
                       "高低不能直接当悲观、乐观读，请分别看各法"]]


VINTAGE = _vintage(manifest, cfg["date"], cfg.get("report_end"))
# PENDING_10Q（业绩 8-K 已出、10-Q 未交）：本次运行的判断层已被强制按新闻稿滚动
# TTM（ttm_revenue_override），估的是 8-K 覆盖的那个季度——vintage 归档键若仍用
# 定期报告期末，会把"最新业绩下的估值"归进旧季度的格子，等 10-Q 落地后的运行
# 与它同格混聚。归档键前滚到滚动后的 TTM 末端（= fwd_window.start − 1 天）；
# report_end/age_days 保持定期报告口径不动——时效面板要展示的恰是"10-Q 还没来"。
if cfg.get("pending_10q") and (cfg.get("fwd_window") or {}).get("start") and VINTAGE:
    _fs = date.fromisoformat(cfg["fwd_window"]["start"])
    VINTAGE["vintage_end"] = (_fs - timedelta(days=1)).isoformat()
    VINTAGE["pending_10q"] = True


def dcf(rev0, g0, gN, margins, wacc, tg, net_cash, shares, years=10):
    """返回 (每股, 股权价值, diagnostics)。diagnostics 供 v2 合理性检查与报告红旗区
    使用——第 N 年营收倍数 / 终值占比在此前是函数局部变量，服务层若自行重算会造出
    第三份 DCF 实现（engine + Excel 公式区之外），口径必然漂移，因此由引擎唯一输出。"""
    growths = [g0 + (gN - g0) * i / (years - 1) for i in range(years)]
    rev, pv, fcf_last = rev0, 0.0, 0.0
    for i in range(years):
        rev *= 1 + growths[i]
        fcf = rev * margins[i]
        pv += fcf / (1 + wacc) ** (i + 1)
        fcf_last = fcf
    tv = fcf_last * (1 + tg) / (wacc - tg)
    tv_pv = tv / (1 + wacc) ** years
    equity = pv + tv_pv + net_cash
    diag = dict(yrN_rev_multiple=round(rev / rev0, 2) if rev0 else None,
                yrN_rev_multiple_exact=rev / rev0 if rev0 else None,      # 卡线判断用，不取整
                tv_pv_share=round(tv_pv / (pv + tv_pv), 4) if pv + tv_pv > 0 else None,
                pv_explicit=round(pv), tv_pv=round(tv_pv))
    return equity / shares, equity, diag


IRR_GAP, IRR_HI = 0.01, 0.50     # 隐含回报的搜索范围：永续增速 + 1pp 到 50%


def implied_return(rev0, g0, gN, margins, tg, ev):
    """让十年 DCF 的企业价值正好等于 ev 的折现率 -> (回报, 状态)。

    状态 None = 解出来了；"below"/"above" = 在搜索范围以外，回报给的是那一头的边界；
    "nm" = 没有意义，回报是 None。终值 = FCF×(1+tg)/(r−tg)，r 贴着 tg 时趋于无穷，所以下界要留 1pp。
    现金流只许由负转正一次：先正后负再转正时，同一个现价会解出不止一个回报。"""
    signs = [m > 0 for m in margins if m]
    if ev <= 0 or margins[-1] <= 0 or signs != sorted(signs):
        return None, "nm"

    def worth(r):
        return dcf(rev0, g0, gN, margins, r, tg, 0.0, 1.0)[1]
    lo, hi = tg + IRR_GAP, IRR_HI
    if worth(lo) < ev:
        return lo, "below"
    if worth(hi) > ev:
        return hi, "above"
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if worth(mid) > ev else (lo, mid)
    return (lo + hi) / 2, None


def implied_return_table(rev0, scenarios, ev):
    """现价隐含的长期年化回报：行 = 营收走势（零增长 + 三情景），列 = 三情景的 FCF 利润率路径。

    只作参考，不进综合。零增长那行的永续增速也取 0，回答「市场是不是在押它永远不再增长」。"""
    growth = [("zero", 0.0, 0.0, 0.0)] + [
        (n, scenarios[n]["g0"], scenarios[n]["gN"], scenarios[n]["tg"]) for n in ("bear", "base", "bull")]
    rows = []
    for name, g0, gN, tg in growth:
        cells = {}
        for m in ("bear", "base", "bull"):
            r, state = implied_return(rev0, g0, gN, scenarios[m]["margins"], tg, ev)
            cells[m] = {"r": None if r is None else round(r, 4), "state": state}
        rows.append({"growth": name, "g0": g0, "gN": gN, "tg": tg, "cells": cells})
    return {"ev": round(ev), "rows": rows}


def in_musd(series, keys):
    """各期的值（$M）；没有申报的期是 None，不是 0——写成 0 会把自由现金流算成经营现金流。"""
    return [round(series[k] / 1e6) if _isnum((series or {}).get(k)) else None for k in keys]


def _near(series, end, max_days=100):
    """时点科目离 end 不超过 max_days 的最近一期的值；没有就 None。"""
    s = [(k, v) for k, v in (series or {}).items()
         if abs((date.fromisoformat(k) - date.fromisoformat(end)).days) <= max_days]
    return max(s)[1] if s else None


def tail(dic, n):
    items = list(dic.items())[-n:]
    return [k for k, _ in items], [v for _, v in items]


def _pctile_rank(pcts, x):
    """从稀疏分位点表反查 x 的百分位（线性插值）。facts.json 里 key 是字符串。"""
    ks = sorted(int(k) for k in pcts)
    vals = [pcts[str(k)] for k in ks]
    if x <= vals[0]:
        return float(ks[0])
    if x >= vals[-1]:
        return float(ks[-1])
    for i in range(len(ks) - 1):
        if vals[i] <= x <= vals[i + 1]:
            span = vals[i + 1] - vals[i]
            f = (x - vals[i]) / span if span > 0 else 0.0
            return ks[i] + f * (ks[i + 1] - ks[i])
    return 50.0


def pe_band_check(scenario_name, pe, band, ddiag, label="PE", diag_key="pe_vs_history",
                  hard_cap=60):
    """目标 PE 相对该票自身历史「已实现前瞻 PE」分布的位置。

    口径对齐：band 由 fetch_facts 以 basis="ntm" 写入——分母是「该日已知的最新
    TTM 期末之后 12 个月实现的稀释 EPS」（按 filed 切换，比日历日起算最多滞后一季）；引擎的 s["pe"] 乘的是 eps1 = TTM×(1+g)，前瞻期同样是
    NTM（见 valuation_prompt.fwd_window）。两者严格同源，可直接比分位。
    band["basis"] 字段可核对；若哪天改回 forward（按财年切），只在 report_end =
    财年末时才对得上，AMZN/META 这类 12 月财年公司在 Q1~Q3 报告期会系统性错位。

    两者都是 GAAP 基础；判断层若改用剔 SBC 的非 GAAP EPS，分母变大、PE 变小，
    本诊断会系统性偏低，届时不可直接采信。

    阈值刻意保守：只在「该票历史上从未出现过的倍数」或「base 偏离中枢区间」时报
    yellow。低倍数本身不是错——价值下沿本就该落在历史低位附近，这里只要求留痕。

    label/diag_key 参数化后同一套逻辑服务 financials 的 P/TBV 带（trailing 口径，
    分母=当日已知每股 TBV，与 engine 的 tbv_ps 同构）——检查结构完全同型：
    全窗 min/max 管「从未出现过」，base 管子窗中枢并集。

    hard_cap = 校验层对该倍数的硬上界（standard/fin 的 pe=60、P/TBV 调用点传 8）。
    锚窗 P50 高于上界的高倍数票（TSLA P50 ~230x、ISRG 61.6x）上，锚纪律与上界
    死锁：判断层被 band_meta 注入命令按上界封顶——封顶值必然低于锚/带下沿，
    偏离是上界强加的，不是背离锚纪律。此时本函数不打偏离/从未出现旗，只在 base
    留一条说明性黄旗（可见但不追究），并把封顶事实写进 ddiag。
    """
    if not band or not band.get("pctiles"):
        return []
    if band.get("thin_coverage"):
        # 覆盖不足（<250 天）：分布不是"该票的历史"，锚与中枢检查都失去意义——
        # 停用并只在 base 上留一条可见的黄旗（三情景重复三遍是噪声）
        ddiag[diag_key] = {"thin_coverage": True, "days": band["days"],
                           "years": band["years"], "basis": band["basis"]}
        if scenario_name == "base":
            return [["yellow", f"历史{label}带覆盖不足（{band['days']} 天/{band['years']} 年，"
                               "原始数据缺口）——锚与中枢检查停用，倍数假设无历史对照"]]
        return []
    pcts = band["pctiles"]
    rank = _pctile_rank(pcts, pe)
    # base 中枢检查用与判断层 PE 锚同一个窗（近 3 年子窗，见 valuation_prompt 的
    # band_meta 注入）：锚了子窗 P50 却按全窗 [P10,P90] 打旗会自相矛盾——全窗含
    # 2021 regime，子窗中位低于全窗 P10 的票（倍数已下台阶）恰好每次被冤枉。
    # min/max 的「从未出现过」检查仍看全窗（问题本来就是全历史范围的）。
    _rc = (band.get("recent") or {})
    _rp = _rc.get("pctiles") or {}
    cpcts = _rp if ("10" in _rp and "90" in _rp) else pcts
    cwin = f"近{_rc['years']}年子窗" if cpcts is _rp else f"近{band['years']}年全窗"
    ddiag[diag_key] = {
        "pctile": round(rank, 1), "median": round(pcts["50"], 1),
        "p10": round(pcts["10"], 1), "p90": round(pcts["90"], 1),
        "min": round(band["min"], 1), "max": round(band["max"], 1),
        "anchor_window": cwin,
        "anchor_p50": (round(cpcts["50"], 1) if "50" in cpcts else None),
        "years": band["years"], "days": band["days"], "basis": band["basis"]}
    # 封顶豁免（0013，与 valuation_prompt._band_meta 的封顶预告同门槛）：倍数被
    # 校验上界封顶且锚窗 P50 高于上界时，带下沿/从未出现旗都是上界的伪影——不打，
    # 换成 base 上一条说明性黄旗留痕。pe != 上界（判断层自己给了更低值）不豁免。
    _a50 = cpcts.get("50")
    if hard_cap is not None and pe == hard_cap and (_a50 or 0) > hard_cap:
        ddiag[diag_key]["capped_at_validation_limit"] = hard_cap
        if scenario_name == "base":
            return [["yellow", f"base 目标 {label} {pe:g}x = 校验硬上界封顶"
                               f"（锚窗 P50 {_a50:.1f}x 高于上界）——低于锚/带下沿属"
                               "封顶所致，偏离旗豁免；上行弹性看其余估值腿与区间分位"]]
        return []
    ctx = (f"（近 {band['years']} 年已实现{label}：中位 {pcts['50']:.1f}x，"
           f"实际区间 {band['min']:.1f}~{band['max']:.1f}x，{band['days']} 个交易日）")
    if not band["min"] <= pe <= band["max"]:
        return [["yellow", f"{scenario_name} 目标 {label} {pe:.1f}x 落在该票近 {band['years']} 年"
                           f"从未出现过的区间之外{ctx}——不必然是错，"
                           "但请在 rationale 中给出依据"]]
    if scenario_name == "base":
        # 容许区间 = 子窗 [P10,P90] ∪ 锚 P50 的 ±ANCHOR_TOL——prompt 里写的锚纪律就是
        # 「偏离 P50 ±15% 以上要给证据」，若这里只按 [P10,P90] 打旗，倍数分布窄的票
        # （MSFT/AMZN 子窗半宽仅 ±12%）会出现"按纪律给了证据的偏离照样吃黄旗"，
        # 两层规则各说各话。取并集后：纪律内不打旗，纪律外必打旗，口径一致。
        ANCHOR_TOL = 0.15
        lo_ok, hi_ok = cpcts["10"], cpcts["90"]
        if "50" in cpcts:
            lo_ok = min(lo_ok, cpcts["50"] * (1 - ANCHOR_TOL))
            hi_ok = max(hi_ok, cpcts["50"] * (1 + ANCHOR_TOL))
        if not lo_ok <= pe <= hi_ok:
            return [["yellow", f"base 目标 {label} {pe:.1f}x 界外 {cwin} [P10,P90]="
                               f"[{cpcts['10']:.1f},{cpcts['90']:.1f}]x（并 P50±"
                               f"{ANCHOR_TOL:.0%} 后为 [{lo_ok:.1f},{hi_ok:.1f}]x，"
                               f"全窗第 {rank:.0f} 百分位）{ctx}——base 应为中枢情景"]]
    return []


def estimate_change_evidence(sections_raw, declared, max_show=2):
    """SECTIONS 里的会计估计变更证据 vs config 的申报 -> [[level, msg]]。

    让 `accounting_estimate_changes` 这个必填字段**可执行**，而不是自觉申报。
    现有的 post_period_capital_events 也是必填，但校验层只查字段形状、从不与
    原文对账（sections.json 只喂 prompt，不进 _validate_judgment）——写 [] 永远
    能过。这条补上另一半：**原文里有带金额的变更披露而 config 写了 []，就打旗。**

    能做成这样是 0024 关键词工作的直接结果：`change in estimate` 在 META/AMZN
    全文各只出现 1 次，那一次就是量化那句，特异性够高才敢拿它当判据。

    **yellow 不 red**（2026-09-19 裁决）：会计估计变更不止折旧年限（无形资产年限、
    信用损失估计都会命中关键词），硬 reject 会让"命中的是别的估计变更"这种诚实
    情形无解——正是 _forced_zero_keys（0022 C3）记着的那个病理：拒绝→上调→又被
    另一条拒绝→烧光重试→硬失败。判断层必须**回应**（schema 强制 note 非空），
    但可以回应"命中的与折旧无关"。

    只在**有金额**的命中上打旗：政策样板段落（"useful lives of equipment" 之类）
    满篇都是，不带金额的不构成"有变更未申报"的证据。
    """
    if declared:                      # 已申报，不必再提示
        return []
    if not sections_raw:
        return []
    try:
        secs = json.loads(sections_raw) if isinstance(sections_raw, str) else sections_raw
    except (ValueError, TypeError):
        return []
    money = re.compile(r"\$\s?[\d,.]+\s?(?:billion|million)", re.I)
    ev = []
    for fn, hits in (secs or {}).items():
        for h in hits or []:
            # 只认高特异性关键词（0025，四标的实测收紧）：首版把 useful li 也算
            # 进证据，结果 AMZN 报 5 处里 4 处是政策样板碰巧挨着金额、GOOGL 报的
            # 唯一一处是收购无形资产年限表（"Includes $660 million of acquired
            # cash... Weighted-Average Useful Life"）——全是噪声。
            # 按关键词拆开看：change in estimate 在 AMZN/META 各命中 1 次且都是
            # 真变更、在 GOOGL/NVDA 各 0 次且它们确实没变更，**精确率与召回率都是
            # 满分**；useful li 贡献的 5 处全错。
            # useful li 仍留在 extract_sections 的抽取列表里（判断层要看政策上下文，
            # 成本也低），只是不再驱动这条旗——**抓取用宽关键词、判据用窄关键词**。
            if h.get("keyword") in ("change in estimate", "accounting estimate")                     and money.search(h.get("text") or ""):
                ev.append((fn, (h.get("text") or "").strip()))
    if not ev:
        return []
    _q = "；".join(f"{fn}: …{t[:160]}…" for fn, t in ev[:max_show])
    return [["yellow",
             f"accounting_estimate_changes 申报为空，但 SECTIONS 里有 {len(ev)} 处"
             "带金额的会计估计变更摘录——这类变更改 opm 与 EPS 却不动净利/营业利润"
             "比值，机械探测器看不见。请确认是真的没有，还是命中的属于无形资产年限/"
             f"信用损失等与折旧无关的变更（后者也应申报并在 note 说明）。证据：{_q}"]]


def fcf_caliber_warnings(facts, gap_pp_gate=0.5):
    """历史 FCF 利润率表的口径对照 -> ([[level, msg]], diag|None)。

    hist_fcf_margins 用 `CFO − capex`，而 **融资租赁取得的设备不进 capex**
    （ASC 842 下是非现金投资活动），本金偿付走筹资活动。于是租得越多，这张表
    看起来越好 —— 而它正是 DCF 终值 margins 的锚，一条腿的大头压在上面。

    发行人自己的口径常把它减掉。META 10-K 的 FCF 调节表原文就是
    `115,800 − 69,691 − 2,524 = 43,585`，而引擎算 46,109，差 1.25pp。

    两只票 2026-09-19 实测（融资租赁本金，$M）：
        META  850 → 1,058 → 1,969 → 2,524   逐年扩大
        AMZN  7,941 → 4,384 → 2,043 → 1,557 逐年缩小
    **AMZN 那个方向更坏**：偏差随时间衰减，会在表里凭空造出一条"FCF 率逐年
    恶化"的假趋势 —— 恒定偏差至少不改变形状。

    只对照不覆盖（同 other_income_crosscheck / post_period_capital_events）：
    「FCF 该怎么定义」是判断，自动化不了；这里只把差额顶到台面上。缺标签
    不打旗 —— ASC 842 要求有融资租赁就得标，缺失基本等于真的没有，为此刷一条
    黄旗是噪声；但把对照结果写进 diag，让"跑过且没找到"与"没跑"可区分。
    """
    facts = facts or {}
    rev, cfo = facts.get("revenue_annual") or {}, facts.get("cfo_annual") or {}
    cap = facts.get("capex_annual") or {}
    flp = facts.get("finance_lease_principal_annual") or {}
    rows = []
    for k in sorted(rev):
        r, c, x, f = rev.get(k), cfo.get(k), cap.get(k), flp.get(k)
        if all(_isnum(v) for v in (r, c, x)) and r and _isnum(f):
            # facts 存原始美元，展示一律 $M —— 比率两边约掉没事，绝对额必须换算。
            # 首版就漏了这一步，把 2,524M 印成 "2,524,000,000M"，与
            # other_income_crosscheck 的 docstring 里记着的那个坑一字不差。
            rows.append((k, (c - x) / r, (c - x - abs(f)) / r, abs(f) / 1e6))
    if not rows:
        return [], None
    k, eng, adj, f = rows[-1]
    diag = {"latest_fy": k, "engine_fcf_margin": round(eng, 4),
            "issuer_caliber_margin": round(adj, 4),
            "finance_lease_principal": round(f),
            "gap_pp": round((eng - adj) * 100, 2),
            "series": [[a, round((b - c) * 100, 2)] for a, b, c, _ in rows[-4:]]}
    if (eng - adj) * 100 < gap_pp_gate:
        return [], diag
    _tail = "、".join(f"{a[:4]} {b:.2f}pp" for a, b in diag["series"])
    return [["yellow",
             f"历史 FCF 利润率表口径偏高：{k[:4]} 财年融资租赁本金 {f:,.0f}M 未从 "
             f"CFO−capex 中扣除，本表 {eng:.1%} vs 发行人常用口径 {adj:.1%}"
             f"（差 {(eng - adj) * 100:.2f}pp，>{gap_pp_gate}pp）。融资租赁取得的设备"
             "不进 capex，租得越多这张表越好看 —— 而它是 DCF 终值 margins 的锚。"
             f"近四年差额：{_tail}；差额若逐年变化，表里的 FCF 率趋势有一部分是"
             "口径漂移不是经营变化"]], diag


FL_GATE = 0.01          # 融资租赁负债达到市值这个比例才打旗
FL_MAX_LAG = 400        # 只在年报里标的公司，最多容许余额比最新数据旧这么多天


def finance_lease_check(facts, shares, mcap, in_net_cash, blend_methods, weights):
    """融资租赁负债没从净现金里扣 -> ([[level, msg]], diag|None)。

    它常放在「其他负债」里，不在债务科目，只看债务会漏掉整笔（MSFT 2026-09-30：$71.0B，
    两年前 $31.4B）。只列影响、不改目标价：真要扣，未来 FCF 也得按同一口径把新增租赁设备
    算进资本开支，只改一头就是重复扣或漏扣。"""
    series = (facts or {}).get("finance_lease_liability_instant") or {}
    series = {k: v for k, v in series.items() if _isnum(v)}
    if not series or not shares:
        return [], None
    end = max(series)
    latest = facts.get("data_latest") or end
    if (date.fromisoformat(latest) - date.fromisoformat(end)).days > FL_MAX_LAG:
        return [], None
    amt = series[end] / 1e6
    ps = amt / shares
    # 净现金进 DCF 和 SOTP；PE 法不含净现金
    wsum = sum(weights[m] for m in blend_methods)
    hit = sum(weights[m] for m in blend_methods if m in ("dcf", "sotp"))
    blend_ps = ps * hit / wsum if wsum else 0.0
    diag = {"asof": end, "liability_musd": round(amt), "per_share": round(ps, 2),
            "blend_per_share": round(blend_ps, 2), "in_net_cash": in_net_cash is True}
    if in_net_cash is True or not mcap or amt < FL_GATE * mcap:
        return [], diag
    return [["yellow",
             f"净现金没有扣融资租赁负债 {amt:,.0f}M（{end}，占市值 {amt / mcap:.1%}）：扣掉的话 DCF 每股少 "
             f"{ps:.1f}，base 综合目标价约少 {blend_ps:.1f}。目标价未改——要扣，未来 FCF 也得把新增"
             "租赁设备算进资本开支，口径才一致"]], diag


def net_cash_scale_check(net_cash, facts):
    """判断层给的净现金和 XBRL 的现金、债务差着数量级 -> [[level, msg]]。

    最常见的是写成了十亿（21.751 而不是 21,751）：净现金小的公司目标价只差千分之几，看不出来，
    净负债大的公司会差很多。各家口径本来就有出入，只打黄旗。"""
    def last(key):
        d = (facts or {}).get(key) or {}
        v = d[max(d)] if d else None
        return v / 1e6 if _isnum(v) else 0.0
    assets = last("cash_instant") + last("st_securities_instant") + last("lt_securities_instant")
    debt = last("lt_debt_instant") + last("current_debt_instant") + last("commercial_paper_instant")
    size = max(assets, debt)
    if size <= 0 or not (abs(net_cash) > 10 * size
                         or abs(net_cash) < size / 200 and abs(assets - debt) > size / 5):
        return []
    return [["yellow", f"净现金 {net_cash:,.4g}M 和 XBRL 的现金与证券 {assets:,.0f}M、债务 {debt:,.0f}M "
                       "差着数量级：请核对单位是不是百万美元"]]


def net_cash_ceiling_check(net_cash, facts, events):
    """净现金高过资产负债表撑得起的上限 -> [[level, msg]]。

    上限 = 现金 + 有价证券 − 长期债务 + 已计入净现金的期后事件。最常见的是附注里的可供出售
    债券总额含着货币基金这类现金等价物，和现金一加就算了两遍（NVDA 2026-10-25：附注 36,200M，
    资产负债表上的债券只有 24,423M，多算 11,777M）。只减长期债务，也不管上市股权该不该算
    进来，都是往宽里放；下限不查，扣掉别的类债务项目是正常的。"""
    def at(key):
        v = ((facts or {}).get(key + "_instant") or {}).get(end)
        return v / 1e6 if _isnum(v) else None

    end = max((facts or {}).get("cash_instant") or {}, default=None)
    # XBRL 比最新一份财报旧时，判断层用的是更新的余额，没法比
    if end is None or end != (facts.get("data_latest") or end):
        return []
    # NVDA 2026 年起不报有价证券合计，拆成债券、股票两行；报了合计的里面已经含股票
    st, lt = at("st_securities"), at("lt_securities")
    if st is None:
        parts = [v for v in (at("debt_securities_st"), at("equity_securities_st")) if v is not None]
        st = sum(parts) if parts else None
    lt = at("debt_securities_lt") if lt is None else lt
    # MSFT 的 LongTermInvestments 是「权益及其他投资」（OpenAI 等股权），不是有价证券。
    # 算进上限的话，净现金多算 37,808M 也不响
    lti = at("inv_long_term")
    lti = lti if lti and lti == lt else None
    if lti:
        lt = None
    cash = at("cash")
    if cash is None or (st is None and lt is None):
        return []                                  # 证券没标或换了标签，上限会偏低，不能比
    sec = (st or 0.0) + (lt or 0.0)
    debt = at("lt_debt") or 0.0
    post = sum(e["net_cash_impact_musd"] for e in events or []
               if isinstance(e, dict) and e.get("reflected_in_net_cash") is True
               and _isnum(e.get("net_cash_impact_musd")))
    cap = cash + sec - debt + post
    over = net_cash - cap
    if over <= 0.05 * (cash + sec):
        return []
    afs = at("afs_securities_total")
    why = (f"附注里的可供出售债券总额 {afs:,.0f}M 可能含现金等价物，和现金相加会算两遍"
           if afs is not None and afs > (at("debt_securities_st") or st or 0.0) + (lt or 0.0)
           else "请核对有没有重复计算，或算进了非流动的投资")
    if lti and over >= 0.5 * lti:
        why = f"长期投资 {lti:,.0f}M 没算进上限，它通常是股权；净现金若含这笔，只有其中的债券该留下"
    return [["yellow", f"净现金 {net_cash:,.0f}M 比资产负债表（{end}）撑得起的上限 {cap:,.0f}M 多 {over:,.0f}M："
                       f"现金 {cash:,.0f} + 有价证券 {sec:,.0f} − 长期债务 {debt:,.0f}"
                       + (f" + 期后事件 {post:,.0f}" if post else "") + f"。{why}"]]


def dcf_nm_check(ddiag, dcf_ps, fcf_base, rev0, fcf_floor=None):
    """DCF 腿的 n.m. 闸（对称补齐 pe_nm / sotp_nm）-> (nm: bool, reason: str|None)。

    此前 PE 腿有 `pe_nm`、SOTP 腿有 `sotp_nm`，唯独 DCF 腿在 blend_methods 里
    **硬编码恒在**，TUNING.md 还把它写成"综合退化为 DCF"的最后兜底腿。对一家
    TTM FCF 为负的发行人这恰好反了：现金流锚都没有的那条腿拿到了满额投票权。

    AMZN 2026-09-19 实测：TTM FCF -11,625M（-1.5% 营收），三档 DCF 腿分别
    73.6/159.6/257.9，把 base 综合从 PE 腿的 256.6（= 自身交易区间中位 257.5）
    拖到 201.8（-20%）；bear 的 73.6/股 = 全公司 802B，而 AWS 单分部 FY25 营业
    利润就有 45,606M。这不是悲观情景，是终值那一个数字的算术产物。

    闸门只用**不可被假设层反向调节**的判据——判断层改 margins 路径不能把自己
    重新投票进来（否则就是 TUNING.md 警告的"扭曲假设消红旗"的镜像）：
      ① pre_fcf：TTM FCF <= 2% 营收。与 dcf_diag_warnings 同一条谓词——那里
         据此承认『DCF权益/TTM FCF』护栏"未生效"。**校验一条腿的护栏跑不起来
         时，这条腿不该有投票权**，这是同一个事实的两半。判据取自 reported TTM，
         与情景假设无关。天生薄利但年年为正的公司另有界线（fcf_floor，见
         steady_thin_margin），同样只取自申报的历史。
      ② dcf_ps <= 0：负数进算术平均没有估值语义（今天已是 red，但仍留在综合里）。
      ③ pv_explicit <= 0 的退化形态（tv_pv_share 为 None 而 tv_pv > 0）：显式期
         现值非正 = 估值 100% 押终值，比 >75% 更极端。
    刻意**不**把 tv_pv_share > 0.75 写进闸门：那个量由 margins 路径决定，是可被
    假设层调节的，且今天已有 red 通道打回判断层，再叠一道 n.m. 等于双重处罚。

    退出综合 ≠ 隐藏：dcf_ps 仍照算、照进 valuation.json 与报告 DCF 页。
    """
    if dcf_ps <= 0:
        return True, f"DCF 每股价值 {dcf_ps:.1f} <= 0"
    if no_fcf_anchor(fcf_base, rev0, fcf_floor):
        return True, (f"TTM FCF {fcf_base:,.0f}M 占营收 {fcf_base / rev0:.1%} "
                      f"(<={(PE_OPM_FLOOR if fcf_floor is None else fcf_floor) * 100:.2g}%)，『DCF权益/TTM FCF』护栏无法生效")
    if ddiag.get("tv_pv_share") is None and (ddiag.get("tv_pv") or 0) > 0:
        return True, (f"显式期现值非正（{ddiag.get('pv_explicit') or 0:,.0f}M），"
                      "估值 100% 押终值")
    return False, None


def amort_ttm_musd(facts):
    """无形资产摊销 TTM（$M）-> (value|None, note)。（0030，SOTP 诊断用）

    最近 4 个连续季度直加；季度不齐时退回最新财年并注明口径；
    都没有返回 None——调用方据此**不出**加回诊断，不拿 0 冒充"没有摊销"。

    时效闸（相对 facts.data_latest）：季度序列末季须在 120 天内、年度须在 455 天内。
    发行人会停标这个概念——AAPL 最后一次是 FY2017、KO 是 FY2023，不设闸会拿
    九年前的数冒充当前摊销（12 只票实跑时抓到）。"""
    anchor = (facts or {}).get("data_latest")

    def _fresh(end, max_days):
        if not anchor:
            return True
        return (date.fromisoformat(anchor) - date.fromisoformat(end)).days <= max_days
    q = sorted(((facts or {}).get("amortization_quarterly") or {}).items())[-4:]
    if len(q) == 4 and all(_isnum(v) for _, v in q) and _fresh(q[-1][0], 120):
        if consecutive([k for k, _ in q]):
            return sum(v for _, v in q) / 1e6, f"TTM（{q[0][0]}~{q[-1][0]} 四季）"
    a = sorted(((facts or {}).get("amortization_annual") or {}).items())
    if a and _isnum(a[-1][1]) and _fresh(a[-1][0], 455):
        return a[-1][1] / 1e6, f"= FY({a[-1][0]})（季度不齐，退回最新财年）"
    return None, None


def sotp_addback_diag(pe_target, fwd_shares, net_cash, op1, seg1_share, m1, m2, amort):
    """SOTP 腿「加回无形资产摊销」后的对照 -> dict|None。（0030，只诊断不改数）

    vintages 43 个 gate-clean base 样本里 37 个 SOTP < PE，11 只票全中——是结构不是
    噪声。第一嫌疑是口径错配：判断层取的分部可比倍数多是按**摊销前**分部利润报的，
    却乘在**摊销后**的合并 GAAP 营业利润 op1 上，越爱并购越被压（IBM FY25 摊销
    $2.74B ≈ 营业利润的四分之一）。这里把摊销加回 EBIT 再算一遍 SOTP 权益价值，
    与 PE 腿的偏离放在一起：偏离显著收窄 → 口径错配是主因；不收窄 → 去查
    seg1_share 或倍数本身。**不进综合、不改任何腿的数**——先看诊断再决定改哪。
    摊销按 TTM 平移到前瞻期（与 op1 的前瞻期差一个增速，诊断量级足够）。"""
    if (not _isnum(amort) or amort <= 0 or op1 <= 0 or pe_target <= 0
            or not fwd_shares):
        return None
    w = seg1_share * m1 + (1 - seg1_share) * m2
    if w <= 0:
        return None
    ev_pe = pe_target * fwd_shares - net_cash
    ev_sotp, ev_sotp_ab = w * op1, w * (op1 + amort)
    return dict(amort_musd=round(amort), amort_share_of_op1=round(amort / op1, 3),
                ev_ebit_sotp=round(w, 1),
                sotp_vs_pe=round(ev_pe / ev_sotp - 1, 3),
                sotp_vs_pe_after_addback=round(ev_pe / ev_sotp_ab - 1, 3),
                sotp_ps_addback=round((ev_sotp_ab + net_cash) / fwd_shares, 1))


def leg_multiple_crosscheck(pe_target, fwd_shares, net_cash, op1,
                            seg1_share, m1, m2, tol=0.25, addback=None):
    """PE 腿与 SOTP 腿的倍数自洽性 -> [[level, msg]]。

    两条腿给同一家公司、同一情景的同一笔盈利定价，却分别从两套心证取倍数：
    `pe` 来自历史 NTM 带 P50，`m1/m2` 来自分部可比——中间没有任何环节检查它们
    是否指向同一个企业价值。把 PE 腿的目标权益值换算回 EV/EBIT 就能直接比。

    AMZN 2026-09-19 实测 bear/base/bull = +53%/+36%/+21%（PE 腿 22.4/24.8/26.3x
    vs SOTP 设定 14.6/18.2/21.8x）——同一情景里两条腿差三分之一还照样进算术平均；
    META 同日 +5%/+8%/+9%，config 是校准过的。这条判据能干净地把两者分开。

    yellow 不 red：这是给判断层的校准提示，让它**显式**决定该动 pe 还是动 m1/m2。
    走 red 会触发 gate 打回，而打回的最省力解法是把倍数互相凑齐——那是假设洗白，
    不是校准。
    """
    if op1 <= 0 or pe_target <= 0 or not fwd_shares:
        return []
    ev_ebit_pe = (pe_target * fwd_shares - net_cash) / op1
    ev_ebit_sotp = seg1_share * m1 + (1 - seg1_share) * m2
    if ev_ebit_sotp <= 0 or ev_ebit_pe <= 0:
        return []
    dev = ev_ebit_pe / ev_ebit_sotp - 1
    if abs(dev) <= tol:
        return []
    # 摊销加回诊断（0030，sotp_addback_diag）：只给数，不判哪条腿错
    tail = ""
    if addback:
        after = addback["sotp_vs_pe_after_addback"]
        tail = (f"；把无形资产摊销 {addback['amort_musd']:,}M（营业利润的 "
                f"{addback['amort_share_of_op1']:.0%}）加回 EBIT 后偏离 {after:+.0%}"
                + ("——分部可比倍数若按摊销前利润报，口径错配可解释大部分差距"
                   if abs(after) <= tol else
                   "——加回后仍超阈值，摊销口径不是主因，查 seg1_share 或倍数本身"))
    return [["yellow", f"PE 腿隐含 EV/EBIT {ev_ebit_pe:.1f}x 与 SOTP 腿设定 "
                       f"{ev_ebit_sotp:.1f}x 偏离 {dev:+.0%}（>±{tol:.0%}）——"
                       "两条腿在给同一笔营业利润定两个价，请对齐 pe 与 m1/m2 的口径"
                       + tail]]


def blend_legs(vals, blend_methods, weights):
    """加权综合 + 离散度 + **腿值区间** -> (blend, spread, rng)。

    rng 是本轮新增：`method_spread` 此前只打一条"各法分歧大"的黄旗，然后照样
    输出算术平均——告警没有任何后果，读报告的人拿到的还是一个看起来很精确的
    点估计。给出参与综合的腿的 [min, max]，点估计就没法被当成精度读了。

    刻意不做的两件事：不改 spread 的 >2 阈值、不把它升 red。升 red 会走 gate
    打回判断层，而清除它最省力的办法是把各腿假设互相凑拢——正是 TUNING.md
    警告过的"扭曲假设消红旗"。区间是呈现层的约束，判断层无法靠调参绕开。
    """
    if not blend_methods:
        return None, None, None
    picked = [vals[m] for m in blend_methods]
    wsum = sum(weights[m] for m in blend_methods)
    blend = (sum(vals[m] * weights[m] for m in blend_methods) / wsum
             if wsum > 0 else sum(picked) / len(picked))
    spread = (round(max(picked) / min(picked), 2)
              if len(picked) > 1 and min(picked) > 0 else None)
    rng = [round(min(picked), 1), round(max(picked), 1)] if len(picked) > 1 else None
    return blend, spread, rng


def dcf_diag_warnings(ddiag, dcf_eq, fcf_base, rev0, ocf, fcf_floor=None):
    """DCF 三道巡航护栏（第10年营收倍数 / 终值占比 / P/FCF 界外）-> [[level, msg]]。

    从情景循环抽出的纯函数（派生诊断量写回 ddiag），便于按 test_valuation_guards
    的 ast 抽取手法直接单测。本轮修的三个覆盖洞：
    ① TV 占比 >75% 的 red 对 TTM FCF 非正/近零（pre-FCF）发行人是结构必然——
      wacc−tg 给定时终值倍数是数学，red 会经 econ-review 打回判断层，逼它扭曲
      margins 消红旗（RKLB 实测级联）。判据与下方 P/FCF 护栏同一条（fcf_base >
      2% 营收的补集），pre-FCF 降级 yellow，与 trough/P-FCF 护栏的自动放宽一致。
    ② pv_explicit<=0 时 dcf() 把 tv_pv_share 置 None，truthiness 闸门整条跳过——
      「估值全押终值」的**最坏形态**恰好免检（RKLB bear 实测）。tv_pv>0 而
      share=None 时按同级补发，措辞点明显式期 PV 非正。
    ③ OCF 兜底黄旗的措辞说「TTM FCF 非正」而闸门是 <=2% 营收——0<FCF<=2% 时
      自相矛盾。措辞改为如实反映闸门，数额与占比都给。
    """
    warnings = []
    # pre-FCF 判据 = P/FCF 护栏闸门的补集（fcf_base <= 2% 营收），两处必须同一条：
    # 各设一条会出现"P/FCF 护栏认定无意义、TV 红旗却按有意义打回"的自相矛盾
    pre_fcf = no_fcf_anchor(fcf_base, rev0, fcf_floor)
    if ddiag["yrN_rev_multiple"] and ddiag["yrN_rev_multiple"] > 8:
        warnings.append(["red", f"DCF 第10年营收为 TTM 的 {ddiag['yrN_rev_multiple']:.1f} 倍"
                                "（>8x，隐含 10 年 CAGR >23%）——增长路径过于激进"])
    _tvs = ddiag["tv_pv_share"]
    _tv_lv = "yellow" if pre_fcf else "red"
    _tv_tail = ("。TTM FCF 非正/近零：pre-FCF 发行人 TV 占比高属结构性，降级黄旗"
                "（终值利润率依据仍须在 rationale.dcf_margin 交代）" if pre_fcf else "")
    if _tvs and _tvs > 0.75:
        warnings.append([_tv_lv, f"终值折现占 EV {_tvs:.0%}（>75%）——"
                                 "估值几乎全押在永续段，对 wacc-tg 极端敏感" + _tv_tail])
    elif _tvs is None and (ddiag.get("tv_pv") or 0) > 0:
        warnings.append([_tv_lv,
                         f"显式期 PV 非正（{ddiag.get('pv_explicit') or 0:,.0f}M），"
                         f"估值全押终值（终值 PV {ddiag['tv_pv']:,.0f}M，占比无法定义）"
                         "——比 >75% 更极端的同一形态，对 wacc-tg 的敏感性只增不减"
                         + _tv_tail])
    if not pre_fcf:
        p_fcf = dcf_eq / fcf_base
        ddiag["dcf_equity_over_ttm_fcf"] = round(p_fcf, 1)
        if not 5 <= p_fcf <= 90:
            warnings.append(["red", f"DCF 隐含股权价值为 TTM FCF 的 {p_fcf:.1f} 倍"
                                    "（界外 [5,90]）——路径假设与当前现金流量级脱节"])
    else:
        # capex 周期股（AMZN TTM FCF −1.5%）走到这里：P/FCF 无意义，此前**整条
        # 护栏静默跳过**——而 FCF 为负恰是 DCF 最不可靠的时候。不静默，改用 OCF
        # 当备用锚（AMZN TTM OCF/营收 20.8%，正且稳）并说明本护栏未生效。
        # 不给 OCF 设硬区间：跨行业的 P/OCF 合理带无法一刀切，给数不判罚。
        _p_ocf = (dcf_eq / ocf) if _isnum(ocf) and ocf > 0 else None
        if _p_ocf is not None:
            ddiag["dcf_equity_over_ttm_ocf"] = round(_p_ocf, 1)
        # 三档各出一条完整解释太吵（AMZN 实测刷了三遍同样的话）——压成一句：
        # 事实 + 本档的备用锚数字。为什么要紧由 base 的终值敏感性那条承担。
        # 措辞如实反映闸门（非正**或**占营收<=2%）：0<FCF<=2% 时说"非正"是撒谎
        warnings.append(["yellow",
                         f"TTM FCF {fcf_base:,.0f}M 非正或占营收 <=2%"
                         f"（实际占比 {fcf_base / rev0:.1%}），"
                         "『DCF权益/TTM FCF』护栏未生效"
                         + (f"；改用 OCF 锚 = {_p_ocf:.1f}x" if _p_ocf is not None
                            else "；TTM OCF 亦非正，无备用锚")])
    return warnings


# 营收起点（$M，含）-> base / bull 的十年年均增速上限。来自 growth_base_rates.py 对 SEC 申报的统计
# （2009–2015 起步、十年后仍在申报的公司）：起点 ≥$10B 的约 2% 做到 15%、约 1% 做到 20%；
# $2–10B 的约 2% 做到 20%。更小的公司仍只看上面的 8 倍线。
GROWTH_BASE_RATES = ((10_000, {"base": 0.15, "bull": 0.20}), (2_000, {"base": 0.20}))


def growth_base_rate_warnings(scen_name, rev0, mult, years=10):
    """按公司规模查十年增速 -> [[level, msg]]。

    8 倍那条线不看规模：NVDA 从 $362B 起步、十年 5.6 倍（年均 19%）一声不吭地进了「合理」情景，
    而历史上 $50B 以上起步做到 15% 的只有亚马逊、Alphabet、苹果。用户指出后才发现（2027-01-02）。"""
    if not mult or mult <= 0 or round(mult, 2) > 8:      # >8 倍已经有红旗（按两位小数判），不重复
        return []
    limit = next((lim.get(scen_name) for floor, lim in GROWTH_BASE_RATES if rev0 >= floor), None)
    cagr = mult ** (1 / years) - 1
    if limit is None or cagr <= limit:
        return []
    rare = "约 1%" if scen_name == "bull" else "约 2%"
    return [["red", f"DCF 第10年营收为 TTM 的 {mult:.1f} 倍（年均 {cagr:.0%}），以 ${rev0 / 1000:,.0f}B 的起点，"
                    f"历史上只有{rare}的公司十年年均超过 {limit:.0%}——这不是「{'乐观' if scen_name == 'bull' else '合理'}」情景该有的"
                    "增速，请下调 g0/gN；终值利润率和目标 PE 也要按同一个前景一起看。"
                    "例外：TTM 还没含完整并购时，按并表后的年化营收重算，并在 rationale.g 写明"]]


def ps_reference(psb, rev1, fwd_shares, scen_name, ddiag):
    """近零利润守卫的 P/S 参考价片段（不入综合）-> 追加进黄旗文案的字符串。

    thin_coverage 的带子没有锚的话语权——pe_band_check/交易区间/锚注入三处都按
    同一闸门停用，唯独这里此前不看该字段：60 天薄样本的 P50 照样被拿去乘参考价。
    薄带只注明覆盖不足，不给数（ddiag 也不写 ps_ref）。
    """
    psb = psb or {}
    if psb.get("thin_coverage"):
        return (f"；P/S 参考带覆盖不足（{psb.get('days')} 天）——"
                "薄样本无锚话语权，参考价不出")
    _psp = (psb.get("recent") or {}).get("pctiles") or psb.get("pctiles") or {}
    if "50" not in _psp or not fwd_shares:
        return ""
    _rps1 = rev1 / fwd_shares
    ddiag["ps_ref"] = {
        "basis": psb.get("basis"),
        "window": ("recent" if (psb.get("recent") or {}).get("pctiles") else "full"),
        "ps_p50": round(float(_psp["50"]), 2), "rps1": round(_rps1, 2),
        "px": {q: round(float(_psp[q]) * _rps1, 1)
               for q in ("25", "50", "75") if q in _psp}}
    return (f"；P/S 参考（不入综合）：历史 P/S P50 {float(_psp['50']):.2f}x × "
            f"{scen_name} 每股营收 {_rps1:.2f} ≈ {float(_psp['50']) * _rps1:.1f}")


# ---- 战略持股（0033）：非经营性持股进 DCF 与 SOTP 的「企业价值 → 股权价值」桥 ----
# AMZN 的 Anthropic/OpenAI 持股（TODO v0.4.4 估约 $18.7/股税后）此前不进任何一条腿：
# FCFF 不含重估收益、EBIT 不含营业外、net_cash 只收现金与有价证券。口径（2026-09-25
# 与本人确认）：按资产负债表**账面值**、只进 DCF 与 SOTP、非上市打 20% 折价、上市不打折、
# 未实现收益按 21% 计税。PE 腿不动——other_income 可能已含权益法损益、历史倍数也
# 已含部分市场对持股的定价，加进去有重复计算风险；只在诊断里给一个参考数。
HOLD_DISCOUNT = {"private": 0.20, "public": 0.0}
HOLD_KIND_CN = {"private": "非上市", "public": "上市"}
HOLD_GAIN_TAX = 0.21
# 上限核对用的 XBRL 投资类科目：**只当上限**，不当数用——几个科目之间可能互相包含
# （LongTermInvestments 常含权益法与非上市股权），加总只会让上限更松，不会误杀。
# 它挡的是量级错误：把「持股比例 × 最新一轮估值」当账面值（AI 实验室常是账面的数倍）
HOLD_CAP_KEYS = ("inv_nonmarketable_equity_instant", "inv_equity_method_instant",
                 "inv_long_term_instant", "inv_other_long_term_instant",
                 "afs_securities_total_instant", "equity_securities_st_instant")


def holdings_xbrl_cap(facts, max_age_days=400):
    """XBRL 投资类科目合计（$M）-> (cap|None, {key: [期末, $M]})。

    各科目取最新一期；比数据最新期（facts.data_latest，缺了才退回各科目里最新的一期）
    早 max_age_days 以上的科目剔除——停标的旧概念会把上限撑大。AAPL 实测：非上市股权
    最后一次标在 2021-06、AFS 合计 2020-12（$195.6B），只拿科目彼此比较时两者都"新鲜"，
    上限被撑到 $198B。400 天是为了留住只在 10-K 里标的科目（权益法投资常见）。
    一个科目都没有返回 (None, {})——调用方据此判「无从核对」，不拿 0 当上限。"""
    latest = {}
    for k in HOLD_CAP_KEYS:
        vals = [(e, v) for e, v in ((facts or {}).get(k) or {}).items()
                if _isnum(v) and v > 0]
        if vals:
            latest[k] = max(vals)
    if not latest:
        return None, {}
    anchor = date.fromisoformat((facts or {}).get("data_latest")
                                or max(e for e, _ in latest.values()))
    parts = {k: [e, round(v / 1e6, 1)] for k, (e, v) in latest.items()
             if (anchor - date.fromisoformat(e)).days <= max_age_days}
    if not parts:
        return None, {}
    return round(sum(p[1] for p in parts.values()), 1), parts


def strategic_holdings_value(items, cap, shares, cap_parts=None, tol=0.02, ppce_out=None,
                             evidence=None):
    """判断层申报的战略持股 -> (计入 DCF/SOTP 的税后价值 $M, 明细 dict|None, [[level, msg]])。

    没申报（None 或 []）返回 (0.0, None, [])：调用方加 0.0，输出逐位不变。
    每一处拿不准都走「不计入」（宁缺勿重，缺的只是回到改动前的状态）：
    - in_net_cash / income_in_operating_income 必须**显式 false** 才计入：前者为真是
      已在净现金里，后者为真是收益已在营业利润里（倍数和现金流都已含它）
    - XBRL 没有任何投资类科目可核对 → 整体不计入（黄旗）
    - 申报账面值合计超过 XBRL 上限 → 整体不计入（红旗，服务层打回判断层一次）
    - 期后追加投资（post_period_investment_musd）：这笔现金若已按期后事件从 net_cash
      扣掉，就得在持股里加回，否则钱凭空消失（AMZN 实测：6/30 之后又投 OpenAI $21.3B）；
      若没扣，加回就是重复。所以只在合计 <= ppce_out（期后事件里 reflected_in_net_cash=true
      的净现金流出之和）时计入，否则期后部分整体不计入（黄旗），报告期末账面值照常计入。
      上限核对只看报告期末账面值——XBRL 里本来就没有期后的钱。
    - evidence（holdings_evidence.check_holding 的结果，与 items 逐项对应；None = 没核对）：
      账面值在 XBRL 和财报全文里都找不到 → 该项不计入（红旗，打回一次）；期后金额找不到
      → 期后部分不计入（黄旗）；公允价值层级表显示的上市状态和申报的 kind 相反 → 按财报的
      算（黄旗）。后者不打回：财报原文已经给了答案，不值得再花一次判断层调用
    计入的每项：(账面值 + 期后追加) × (1 − 折价) − 21% × max(0, 折价后 − 成本 − 期后追加)；
    没给成本按账面值全额计税（期后追加是刚投的现金，按成本处理）。"""
    if not items:
        return 0.0, None, []
    rows, warns, no_source, post_missing, older, rekind = [], [], [], [], [], []

    def _net(cv, pp, kind, basis):
        v = (cv + pp) * (1 - HOLD_DISCOUNT[kind])
        tax = HOLD_GAIN_TAX * max(0.0, v - basis - pp)
        return v, tax, v - tax

    for i, it in enumerate(items):
        it = it if isinstance(it, dict) else {}
        name = str(it.get("name") or f"#{i + 1}")
        cv, kind = it.get("carrying_value_musd"), it.get("kind")
        if not _isnum(cv) or cv <= 0 or kind not in HOLD_DISCOUNT:
            rows.append(dict(name=name, counted=False,
                             reason="字段不全（须有 carrying_value_musd>0 与 kind=private|public）"))
            continue
        row = dict(name=name, kind=kind, carrying_musd=round(float(cv), 1))
        if it.get("in_net_cash") is not False:
            row.update(counted=False, reason=("已在 net_cash 里" if it.get("in_net_cash") is True
                                              else "未声明 in_net_cash=false"))
        elif it.get("income_in_operating_income") is not False:
            row.update(counted=False,
                       reason=("收益已在营业利润里" if it.get("income_in_operating_income") is True
                               else "未声明 income_in_operating_income=false"))
        else:
            basis = it.get("cost_basis_musd")
            has_basis = _isnum(basis) and basis >= 0
            pp = it.get("post_period_investment_musd")
            row.update(counted=True,
                       cost_basis_musd=round(float(basis), 1) if has_basis else None,
                       post_period_musd=round(float(pp), 1) if _isnum(pp) and pp > 0 else 0.0,
                       _basis=float(basis) if has_basis else 0.0)
            ev = evidence[i] if evidence is not None else None
            if ev is not None:
                row["evidence"] = ev["detail"]
                if ev["post_ok"] is False:
                    post_missing.append(name)
                    row["post_period_musd"] = 0.0
                if ev["ok"] and ev.get("older"):
                    older.append(f"{name} {row['carrying_musd']:,.0f}M（{ev['detail']}）")
                if ev.get("listing") and ev["listing"] != kind:
                    row.update(kind=ev["listing"], declared_kind=kind)
                    rekind.append(f"{name} 申报{HOLD_KIND_CN[kind]}，财报显示"
                                  f"{HOLD_KIND_CN[ev['listing']]}（{ev['listing_detail']}）")
                if not ev["ok"]:
                    row.update(counted=False, reason="金额找不到出处")
                    no_source.append(f"{name} {row['carrying_musd']:,.0f}M（{ev['detail']}）")
                    for k in ("_basis", "cost_basis_musd", "post_period_musd"):
                        row.pop(k)
        rows.append(row)
    elig = [r for r in rows if r["counted"]]
    cv_sum = round(sum(r["carrying_musd"] for r in elig), 1)
    pp_sum = round(sum(r["post_period_musd"] for r in elig), 1)
    pp_ok = pp_sum > 0 and _isnum(ppce_out) and pp_sum <= ppce_out * (1 + tol)
    for r in elig:
        pp = r["post_period_musd"] if pp_ok else 0.0
        v, tax, net = _net(r["carrying_musd"], pp, r["kind"], r.pop("_basis"))
        r.update(after_discount_musd=round(v, 1), tax_musd=round(tax, 1), net_musd=round(net, 1))
    status = "counted" if elig else "no_source" if no_source else "none_eligible"
    if no_source:
        warns.append(["red",
                      "战略持股金额找不到出处，以下各项未计入——" + "；".join(no_source)
                      + "。请改成财报附注或资产负债表里**最新报告期末**的原数；账面值若是几行"
                      "加减出来的，把各行原数写进 carrying_components_musd（减项写负数）；"
                      "找不到原数就删掉这一项"])
    if older:
        warns.append(["yellow", "战略持股金额只在较早的财报里找到，最新一期里没有，可能是上期余额"
                      "（仍计入，请核对）——" + "；".join(older)])
    if rekind:
        warns.append(["yellow", "战略持股的上市状态和财报公允价值层级表不一致，折价已按财报的算"
                      "（Level 1 = 上市，Level 3 = 非上市）——" + "；".join(rekind)])
    if post_missing:
        warns.append(["yellow", "期后追加投资的金额在财报原文里找不到，期后部分未计入——"
                      + "、".join(post_missing)])
    if elig and cap is None:
        status = "unverified"
        warns.append(["yellow",
                      f"战略持股申报账面值 {cv_sum:,.0f}M，但 XBRL 里没有投资类科目可核对上限"
                      "——本次未计入任何一条腿（宁缺勿错）；如确有，请对照资产负债表人工核对"])
    elif elig and cv_sum > cap * (1 + tol):
        status = "over_cap"
        _p = "、".join(f"{k.replace('_instant', '')} {v[1]:,.0f}M" for k, v in (cap_parts or {}).items())
        warns.append(["red",
                      f"战略持股申报账面值合计 {cv_sum:,.0f}M 超过 XBRL 投资类科目合计 "
                      f"{cap:,.0f}M（{_p}）——请按资产负债表账面值申报（不要用 持股比例×最新一轮"
                      "估值；报告期后才投的钱写进 post_period_investment_musd，不要并进账面值），"
                      "并剔除已在 net_cash 里的项；本次未计入任何一条腿"])
    if status in ("unverified", "over_cap"):
        for r in elig:
            r.update(counted=False, reason="未通过 XBRL 上限核对" if status == "over_cap"
                     else "XBRL 无投资类科目可核对")
    elif status == "counted" and pp_sum > 0 and not pp_ok:
        warns.append(["yellow",
                      f"期后追加投资合计 {pp_sum:,.0f}M 超过期后事件里已确认从 net_cash 扣掉的流出 "
                      f"{ppce_out or 0:,.0f}M（post_period_capital_events 中 reflected_in_net_cash="
                      "true 的负 net_cash_impact_musd）——期后部分未计入，免得与净现金重复；"
                      "报告期末账面值照常计入"])
    value = round(sum(r["net_musd"] for r in rows if r["counted"]), 1)
    skipped = [f"{r['name']}（{r['reason']}）" for r in rows
               if not r["counted"] and r.get("reason", "").startswith(("未声明", "字段不全"))]
    if skipped:
        warns.append(["yellow", "战略持股以下各项未计入——" + "；".join(skipped)])
    if status == "counted":
        _it = "；".join(
            f"{r['name']} 账面 {r['carrying_musd']:,.0f}"
            + (f" + 期后 {r['post_period_musd']:,.0f}" if pp_ok and r["post_period_musd"] else "")
            + f" → 税后 {r['net_musd']:,.0f}"
            + ("（未给成本，按全额计税）" if r["cost_basis_musd"] is None else "")
            for r in rows if r["counted"])
        warns.append(["info",
                      f"战略持股计入 DCF 与 SOTP（PE 腿不含，诊断里另给参考数）：账面 {cv_sum:,.0f}M"
                      + (f" + 期后追加 {pp_sum:,.0f}M" if pp_ok else "")
                      + f" → 折价（非上市 {HOLD_DISCOUNT['private']:.0%}、上市不打折）、未实现收益按 "
                      f"{HOLD_GAIN_TAX:.0%} 计税 → {value:,.0f}M"
                      + (f"（每股 {value / shares:.2f}）" if shares else "") + f"。逐项 $M：{_it}"])
    detail = dict(status=status, value_musd=value,
                  per_share=round(value / shares, 2) if shares else None,
                  carrying_musd=cv_sum, cap_musd=cap, cap_parts=cap_parts or {},
                  post_period_musd=pp_sum,
                  post_period_counted=bool(pp_ok and status == "counted"),
                  post_period_confirmed_outflow_musd=ppce_out,
                  discount=dict(HOLD_DISCOUNT), gain_tax=HOLD_GAIN_TAX,
                  legs=["dcf", "sotp"], items=rows)
    return value, detail, warns


ttm = facts["ttm"]
rev0 = ttm["revenue"]["value"] / 1e6

# XBRL 严重滞后时（外国发行人 6-K 无季度 XBRL；或业绩 8-K 已出而 10-Q 未交），
# 判断层可从财报原文提取真实 TTM 营收作为基准覆盖（与 net_cash/adj_ni 同属
# "LLM 提取事实并注明出处"，非算术）。必须在 MODE 分支之前生效：financials
# （银行/券商/fintech）恰好是 10-Q 滞后业绩公布 2-6 周的重灾区，此前这段落在
# 分支之后，financials 拿到 override 也会静默按上一季度基准估值。
rev0_note = ""
rev0_reported = rev0   # 覆盖前的 XBRL 口径营收——P/FCF 红旗按利润率换算用
if cfg.get("ttm_revenue_override"):
    rev0 = float(cfg["ttm_revenue_override"])
    rev0_note = cfg.get("ttm_revenue_note", "判断层按财报原文修正的 TTM 营收基准")

if MODE == "financials":
    # ================= 金融股：PE 法 + P/TBV 法 =================
    ttm_m = {k: round(ttm[k]["value"] / 1e6)
             for k in ("revenue", "pretax_income", "net_income")}
    ttm_m["revenue"] = round(rev0)   # 覆盖生效时与情景基准/Excel 公式区同源
    eq = facts["equity_instant"]
    gw = facts.get("goodwill_instant") or {}
    it = facts.get("intangibles_instant") or {}
    eq_end, eq_val = list(eq.items())[-1]
    # 优先股不归普通股股东（GS 占权益 12%）。有的公司只在年报里标（BAC），所以放宽到一年多；
    # 更早的是停用的标签（JPM 有一个停在 2009 年），不用
    pref_eq = _near(facts.get("preferred_equity_instant"), eq_end, 400) or 0
    tbv = round((eq_val - (list(gw.values())[-1] if gw else 0)
                 - (list(it.values())[-1] if it else 0) - pref_eq) / 1e6)
    # 每股 TBV 的分母用**时点流通股**，与 ptbv_band 的历史序列同源（PR #3 review）：
    # TBV 是时点存量，配加权平均稀释股数是流量均值配存量——增发季（SOFI 型）加权数
    # ≈期末股数的一半，当前每股 TBV 被高估近一倍，拿它去比一条按时点股数算出来的
    # 历史带，等于两个口径相减，锚给出的目标价系统性偏错。
    # 注意只换这一个分母：adj_eps 必须继续用加权稀释股数（GAAP EPS 口径），
    # 把 cfg["shares"] 全局换掉会把 EPS 一起算错。
    # 时点股数也要和权益同期、大于 0：IBKR 的停在 2015 年，HOOD 的最后一期是 0
    _sho = _near(facts.get("shares_outstanding_instant"), eq_end)
    if _sho and _sho > 0:
        # XBRL 是普通股股数，cfg["shares"] 已折成 ADR，这里也要折
        tbv_shares = round(_sho / 1e6 / (cfg.get("adr_multiple") or 1.0), 4)
        tbv_shares_basis = "instant"
    else:
        tbv_shares = cfg["shares"]
        tbv_shares_basis = "weighted_avg_fallback"
    tbv_ps = tbv / tbv_shares
    # 有形账面值为负或薄到股价的 1/25 以下（目标 P/TBV 上限才 8 倍）：靠收购长大的券商
    # （LPLA）常见，这时「账面值 × 倍数」没有意义
    tbv_nm = tbv <= 0 or tbv_ps < cfg["price"] / 25
    # 优先股股息：每股盈利是归普通股的。按最近十二个月的金额从净利里扣，它不随利润涨跌
    pref_div = (facts.get("preferred_dividends_ttm") or 0) / 1e6
    adj_ni_common = cfg["adj_ni"] - pref_div

    out = dict(
        ticker=cfg["ticker"], name=cfg["name"], date=cfg["date"], mode="financials",
        # financials 语义 v2（2026-08-14）：P/TBV 带锚（判断层注入 + ptbv_band_check）
        # 改变 base ptbv 的产生方式与目标价水平——与 standard v2→v3 的理由同构，
        # 锚前(v1)/锚后(v2) 金融股样本在 trend/compare 里必须按版本隔离。
        # v3（2026-09-06）：跨情景排序 + 亏损协议（nm<=0 → pe=0，PE 腿 n.m. 剔出
        # 综合）+ 微利守卫——亏损/微利票的综合从「假微利 × 倍数」变成 P/TBV 单腿，
        # 目标价的产生方式结构性改变，v2 样本不可与 v3 混聚，连续性锚跨版本失效重建
        # v4（2026-12-26）：有形账面值和每股盈利都改成归普通股（减优先股、减优先股股息）；
        # 有形账面值为负或太薄时 P/TBV 腿退出综合
        semantics_version=4,
        blend_weights={m: BLEND_W[m] for m in ("pe", "ptbv")},
        meta=dict(price=cfg["price"], mcap=cfg["mcap"], shares=cfg["shares"],
                  fwd_shares=cfg["fwd_shares"], fwd_label=cfg["fwd_label"],
                  tbv=tbv, tbv_ps=round(tbv_ps, 2), tbv_asof=eq_end,
                  # 分母与口径都要可见：报告/verify 要用同一个数，读者也要能看出
                  # 这次是时点股数还是退回了加权稀释
                  tbv_shares=tbv_shares, tbv_shares_basis=tbv_shares_basis,
                  preferred_equity=round(pref_eq / 1e6), preferred_dividends=round(pref_div, 6),
                  ptbv_nm=tbv_nm, judge=cfg.get("judge"),
                  adr_multiple=cfg.get("adr_multiple", 1.0),
                  currency=cfg.get("currency", "USD"), vintage=VINTAGE,
                  # XBRL 结构化数据的期末——与 vintage.report_end（定期报告期末）
                  # 是两回事：外国发行人 6-K 无季度 XBRL 时二者能差一年以上
                  # （TSM 实测 report_end=2026-06-30 而 data_latest=2024-12-31），
                  # 报告里标注"哪些行还停在旧窗口"必须用这个。
                  data_latest=facts.get("data_latest")),
        ttm=ttm_m, adj_ni=cfg["adj_ni"], adj_eps=round(adj_ni_common / cfg["shares"], 2),
        rev0_musd=rev0,         # 未取整的营收基准，Excel 用它（见 standard 分支）
        rote_ttm=None if tbv_nm else round(adj_ni_common / tbv, 4),
        notes=cfg["notes"], rationale=cfg["rationale"], adj_note=cfg["adj_note"],
        rev0_note=rev0_note, scenarios={}, manifest=manifest,
        # 情景无关警告的全局通道（0015，与 standard 同构）
        warnings_global=[],
    )

    for name, s in cfg["scenarios"].items():
        rev1 = rev0 * (1 + s["g"])
        ni1 = rev1 * s["nm"]
        eps1 = (ni1 - pref_div) / cfg["fwd_shares"]
        pe_ps = eps1 * s["pe"]
        ptbv_ps = tbv_ps * s["ptbv"]
        rote1 = None if tbv_nm else (ni1 - pref_div) / tbv
        justified = None if tbv_nm else (rote1 - s["tg"]) / (s["wacc"] - s["tg"])
        # 近零/亏损守卫（fin v3，镜像 standard 的 pe_nm）：亏损（校验层已强制
        # pe=0）或微利（nm<1%）时「盈利×倍数」是除法事故不是估值——刚扭亏票
        # 的 bear 假微利 × 15-30x 会把一个 ≈0 的数字当估值腿拖低综合（standard
        # 的 COIN 实测同型）。PE 腿标 n.m. 退出综合，综合退化为 P/TBV 单腿；
        # pe_target 仍照算并展示——退出综合 ≠ 隐藏。
        pe_nm = eps1 <= 0 or s["nm"] < 0.01
        blend_methods = (["pe"] if not pe_nm else []) + ([] if tbv_nm else ["ptbv"])
        # 两条腿都不能用时留一条占位并打红旗，不交出空的综合价
        _all_nm = not blend_methods
        if _all_nm:
            blend_methods = ["pe"]
        _vals = {"pe": pe_ps, "ptbv": ptbv_ps}
        _wsum = sum(BLEND_W[m] for m in blend_methods)
        blend = (sum(_vals[m] * BLEND_W[m] for m in blend_methods) / _wsum
                 if _wsum > 0
                 else sum(_vals[m] for m in blend_methods) / len(blend_methods))
        # 方法离散度只对参与综合的腿有意义：PE 腿 n.m. 后只剩单腿，谈不上分歧
        methods = [_vals[m] for m in blend_methods]
        spread = (round(max(methods) / min(methods), 2)
                  if len(methods) > 1 and min(methods) > 0 else None)
        # P/TBV 带检查（standard 的 pe_band_check 同一套逻辑，label 换 P/TBV）：
        # financials 此前无 warnings/diagnostics 通道——TODO 里挂了两轮的项，
        # 带子进来时必须一起开通，否则检查结果没地方去
        ddiag = {}
        warnings = [] if tbv_nm else pe_band_check(
            name, s["ptbv"], facts.get("ptbv_band"), ddiag,
            label="P/TBV", diag_key="ptbv_vs_history",
            hard_cap=8)   # fin 校验层的 ptbv 硬上界是 8，不是 60
        # 目标 PE 的历史带比对：pe_band 对 financials facts 同样生成（fetch_facts
        # 的 PE 带无 mode 门禁），此前却只查了 P/TBV 腿——PE 腿的倍数假设无任何
        # 历史对照。PE 腿 n.m. 时跳过：对已声明不适用的倍数比对只会产出必然的
        # 「从未出现过」黄旗（standard 同规则）
        if not pe_nm:
            warnings += pe_band_check(name, s["pe"], facts.get("pe_band"), ddiag)
        if pe_nm:
            warnings.append(["yellow",
                             f"{name} PE 腿 n.m.（eps1 {eps1:.2f} / nm {s['nm']:.1%}——亏损或"
                             "微利下『盈利×倍数』无定价意义）"
                             + ("" if tbv_nm else "，综合退化为 P/TBV 单腿")])
        if _all_nm:
            warnings.append(["red", f"{name} PE 与 P/TBV 两条腿都不适用，综合价只是 PE 腿占位"
                                    "——该情景没有可用的估值支撑"])
        if spread and spread > 2:
            warnings.append(["yellow", f"方法离散度 {spread}x（>2x）——各法分歧大，"
                                       "综合可信度降低"])
        out["scenarios"][name] = dict(
            assumptions=s, rev1=round(rev1), ni1=round(ni1), eps1=round(eps1, 2),
            pe_target=round(pe_ps, 1), ptbv_ps=None if tbv_nm else round(ptbv_ps, 1),
            rote1=None if tbv_nm else round(rote1, 4),
            justified_ptbv=None if tbv_nm else round(justified, 2),
            justified_ps=None if tbv_nm else round(tbv_ps * justified, 1),
            blend=round(blend, 1), upside=round(blend / cfg["price"] - 1, 4),
            # eps1<=0 时 fwd_pe 是负数假读数（nm=0 更会直接除零），与 standard 同法置 None
            fwd_pe=round(cfg["price"] / eps1, 1) if eps1 > 0 else None,
            # blend 由哪几条腿构成——build_report 的综合公式必须与引擎同构，
            # 否则 verify_report 的交叉核对会在 PE 腿 n.m. 时假 FAIL
            blend_methods=blend_methods,
            method_spread=spread,
            diagnostics=ddiag, warnings=warnings,
        )

    # ---- 基线护栏（2026-09-06，镜像 standard）：fin 分支此前在**每一条** base 级
    # 护栏之前就 return——而银行/券商/fintech 恰是 10-Q 滞后的重灾区（业绩先走
    # 8-K、10-Q 晚 2-6 周，本文件 PENDING_10Q 注释自己就这么说），却唯独它没有
    # 时效检查；base 锚检查同样缺席（SOFI 实测零警告发货）。----
    # base 锚检查：综合与市价偏离 >35% 本身不是错（估值可以偏离市价），
    # 但必须显式看到并辩护，而不是三档整队随 base 静默平移
    _dev = out["scenarios"]["base"]["blend"] / cfg["price"] - 1
    if abs(_dev) > 0.35:
        out["scenarios"]["base"]["warnings"].append(
            ["yellow", f"base 综合较现价偏离 {_dev:+.0%}（>±35%）——请核对 base 假设"
                       "或在注记中显式说明为何与市场定价分歧"])
    out["warnings_global"] += inverted_blends(out["scenarios"])
    if tbv_nm:
        out["warnings_global"].append(
            ["yellow", f"每股有形账面值 {tbv_ps:.2f}（权益减商誉、无形资产、优先股后 {tbv:,}M）为负或不到股价的 "
                       "1/25，『账面值 × 倍数』没有意义：P/TBV 腿退出综合，只看 PE 腿"])
    if pref_div > 0.01 * abs(cfg["adj_ni"]) and not pref_eq:
        out["warnings_global"].append(
            ["yellow", f"净利里有 {pref_div:,.0f}M 不归普通股，但 XBRL 没单独标优先股金额：有形账面值可能没扣优先股，"
                       "P/TBV 法会偏高，请对照资产负债表"])
    if pref_eq > 0.01 * eq_val and not pref_div:
        out["warnings_global"].append(
            ["yellow", f"权益里有 {pref_eq / 1e6:,.0f}M 优先股，但 XBRL 里取不到优先股股息：每股盈利没有扣，"
                       "PE 法会偏高，请对照利润表的「归普通股股东净利」"])
    if tbv_shares_basis != "instant":
        _last = max(facts.get("shares_outstanding_instant") or {}, default=None)
        out["warnings_global"].append(
            ["yellow", "每股有形账面值的分母退回加权稀释股数："
                       + (f"XBRL 时点流通股停在 {_last} 或为 0" if _last else "XBRL 没有时点流通股")
                       + "。刚增发过的公司每股值会偏高"])
    # 时效护栏：fin cfg 没有 net_cash 假设——vintage_warnings 内部把资产负债表
    # 锚退到 TBV 口径（见该函数注释），时点混用逻辑与 standard 同构。
    # 数据事实与情景无关，进全局通道（0015）
    out["warnings_global"] += vintage_warnings(
        cfg, VINTAGE, facts.get("dividends_quarterly"))
    # 股数口径失配（0018，与 standard 同一条黄旗）：ADR 标定回退 1.0 的留痕
    if cfg.get("share_count_mismatch"):
        out["warnings_global"].append(
            ["yellow", f"市值隐含股数与 XBRL 稀释股数差 {cfg['share_count_mismatch']:.1%}"
                       "——两侧口径不一致（yfinance 市值 vs XBRL 加权稀释股数），"
                       "net_cash/每股值按 XBRL 股数口径"])
    # 年报封面比例与 XBRL 股数的口径断层（服务层 _adr_cover_check 写的说明，同一条黄旗）
    if cfg.get("share_basis_note"):
        out["warnings_global"].append(["yellow", cfg["share_basis_note"]])

    # 敏感性：base 口径 justified P/TBV 每股价值 = f(WACC, 永续g)
    s = cfg["scenarios"]["base"]
    rote_b = out["scenarios"]["base"]["rote1"]
    sens = {}
    for w in () if tbv_nm else (s["wacc"] - 0.01, s["wacc"] - 0.005, s["wacc"],
                                s["wacc"] + 0.005, s["wacc"] + 0.01):
        row = {}
        for g in (s["tg"] - 0.01, s["tg"] - 0.005, s["tg"], s["tg"] + 0.005, s["tg"] + 0.01):
            row[round(g, 4)] = round(tbv_ps * (rote_b - g) / (round(w, 4) - g), 1)
        sens[round(w, 4)] = row
    out["sensitivity"] = sens

    a_keys, a_rev = tail(facts["revenue_annual"], 8)
    hist_a = dict(labels=a_keys, rev=[round(v / 1e6) for v in a_rev])
    for m, key in (("op", "pretax_income_annual"), ("ni", "net_income_annual")):
        hist_a[m] = in_musd(facts[key], a_keys)
    hist_a["eps"] = [facts["eps_diluted_annual"].get(k) for k in a_keys]
    q_keys, q_rev = tail(facts["revenue_quarterly"], 8)
    hist_q = dict(labels=q_keys, rev=[round(v / 1e6) for v in q_rev])
    for m, key in (("op", "pretax_income_quarterly"), ("ni", "net_income_quarterly")):
        hist_q[m] = in_musd(facts[key], q_keys)
    out["history"] = dict(annual=hist_a, quarterly=hist_q)

    json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"===== {cfg['ticker']} @ ${cfg['price']} (financials) =====")
    print(f"TTM: rev {ttm_m['revenue']:,} pretax {ttm_m['pretax_income']:,} "
          f"adjNI {cfg['adj_ni']:,} adjEPS {out['adj_eps']} | TBV {tbv:,} "
          f"(${out['meta']['tbv_ps']}/股, ROTE "
          + ("n.m." if out["rote_ttm"] is None else f"{out['rote_ttm']:.1%}") + ")")
    for lv, msg in out["warnings_global"]:
        print(f"全局  {'⛔' if lv == 'red' else '⚠️'} {msg}")
    for n, v in out["scenarios"].items():
        # 被守卫剔出综合的 PE 腿打 x（与 standard stdout 同一约定）：数字照显示，
        # 只标出它没参与综合
        print(f"{n:5s}| EPS1 {v['eps1']:7.2f} | PE法 {v['pe_target']:8.1f}"
              f"{' ' if 'pe' in v['blend_methods'] else 'x'}| "
              + ("P/TBV法     n.m. | " if v["ptbv_ps"] is None else
                 f"P/TBV法 {v['ptbv_ps']:8.1f} (justified {v['justified_ptbv']:.2f}x) | ")
              + f"综合 {v['blend']:8.1f} | {v['upside']:+.1%}")
        for lv, msg in v["warnings"]:
            print(f"      {'⛔' if lv == 'red' else '⚠️'} {msg}")
    sys.exit(0)

# ================= standard：PE + DCF + SOTP =================
ttm_m = {k: round(ttm[k]["value"] / 1e6) for k in ("revenue", "op_income", "net_income", "cfo", "capex")}
ttm_m["fcf"] = ttm_m["cfo"] - ttm_m["capex"]
ttm_m["revenue"] = round(rev0)   # 覆盖生效时 Excel 公式区与引擎共用同一基准

# P/FCF 红旗的分母：override 场景下 XBRL 的 fcf 绝对值是多年前的，直接除会对增长了
# 2-3 倍的公司产生每次必现的假红旗（还会因 reds 不清空而永久阻断连续性锚持久化）——
# 用"陈旧 FCF 利润率 × 当前营收基准"换算到同一量级
fcf_base = (ttm_m["fcf"] / rev0_reported * rev0) if rev0_reported else ttm_m["fcf"]

# v2（semantics_version=2, 2026-07-22）：主分部利润占比 >= 0.85 时 SOTP 与 PE 法
# 实为同一笔盈利乘两次倍数（无分部折价可解锁），退化为参考项不入综合——
# 综合 = PE 法与 DCF 各 50%。占比 < 0.85 时维持三法均值。
SOTP_SEG1_CAP = 0.85
sotp_in_blend = cfg["seg1_share"] < SOTP_SEG1_CAP
# 无形资产摊销 TTM（0030）：SOTP 摊销加回诊断的输入；老 facts.json 没有该序列 → None
_AMORT, _AMORT_NOTE = amort_ttm_musd(facts)
# 战略持股（0033）：只进 DCF 与 SOTP 两条腿的股权价值。没申报时 _HOLD=0.0，下面
# 每一处都是「+ 0.0」，老 config 重放逐位不变。DCF 的护栏（n.m. 闸、P/FCF、终值占比）
# 一律按**不含持股**的经营价值判：持股不产生 FCF，不能把一条本该退出综合的腿抬回来
if cfg.get("strategic_holdings"):
    _HOLD_CAP, _HOLD_PARTS = holdings_xbrl_cap(facts)
    # 期后事件里已确认从 net_cash 扣掉的流出（只认 reflected_in_net_cash=true 的负
    # net_cash_impact_musd）——期后追加投资只能在这个额度内加回持股
    _PPCE_OUT = -sum(e["net_cash_impact_musd"]
                     for e in cfg.get("post_period_capital_events") or []
                     if isinstance(e, dict) and e.get("reflected_in_net_cash") is True
                     and _isnum(e.get("net_cash_impact_musd")) and e["net_cash_impact_musd"] < 0)
    _HOLD, _HOLD_D, _HOLD_W = strategic_holdings_value(
        cfg["strategic_holdings"], _HOLD_CAP, cfg["shares"], _HOLD_PARTS,
        ppce_out=_PPCE_OUT,
        evidence=None if FILING_TEXTS is None else [
            holdings_evidence.check_holding(it if isinstance(it, dict) else {}, facts,
                                            HOLD_CAP_KEYS, FILING_TEXTS,
                                            facts.get("fx_to_usd") or 1.0)
            for it in cfg["strategic_holdings"]])
    if FILING_TEXTS_GIVEN and FILING_TEXTS is None:
        _HOLD_W.append(["yellow", "财报全文读不出来，战略持股金额本次没有核对出处"])
else:
    _HOLD, _HOLD_D, _HOLD_W = 0.0, None, []
_hold_ps = _HOLD / cfg["shares"]
# 天生薄利的公司用自己的历史定界线（没有就是 None，照 2% 判）
_hist_fcf = hist_fcf_margins(facts)
_fy_last = max(facts.get("revenue_annual") or {}, default="")
_opm_floor = steady_thin_margin(hist_op_margins(facts), _fy_last)
_fcf_floor = steady_thin_margin(_hist_fcf, _fy_last)
# 优先股股息：每股盈利是归普通股的，历史 PE 带也是（ORCL 2026 年发了优先股）
_pref_div = (facts.get("preferred_dividends_ttm") or 0) / 1e6
# 覆盖营收基准时经营现金流也按同一比例换算（和 fcf_base 一样），否则备用倍数的分子分母差一截
_cfo_base = (ttm_m["cfo"] / rev0_reported * rev0) if rev0_reported else ttm_m["cfo"]

out = dict(
    ticker=cfg["ticker"], name=cfg["name"], date=cfg["date"], mode="standard",
    # 语义版本属于引擎实现而非 config 声明：本引擎无条件执行 v2 计算（SOTP 降级/
    # 诊断），重放 v1 老 config 时若透传声明值会得到"标 v1 却是两法综合"的自相矛盾
    # 输出，compare.py 的 1==1 还会静默掉它本该拦的口径跳变告警。
    # v3（2026-08-14）：判断层 PE 锚（历史 NTM 带子窗 P50）纳入语义——锚改变 base
    # PE 的产生方式与目标价水平，锚前(≤v2)/锚后(v3) 样本不可直接对比或混聚。
    # v4（2026-09-06）：服务器前置注入十年 FCF 锚表、OI&E 组件+税前−营业利润残差行、
    # 期后 filing 索引——终值 margins 与 other_income 的锚来源改变，隔离理由同 v3
    # v5（2026-12-26）：天生薄利的公司不再按 2% 一刀切剔腿；SOTP 腿算出负数时退出综合；
    # 每股盈利扣优先股股息
    semantics_version=5,
    config_semantics_version=cfg.get("semantics_version", 1),
    # 只记录可能参与综合的腿：SOTP 降级为参考项时 W_SOTP 惰性——记进去会让
    # compare/trend 把两次数值完全相同的运行当成口径不同
    blend_weights={m: BLEND_W[m]
                   for m in (("pe", "dcf") + (("sotp",) if sotp_in_blend else ()))},
    meta=dict(price=cfg["price"], mcap=cfg["mcap"], shares=cfg["shares"],
              fwd_shares=cfg["fwd_shares"], net_cash=cfg["net_cash"], fwd_label=cfg["fwd_label"],
              seg1=cfg["seg1"], seg2=cfg["seg2"], seg1_share=cfg["seg1_share"],
              sotp_in_blend=sotp_in_blend,
              adr_multiple=cfg.get("adr_multiple", 1.0), currency=cfg.get("currency", "USD"),
              vintage=VINTAGE, data_latest=facts.get("data_latest"),
              # 哪家模型给的假设：换模型的差别不能读成基本面变化（compare / trend 用）
              judge=cfg.get("judge"),
              # PE 腿参与综合的营业利润率下限：工作簿的综合价公式用同一个数
              preferred_dividends=round(_pref_div, 6),
              pe_opm_floor=round(PE_OPM_FLOOR if _opm_floor is None else _opm_floor, 5)),
    ttm=ttm_m, adj_ni=cfg["adj_ni"], adj_eps=round((cfg["adj_ni"] - _pref_div) / cfg["shares"], 2),
    # 未取整的营收基准（$M）。Excel 的公式从它起算：用取整到百万的 ttm.revenue 的话，股价高、营收小
    # 的公司（几百美元 / 一两亿营收）每股差出容差，任务在最后的复核一步失败
    rev0_musd=rev0,
    notes=cfg["notes"], rationale=cfg["rationale"],
    net_cash_note=cfg["net_cash_note"], adj_note=cfg["adj_note"],
    # other_income_note（0015）：校验层硬要求的推导口径此前在这里被丢弃，报告只能
    # 拍一句通用话。.get 兜底空串：8/31 之前的老 config 重放没有该字段，不该崩
    other_income=cfg["other_income"], other_income_note=cfg.get("other_income_note", ""),
    rev0_note=rev0_note, scenarios={}, manifest=manifest,
    # 情景无关的警告（时效/期后事件/带滞后——数据事实而非情景假设）此前全部挂在
    # base 下，bear/bull 的 warnings 读起来"干净"（0015）。挂全局通道，报告的红旗区
    # 单列「全局」块；vintages/服务层的 red 统计两个通道都要看
    warnings_global=[],
)

_dcf_nm = {}        # 哪些情景的 DCF 腿没有现金流锚（已剔出综合），值是原因
_eps1_raw = {}      # 未取整的前瞻 EPS；out 里的 eps1 只有两位小数，不能再拿去乘倍数
for name, s in cfg["scenarios"].items():
    rev1 = rev0 * (1 + s["g"])
    op1 = rev1 * s["opm"]
    ni1 = (op1 + cfg["other_income"]) * (1 - s["tax"])
    eps1 = _eps1_raw[name] = (ni1 - _pref_div) / cfg["fwd_shares"]
    pe_target = eps1 * s["pe"]
    # dcf_ps / dcf_eq 是**经营**口径（不含战略持股），只喂护栏；进综合与报告的是
    # dcf_leg = 经营 + 持股（0033）
    dcf_ps, dcf_eq, ddiag = dcf(rev0, s["g0"], s["gN"], s["margins"], s["wacc"], s["tg"],
                                cfg["net_cash"], cfg["shares"])
    dcf_leg = dcf_ps + _hold_ps
    sotp_eq = (op1 * cfg["seg1_share"] * s["m1"]
               + op1 * (1 - cfg["seg1_share"]) * s["m2"] + cfg["net_cash"] + _HOLD)
    sotp_ps = sotp_eq / cfg["shares"]
    # 近零利润守卫：eps1<=0 或情景 opm<2% 时 PE 腿病态——盈利不是市场给这类票
    # 定价的基础，「近零盈利 × 正常倍数 ≈ 0」不是估值是除法事故（COIN 实测
    # g 全负 + opm≈0，PE 腿把 blend 拖出 60% 全距）。PE 腿标 n.m. 退出综合，
    # 综合退化为 DCF(+SOTP)；有 ps_band 时在红旗区给 P/S 参考价（不入综合）。
    # pe_target 仍照算并展示——退出综合 ≠ 隐藏。
    pe_nm = eps1 <= 0 or s["opm"] < out["meta"]["pe_opm_floor"]
    # SOTP 腿同理：EV/EBIT 对负 EBIT 不成立。此前只守 PE 腿，未盈利标的（RKLB 型
    # 结构性营业亏损）的 sotp_eq = 负 EBIT×倍数 + 净现金 会照旧进综合——校验层要求
    # 亏损情景写 m1=m2=0，那样 sotp_ps 退化成"每股净现金"，一个纯现金数字冒充估值腿
    # 混进综合，同样不是估值。
    sotp_nm = op1 <= 0
    # 营业利润为正、但净负债超过企业价值时 SOTP 也会算出负数（CHTR 的 bear 是 −178）。和 DCF 腿
    # 一样按不含持股的经营价值判。单独一个变量：下面两条腿倍数的对照照常要跑
    sotp_neg = not sotp_nm and sotp_eq - _HOLD <= 0
    # DCF 腿同理（0023）：此前 "dcf" 在下面这行里硬编码恒在，是三条腿里唯一
    # 没有 n.m. 通道的。判据见 dcf_nm_check——只用 reported TTM FCF 一类不可被
    # 假设层反向调节的量。
    dcf_nm, dcf_nm_reason = dcf_nm_check(ddiag, dcf_ps, fcf_base, rev0, _fcf_floor)
    blend_methods = ((["pe"] if not pe_nm else [])
                     + ([] if dcf_nm else ["dcf"])
                     + (["sotp"] if sotp_in_blend and not (sotp_nm or sotp_neg) else []))
    _vals = {"pe": pe_target, "dcf": dcf_leg, "sotp": sotp_ps}
    # 三条腿全 n.m. 时不能交出空综合：退回 DCF 单腿并在下面打 red。让"无腿可用"
    # 显式失败一次，好过静默 None 流进 Excel 公式与 compare/trend
    _all_nm = not blend_methods
    if _all_nm:
        blend_methods = ["dcf"]
    blend, spread, blend_range = blend_legs(_vals, blend_methods, BLEND_W)
    methods = [_vals[m] for m in blend_methods]

    # ---- v2 经济合理性诊断（red=假设可修复，服务层可据此打回判断层一次；
    #      yellow=呈现层警示。全部随报告红旗区展示，不静默）----
    # DCF 三道巡航护栏抽成 dcf_diag_warnings（0009）：TV 占比对 pre-FCF 发行人
    # 降级 yellow、pv_explicit<=0 的 None 逃逸补检、OCF 兜底措辞如实反映闸门
    warnings = dcf_diag_warnings(ddiag, dcf_eq, fcf_base, rev0, _cfo_base, _fcf_floor)
    warnings += growth_base_rate_warnings(name, rev0, ddiag.pop("yrN_rev_multiple_exact"))
    if cfg["adj_ni"] > 0:
        p_ni = blend * cfg["shares"] / cfg["adj_ni"]
        ddiag["blend_p_adjni"] = round(p_ni, 1)
        if not 6 <= p_ni <= 60:
            warnings.append(["yellow", f"综合目标价隐含 P/调整后净利 {p_ni:.1f}x（界外 [6,60]）"])
    if spread and spread > 2:
        # 区间随文案给出（0023）：此前这条黄旗的唯一后果就是它自己，点估计照发。
        warnings.append(["yellow", f"方法离散度 {spread}x（>2x）——各法分歧大，综合可信度降低；"
                                   f"参与综合的腿落在 {blend_range[0]:.1f}~{blend_range[1]:.1f}，"
                                   "综合值请按区间读，不要当点估计"])
    if dcf_nm:
        _dcf_nm[name] = dcf_nm_reason
        warnings.append(["yellow",
                         f"{name} DCF 腿 n.m.（{dcf_nm_reason}）——现金流锚缺失时"
                         "十年 FCFF 的每一分钱都来自 margins 路径与终值假设，已剔出综合；"
                         "综合仅取 " + "+".join(m.upper() for m in blend_methods)
                         + f"（DCF 每股 {dcf_leg:.1f} 仍在报告 DCF 页备查）"])
    if _all_nm:
        warnings.append(["red", f"{name} 三条腿全部 n.m.（PE/SOTP 已剔、DCF 亦无现金流锚），"
                                "综合退回 DCF 单腿仅为占位——该情景没有可用的估值支撑，"
                                "请复核假设或声明该标的不适用本框架"])
    if dcf_ps <= 0 and "dcf" in blend_methods:
        # margins 全程深负 + 净现金为负时 DCF 腿可以合法算出 <=0——PE 腿又被守卫
        # 退出时，负数会独腿成为"综合目标价"无声进产线。red：打回判断层复审
        warnings.append(["red", f"DCF 每股价值 {dcf_ps:.1f} <= 0（FCF 路径全程亏损或"
                                "净现金深负）——综合失去有效支撑腿，请修正 margins 路径"
                                "或声明永久受损"])
    if pe_nm:
        # P/S 参考价（ps_reference，0009）：thin_coverage 薄带只注明覆盖不足不给数
        _ps_ref = ps_reference(facts.get("ps_band"), rev1, cfg["fwd_shares"],
                               name, ddiag)
        warnings.append(["yellow",
                         f"{name} PE 腿 n.m.（eps1 {eps1:.2f} / opm {s['opm']:.1%}——近零或"
                         "负利润下『盈利×倍数』无定价意义），综合退化为 "
                         + "+".join(m.upper() for m in blend_methods) + _ps_ref])
    if sotp_in_blend and sotp_nm:
        warnings.append(["yellow",
                         f"{name} SOTP 腿 n.m.（{cfg['fwd_label']} 营业利润 {op1:,.0f}M <= 0——"
                         "EV/EBIT 对负 EBIT 不适用），已剔出综合；综合仅取 "
                         + "+".join(m.upper() for m in blend_methods)])
    if sotp_in_blend and sotp_neg:
        warnings.append(["yellow",
                         f"{name} SOTP 腿 n.m.（每股 {sotp_ps - _hold_ps:.1f}：净负债超过分部加总的企业价值），"
                         "已剔出综合；综合仅取 " + "+".join(m.upper() for m in blend_methods)])
    # 目标 PE 为 0（校验层对亏损情景的约定值）或 PE 腿已 n.m. 时不做历史带比对：
    # 它比的是"目标倍数在自身历史分布里的位置"，对一个已声明不适用的倍数比对，
    # 只会产出必然的「该票历史上从未出现过」黄旗
    if not pe_nm:
        warnings += pe_band_check(name, s["pe"], facts.get("pe_band"), ddiag)
    # PE 腿 vs SOTP 腿的倍数自洽（0023）。降级为参考项的 SOTP 也照查——它不进
    # 综合不代表 m1/m2 可以随便填，报告 SOTP 页仍然按它出数
    if not pe_nm and not sotp_nm:
        # 摊销加回诊断（0030）：无论是否越阈值都落盘，跨标的统计才有全样本
        _ab = sotp_addback_diag(pe_target, cfg["fwd_shares"], cfg["net_cash"], op1,
                                cfg["seg1_share"], s["m1"], s["m2"], _AMORT)
        if _ab:
            _ab["amort_note"] = _AMORT_NOTE
            ddiag["sotp_addback"] = _ab
        _xc = leg_multiple_crosscheck(pe_target, cfg["fwd_shares"], cfg["net_cash"],
                                      op1, cfg["seg1_share"], s["m1"], s["m2"],
                                      addback=_ab)
        if _xc:
            ddiag["ev_ebit_pe"] = round(
                (pe_target * cfg["fwd_shares"] - cfg["net_cash"]) / op1, 1)
            ddiag["ev_ebit_sotp"] = round(
                cfg["seg1_share"] * s["m1"] + (1 - cfg["seg1_share"]) * s["m2"], 1)
        warnings += _xc
    if _HOLD:
        # PE 腿不含持股（0033）：给一个「PE 腿 + 每股持股」的参考数，不进综合
        ddiag["pe_plus_holdings"] = round(pe_target + _hold_ps, 1)

    out["scenarios"][name] = dict(
        assumptions=s, rev1=round(rev1), op1=round(op1), ni1=round(ni1),
        eps1=round(eps1, 2), pe_target=round(pe_target, 1),
        dcf_ps=round(dcf_leg, 1), sotp_ps=round(sotp_ps, 1),
        # 有持股时并列经营口径，报告/compare 能把两部分分开读
        **({"dcf_ps_operating": round(dcf_ps, 1)} if _HOLD else {}),
        blend=round(blend, 1), upside=round(blend / cfg["price"] - 1, 4),
        # eps1<=0 时 fwd_pe 是负数假读数，置 None（报告/归档按缺失处理）
        fwd_pe=round(cfg["price"] / eps1, 1) if eps1 > 0 else None,
        # blend 由哪几条腿构成——build_report 的综合公式必须与引擎同构，
        # 否则 verify_report 的交叉核对会在 PE 腿 n.m. 时假 FAIL
        blend_methods=blend_methods,
        # 参与综合的腿的 [min,max]（0023）：离散度大时点估计不该被当精度读
        blend_range=blend_range,
        method_spread=spread, diagnostics=ddiag, warnings=warnings,
    )

# base 锚检查：综合与市价偏离 >35% 本身不是错（估值可以偏离市价），
# 但必须显式看到并辩护，而不是三档整队随 base 静默平移
_dev = out["scenarios"]["base"]["blend"] / cfg["price"] - 1
if abs(_dev) > 0.35:
    out["scenarios"]["base"]["warnings"].append(
        ["yellow", f"base 综合较现价偏离 {_dev:+.0%}（>±35%）——请核对 base 假设"
                   "或在注记中显式说明为何与市场定价分歧"])

out["warnings_global"] += inverted_blends(out["scenarios"])
# 时效/期后事件/时点一致性是数据事实，与哪个情景无关——进全局通道（0015）
out["warnings_global"] += vintage_warnings(
    cfg, VINTAGE, facts.get("dividends_quarterly"))
# 股数口径失配（0018）：服务层 ADR 标定判定「非整数/半数比例=口径噪声」回退 1.0
# 时留下的失配比例——市值与每股值两侧的分母不一致必须可见，数据事实进全局通道
if cfg.get("share_count_mismatch"):
    out["warnings_global"].append(
        ["yellow", f"市值隐含股数与 XBRL 稀释股数差 {cfg['share_count_mismatch']:.1%}"
                   "——两侧口径不一致（yfinance 市值 vs XBRL 加权稀释股数），"
                   "net_cash/每股值按 XBRL 股数口径"])
# 年报封面比例与 XBRL 股数的口径断层（服务层 _adr_cover_check）：XBRL 股数与封面差整数倍
# （拆股/送股在 XBRL 期后）或 XBRL 股数陈旧，shares 已按市值口径折——同样必须可见
if cfg.get("share_basis_note"):
    out["warnings_global"].append(["yellow", cfg["share_basis_note"]])
out["warnings_global"] += seg_share_crosscheck(
    cfg.get("seg1_share"), cfg.get("segment_revenue_share"),
    cfg.get("segment_count"), sotp_in_blend)
_OI = (facts, cfg["other_income"], out["scenarios"]["base"]["eps1"], cfg["fwd_shares"])
out["scenarios"]["base"]["warnings"] += other_income_warnings(*_OI)
# FCF 口径对照（0024）：走全局通道——它说的是那张历史年度表本身的口径，与情景
# 假设无关。diag 无条件落盘，"跑过且没找到融资租赁"与"没跑"要能区分。
_fcfw, _fcfd = fcf_caliber_warnings(facts)
out["warnings_global"] += _fcfw
out["fcf_caliber"] = _fcfd
_flw, _fld = finance_lease_check(
    facts, cfg["shares"], cfg["mcap"], cfg.get("finance_lease_in_net_cash"),
    out["scenarios"]["base"]["blend_methods"], BLEND_W)
out["warnings_global"] += _flw
out["finance_lease"] = _fld
out["warnings_global"] += net_cash_scale_check(cfg["net_cash"], facts) \
    or net_cash_ceiling_check(cfg["net_cash"], facts, cfg.get("post_period_capital_events"))
# 会计估计变更的申报 vs 原文证据（0025）：走全局通道——与情景假设无关
out["warnings_global"] += estimate_change_evidence(
    SECTIONS_RAW, bool(cfg.get("accounting_estimate_changes")))
# 战略持股（0033）：明细进 meta（报告/compare/vintages 读它），核对结论进全局通道
if _HOLD_D:
    out["meta"]["strategic_holdings"] = _HOLD_D
out["warnings_global"] += _HOLD_W

# ---- DCF 终值护栏（2026-08-31）：终值那一个数字撑起 DCF 的大头，却是整份
# 假设里最不受约束的——原有三道护栏（第10年营收 >8x / 终值占比 >75% /
# P/FCF 界外）都管不到它。AMZN 实测 base 终值 9% 高于历史八年峰值 7.7%、
# 终值占 EV 74%（差 1pp 没触发红旗），三档全部一声不吭。
out["scenarios"]["base"]["warnings"] += terminal_margin_warnings(_hist_fcf, cfg["scenarios"])
_bcfg, _bout = cfg["scenarios"]["base"], out["scenarios"]["base"]
# 股本基必须与被包夹的 base dcf_ps 一致（cfg["shares"]，同其余全部 dcf() 调用）：
# 此前误传 fwd_shares，lo/base/hi 三元组混两个股本基——+4.9% 增发实测把
# "36/43/50（±16%）"印成"34/43/48（±20%）"，敏感性被增发/回购幅度污染
out["scenarios"]["base"]["warnings"] += terminal_sensitivity(
    lambda m: dcf(rev0, _bcfg["g0"], _bcfg["gN"], m, _bcfg["wacc"], _bcfg["tg"],
                  cfg["net_cash"], cfg["shares"])[0] + _hold_ps,
    (_bout.get("diagnostics") or {}).get("tv_pv_share"),
    _bcfg["margins"], _bout.get("dcf_ps"))

# ---- 价值交易区间：历史已实现 NTM PE 分位 × base 前瞻 EPS ----
# 与三情景互为对照：情景是「基本面情景各自的公允价」（bear=EPS↓×PE↓ 双压），
# 这行回答「按该票自己的历史倍数分布，base 盈利下会交易在哪个区间」——
# 参考表用手拍带子回答的问题，这里用分位数回答。锚窗优先近 3 年子窗
# （pe_band.recent，避开 2021 regime），回退全窗；facts.json round-trip 后
# recent.pctiles 的键是字符串（与 pctiles 同，见 _pctile_rank 注）。
_band = facts.get("pe_band") or {}
_rc = _band.get("recent") or {}
_use = _rc.get("pctiles") or _band.get("pctiles") or {}
_e1 = out["scenarios"]["base"]["eps1"]         # 展示用
_e1x = _eps1_raw["base"]                      # 计算用，和 Excel 的活公式同一个数
# base PE 腿 n.m.（eps1<=0 或 opm<2%，与情景守卫同判据）时整块跳过：PE 分位 ×
# 近零/负 EPS 渲染出的"交易区间"是除法事故不是估值（opm 校验只保证 op1>0，
# other_income 无下界，op1+other_income 可以为负）。显式说原因，不静默。
_base_pe_nm = "pe" not in out["scenarios"]["base"]["blend_methods"]
if _base_pe_nm and _use:
    out["scenarios"]["base"]["warnings"].append(
        ["yellow", f"base PE 腿 n.m.（前瞻 EPS {_e1:.2f}）——交易区间（历史 PE 分位 × "
                   "base EPS）无意义，本次不出该块；参考红旗区的 P/S 参考价"])
if _band.get("thin_coverage") and _use:
    out["scenarios"]["base"]["warnings"].append(
        ["yellow", f"历史 PE 带覆盖不足（{_band.get('days')} 天）——交易区间不出"])
if (not _base_pe_nm and not _band.get("thin_coverage")
        and all(q in _use for q in ("10", "25", "50", "75", "90"))):
    _tr_pe = {q: round(float(_use[q]), 2) for q in ("10", "25", "50", "75", "90")}
    _sub = bool(_rc.get("pctiles"))
    # 现价隐含的前瞻倍数 = 价 ÷ base NTM EPS。它与本带子**同一个分母概念**
    # （都是"价 ÷ 未来 12 个月盈利"），因此可以直接比分位，不像 trailing 那样差着
    # 一个增长率。这个数引擎本来就算了（scenarios.base.fwd_pe），此前从未与带子
    # 连起来——于是"市场当前付多少倍"和"目标假设多少倍"各说各话，读者看不到
    # 目标价里有多少是倍数回归。唯一的口径差：带子分母是已实现 EPS，这里是估计值。
    # 建模 NTM EPS ÷ GAAP TTM EPS —— trailing→NTM 的换算因子（理由见下方 dict 注释）
    _gaap_ttm_eps = (ttm_m["net_income"] / cfg["shares"]) if cfg.get("shares") else None
    _ntm_eps_growth = (round(_e1x / _gaap_ttm_eps - 1, 4)
                       if _gaap_ttm_eps and _gaap_ttm_eps > 0 and _e1 else None)
    _now_pe = out["scenarios"]["base"]["fwd_pe"]
    _tgt_pe = cfg["scenarios"]["base"]["pe"]
    # 带外关系必须与百分位分开表达（PR #5 review）：_pctile_rank 对低于 P10 的值
    # 一律返回 10、高于 P90 一律返回 90（子窗只有 P10~P90 五档）。于是 20.0x 与
    # 25.7x 都会被报成"第 10 百分位"，与同时打出的"跌出下沿 P10"黄旗自相矛盾。
    # 规则：只有落在 [P10, P90] 内才给数值分位，带外只给关系。
    if not _now_pe:
        _now_rank, _now_rel = None, None
    elif _now_pe < _tr_pe["10"]:
        _now_rank, _now_rel = None, "below_p10"
    elif _now_pe > _tr_pe["90"]:
        _now_rank, _now_rel = None, "above_p90"
    else:
        _now_rank, _now_rel = round(_pctile_rank(_use, _now_pe), 1), "in_band"
    # 带内位置的可读文案，四个消费面共用一句，避免各写各的
    _now_pos = ({"below_p10": f"低于带子下沿 P10（{_tr_pe['10']:.1f}x）",
                 "above_p90": f"高于带子上沿 P90（{_tr_pe['90']:.1f}x）"}.get(_now_rel)
                or (f"带内第 {_now_rank:.0f} 百分位" if _now_rank is not None else None))
    out["trading_range"] = dict(
        basis=_band.get("basis"),
        window=(f"近{_rc['years']}年" if _sub else f"近{_band.get('years')}年"),
        days=(_rc.get("days") if _sub else _band.get("days")),
        # 窗口真实起止 + 滞后：ntm 口径结构性缺最近约一年，"近3年"不是区间跨度也
        # 不是"到今天为止的3年"——不报出来会被两头误读
        span=((_rc.get("span") if _sub else None) or _band.get("span")),
        eps_window=cfg["fwd_label"],
        eps1_base=_e1, pe=_tr_pe,
        # 不能用两位小数的 _e1：TSLA 的 P50 是 255 倍，半分钱就是 1.28 美元，超过复核的 0.5 美元容差，
        # 约六成的假设会让任务在最后一步失败。10 美元以下的票留两位小数
        px={q: round(v * _e1x, 1 if cfg["price"] >= 10 else 2) for q, v in _tr_pe.items()},
        full_window_p50=(round(float(_band["pctiles"]["50"]), 2)
                         if _band.get("pctiles") else None),
        fwd_pe_now=_now_pe, fwd_pe_now_pctile=_now_rank,
        fwd_pe_now_vs_band=_now_rel, fwd_pe_now_position=_now_pos,
        # px50/价 − 1 = (P50×eps1)/(fwd_pe_now×eps1) − 1 = P50/fwd_pe_now − 1 是恒等式。
        # 但它**不**意味着"与盈利预测无关"（PR #5 review）：fwd_pe_now 本身 = 价÷eps1，
        # eps1 变了中位价与本比值会同步变。它成立的前提是**给定同一个 base EPS**——
        # 此时现价与中位价用的是同一个分母，两者的差距只能是倍数差距，不能由盈利
        # 预测解释。措辞按此口径统一（Excel/stdout/前端/文档同源）。
        mult_reversion_to_p50=(round(_tr_pe["50"] / _now_pe - 1, 4) if _now_pe else None),
        mult_reversion_to_target=(round(_tgt_pe / _now_pe - 1, 4) if _now_pe else None),
        target_pe=_tgt_pe,
        drift=_band.get("drift"), trailing_nolag=_band.get("trailing_nolag"),
        # trailing → NTM 的换算因子必须是 **EPS 增速**，不是营收增速（PR #5 review）：
        #   trailing_PE = 价÷TTM_EPS，NTM_PE = 价÷NTM_EPS
        #   ⇒ NTM_PE = trailing_PE ÷ (NTM_EPS / TTM_EPS)
        # 此前用 cfg.scenarios.base.g，而 g 在 prompt 里被明确定义为**营收**增速
        # （"g 的定义 = 该窗口营收 ÷ TTM营收 − 1"）。利润率、税率、其他收益、股数
        # 变化都会让 EPS 增速与营收增速显著分叉（利润率扩张 + 回购的票尤其）。
        # 分母取 **GAAP** TTM EPS：带子的分子是价、分母是 NetIncomeLoss 口径的
        # 已实现 EPS，换算因子必须与它同源；用调整后 EPS 会引入第二重口径错配。
        # 拿不到正的 GAAP TTM EPS 时置 None，消费侧据此**不显示**换算值。
        trailing_ntm_eps_growth=_ntm_eps_growth)

    # 现价隐含倍数跌出/冲破带子时留痕：这是"目标 PE 的分位"之外的另一半信息——
    # 目标锚在 P50 不代表便宜，市场当前付的倍数在哪同样是事实。跌出 P10 尤其要说：
    # 此时目标价的涨幅几乎全部押在"倍数回到中枢"，而带子恰好看不见最近一年
    # 究竟发生了什么（滞后 span.lag_days 天）。
    _trw = out["trading_range"]
    # 带滞后是带子自身的数据事实，与情景无关——全局通道（0015）
    out["warnings_global"] += band_lag_warnings(_band, _trw.get("span"), _now_pe)
    if _now_pe and (_now_pe < _tr_pe["10"] or _now_pe > _tr_pe["90"]):
        _side = "跌出下沿 P10" if _now_pe < _tr_pe["10"] else "冲破上沿 P90"
        _sp = _trw.get("span") or {}
        out["scenarios"]["base"]["warnings"].append(["yellow",
            f"现价隐含前瞻倍数 {_now_pe:.1f}x {_side}（带子 P10~P90 = "
            f"{_tr_pe['10']:.1f}~{_tr_pe['90']:.1f}x）——目标 PE {_tgt_pe:g}x 相对现价隐含"
            f"{_trw['mult_reversion_to_target']:+.0%} 的纯倍数变动；"
            f"而带子止于 {_sp.get('end', '?')}（滞后 {_sp.get('lag_days', '?')} 天），"
            "最近一年的倍数不在分布内，请用下方 trailing 对照自行判断 regime 是否已变"])
        # regime 失效红线（0010）：带外 + 带子滞后 >250 天两个条件叠加时（ISRG 实测：
        # fwd_pe_now 36.5 低于 P10、滞后 320 天、mult_reversion 0.687，区间 546~675
        # vs 现价 367 却无任何健康警示），「按历史分位均值回归」这个区间的前提本身
        # 可能已失效——市场可能已给了新 regime 的定价而带子看不见。**只加注不改数**：
        # 数字照出，regime_note 随 trading_range 进报告红线行与 RESULT 载荷
        if (_sp.get("lag_days") or 0) > 250:
            out["trading_range"]["regime_note"] = (
                f"现价隐含倍数 {_now_pe:.1f}x 已{_side}（带外）且带子滞后 "
                f"{_sp['lag_days']} 天——区间的均值回归前提可能已失效，"
                "改看 target_pe 对照与 trailing 分布")
    # 双口径分位（0026）：把 trailing_nolag 从 band_lag_warnings 里的一句话提成
    # 一等公民。**并列不合并** —— 两者差着一个 EPS 增速因子，实测无法用标量折算。
    _trp = trailing_basis_position(_band, cfg["date"])
    if _trp:
        out["trading_range"]["trailing_basis"] = _trp
        out["warnings_global"] += dual_basis_warning(
            _trw.get("fwd_pe_now_position"), (_trw.get("span") or {}).get("lag_days"), _trp)
    # 现价 ÷ 过去 12 个月 EPS 的两个口径（0029）：判断层此前自己除、用的是含一次性的
    # GAAP 口径（IBM 实测 20.5x vs 调整后 25.3x）——引擎算好，与 trailing 带并排
    _trw["trailing_pe_gaap"] = (round(cfg["price"] / _gaap_ttm_eps, 1)
                                if _gaap_ttm_eps and _gaap_ttm_eps > 0 else None)
    _trw["trailing_pe_adj"] = (round(cfg["price"] / out["adj_eps"], 1)
                               if out["adj_eps"] and out["adj_eps"] > 0 else None)
    # 口径冲突表态闸（0029）：两个分位方向相反时，缺 pe_regime 打 red 打回一次
    out["warnings_global"] += regime_conflict_warnings(
        _trw, _trp, cfg.get("pe_regime"), cfg.get("pe_regime_note"),
        cfg["price"], out["adj_eps"], _gaap_ttm_eps)
    if cfg.get("pe_regime"):
        _trw["pe_regime"] = cfg["pe_regime"]
        _trw["pe_regime_note"] = cfg.get("pe_regime_note", "")
    # 营业线口径带读数（0031）：参考、不是锚——不进任何腿、不改任何数
    _opr = op_band_reading(facts.get("op_band"), out["scenarios"]["base"]["op1"],
                           cfg["fwd_shares"], _e1, cfg["price"],
                           (_trw.get("span") or {}).get("lag_days"))
    if _opr:
        _trw["op_band"] = _opr

# Rule of 40 透传（fetch_facts 计算，standard 模式）：营收增速+利润率的标尺，
# 与 pe_band 同属"倍数值不值得给"的判断参照，进报告与 prompt 元数据
if facts.get("rule_of_40"):
    out["rule_of_40"] = facts["rule_of_40"]

# 反向 DCF：base 口径下现价隐含的起始增速
s = cfg["scenarios"]["base"]


def _worth(g0):
    """起始增速为 g0 时的股权价值（$M）。市值里含市场给战略持股的价（0033），所以要加上持股。"""
    return dcf(rev0, g0, s["gN"], s["margins"], s["wacc"], s["tg"],
               cfg["net_cash"], cfg["shares"])[1] + _HOLD


REV_DCF_LO, REV_DCF_HI = -0.20, 0.80
lo, hi = REV_DCF_LO, REV_DCF_HI
# 答案在搜索范围以外时，二分只会停在边上：RKLB 印过「隐含增速 80.0%」，实际约 98%
out["reverse_dcf_bound"] = ("above" if _worth(hi) < cfg["mcap"]
                            else "below" if _worth(lo) > cfg["mcap"] else None)
for _ in range(60):
    mid = (lo + hi) / 2
    if _worth(mid) < cfg["mcap"]:
        lo = mid
    else:
        hi = mid
out["reverse_dcf"] = round(mid, 4)

# 同一个等式换个未知数：增速、利润率给定，解折现率。扣掉净现金和持股，和 _worth 是同一座桥
out["implied_return"] = implied_return_table(
    rev0, cfg["scenarios"], cfg["mcap"] - cfg["net_cash"] - _HOLD)
out["implied_return"]["dcf_nm"] = _dcf_nm      # DCF 腿没有依据时，这张表同样没有

# base 敏感性 WACC × 永续g
sens = {}
for w in (s["wacc"] - 0.01, s["wacc"] - 0.005, s["wacc"], s["wacc"] + 0.005, s["wacc"] + 0.01):
    row = {}
    for g in (s["tg"] - 0.01, s["tg"] - 0.005, s["tg"], s["tg"] + 0.005, s["tg"] + 0.01):
        ps, _, _d = dcf(rev0, s["g0"], s["gN"], s["margins"], round(w, 4), round(g, 4),
                        cfg["net_cash"], cfg["shares"])
        row[round(g, 4)] = round(ps + _hold_ps, 1)
    sens[round(w, 4)] = row
out["sensitivity"] = sens

a_keys, a_rev = tail(facts["revenue_annual"], 8)
hist_a = dict(labels=a_keys, rev=[round(v / 1e6) for v in a_rev])
for m, key in (("op", "op_income_annual"), ("ni", "net_income_annual"),
               ("cfo", "cfo_annual"), ("capex", "capex_annual")):
    hist_a[m] = in_musd(facts.get(key), a_keys)
hist_a["eps"] = [facts["eps_diluted_annual"].get(k) for k in a_keys]

q_keys, q_rev = tail(facts["revenue_quarterly"], 8)
hist_q = dict(labels=q_keys, rev=[round(v / 1e6) for v in q_rev])
for m, key in (("op", "op_income_quarterly"), ("ni", "net_income_quarterly")):
    hist_q[m] = in_musd(facts[key], q_keys)
out["history"] = dict(annual=hist_a, quarterly=hist_q)

json.dump(out, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

print(f"===== {cfg['ticker']} @ ${cfg['price']} (semantics v{out['semantics_version']}) =====")
print(f"TTM: rev {ttm_m['revenue']:,} op {ttm_m['op_income']:,} adjNI {cfg['adj_ni']:,} "
      f"adjEPS {out['adj_eps']} FCF {ttm_m['fcf']:,}")
print(f"反向DCF隐含起始增速: "
      f"{ {'above': '高于 ', 'below': '低于 '}.get(out['reverse_dcf_bound'], '')}{out['reverse_dcf']:.1%}（base 利润率/WACC 条件下）")
if _HOLD_D:
    print(f"战略持股（{_HOLD_D['status']}）: 账面 {_HOLD_D['carrying_musd']:,.0f}M → 计入 "
          f"{_HOLD_D['value_musd']:,.0f}M（每股 {_HOLD_D['per_share']}），只进 DCF 与 SOTP")
if out.get("trading_range"):
    _tr = out["trading_range"]
    _sp = _tr.get("span") or {}
    # 标签写全三件事：①价格对应的是哪 12 个月的盈利 ②倍数取自哪段真实日期、多少天、
    # 滞后多久 ③中位相对现价的涨幅全部来自倍数回归。此前只写"近3年PE带×baseEPS"，
    # "近3年"会被读成区间的时间跨度，而滞后一年这件事完全不可见。
    print(f"价值交易区间 —— 盈利窗口 {_tr.get('eps_window') or '?'}（base EPS {_tr['eps1_base']}）")
    # span 缺失（本次改动之前生成的 facts.json）时整段不出，不打印 "?~?"
    print(f"  倍数取自 {_tr['window']}已实现 NTM PE"
          + (f": {_sp['start']}~{_sp['end']}" if _sp.get("start") else "")
          + f" 共 {_tr['days']} 个交易日"
          + (f"（止于 {_sp['lag_days']} 天前——ntm 口径需要该日之后满 4 个季度已披露，"
             "最近约一年结构性无值）" if _sp.get("lag_days") else ""))
    print(f"  P25~P75 {_tr['px']['25']}~{_tr['px']['75']}  中位 {_tr['px']['50']}"
          f"  宽区间 P10~P90 {_tr['px']['10']}~{_tr['px']['90']}")
    if _tr.get("fwd_pe_now"):
        print(f"  现价隐含前瞻倍数 {_tr['fwd_pe_now']:.1f}x"
              + (f"（{_tr['fwd_pe_now_position']}）" if _tr.get("fwd_pe_now_position") else "")
              + f" vs 目标 {_tr['target_pe']:g}x"
              f"  →  中位涨幅 {_tr['mult_reversion_to_p50']:+.1%} 是**纯倍数差距**"
              "（给定同一个 base EPS 时，现价与中位价用同一分母，两者之差只能是倍数之差；"
              "改 base EPS 会同比例移动中位价，故此非『与盈利预测无关』）")
    _tb = _tr.get("trailing_basis")
    if _tb:
        # 双口径并排打印（0026）：此前 stdout 只有一个分位数字，且它来自滞后一年
        # 的分布。两行放一起，读者第一眼就看到它们不是一回事
        print(f"  双口径分位（不可相减）: ① NTM {_tr.get('fwd_pe_now_position') or 'n/a'}"
              f"（滞后 {(_tr.get('span') or {}).get('lag_days', '?')} 天）"
              f"  ② trailing {_tb['current']:.1f}x {_tb['position']}"
              + (f"（滞后 {_tb['lag_days']} 天）" if _tb.get("lag_days") is not None else ""))
    _ob = _tr.get("op_band")
    if _ob:
        # 营业线口径带（0031）：参考读数，价格与等价 GAAP PE 才可比，倍数本身不可比
        _eq = _ob.get("gaap_pe_equiv") or {}
        print(f"  营业线口径带（参考，不是锚；{_ob['window']} {_ob['days']} 天，滞后 "
              f"{_ob.get('lag_days', '?')} 天"
              + (f"，比 GAAP 带少 {_ob['lag_gain_days']} 天" if _ob.get("lag_gain_days") else "")
              + f"）: 现价 {_ob['now_pe']:.1f}x → {_ob['now_position']}；"
              f"中枢价 {_ob['px']['50']}"
              + (f"（≈ GAAP PE {_eq['50']:.1f}x）" if _eq.get("50") else "")
              + f"  P25~P75 {_ob['px']['25']}~{_ob['px']['75']}")
    _df = _tr.get("drift")
    if _df:
        print(f"  窗口内漂移: 早段 {_df['early']['span']['start']}~{_df['early']['span']['end']} "
              f"P50 {_df['early']['p50']:.1f}x  →  近段 "
              f"{_df['late']['span']['start']}~{_df['late']['span']['end']} "
              f"P50 {_df['late']['p50']:.1f}x  ({_df['delta_pct']:+.1%})")
    _tn = _tr.get("trailing_nolag")
    if _tn:
        # 换算因子 = 建模 NTM EPS ÷ GAAP TTM EPS − 1（**EPS** 增速，不是营收增速）；
        # 拿不到就不显示换算值，宁可只给原始 trailing 数
        _g = _tr.get("trailing_ntm_eps_growth")
        # pctiles 的键经 facts.json 往返后是字符串（pe_band 里建的是 int）——两种都收，
        # 这正是 test_engine_band 记下的那个潜在坑，别在这里踩第二次
        _tnp = {str(k): v for k, v in (_tn.get("pctiles") or {}).items()}
        # NaN 兜底（源头已在 pe_band 剔除 NaN 收盘；这里防旧 facts.json 回放）：
        # NaN 是 truthy，直接 format 会把「最新 nanx」打进 stdout（KO/AAPL 实测形态）
        def _fin(x):
            return x if _isnum(x) and x == x else None
        _tn50 = _fin(_tnp.get("50"))
        _tncur = _fin(_tn.get("current"))
        _eq = _tn50 / (1 + _g) if (_g is not None and _tn50) else None
        print(f"  ⚠ 无滞后对照（trailing 口径，价÷过去12个月，**不可与上面直接相减**）: "
              f"{_tn['span']['start']}~{_tn['span']['end']}"
              + (f" P50 {_tn50:.1f}x，" if _tn50 else " ")
              + (f"最新 {_tncur:.1f}x" if _tncur is not None else "最新值缺失")
              + (f"；按 NTM EPS 增速 {_g:+.0%}（建模 NTM EPS ÷ GAAP TTM EPS）折成 "
                 f"NTM 可比口径约 {_eq:.1f}x" if _eq else "；无 GAAP TTM EPS，不做换算"))
        _gap = _tn.get("gap_since_main_band")
        if _gap:
            print(f"     主带盲区那段 {_gap['span']['start']}~{_gap['span']['end']}"
                  f"（{_gap['days']} 天）trailing P50 {_gap['p50']:.1f}x"
                  + (f" ≈ NTM 可比 {_gap['p50'] / (1 + _g):.1f}x" if _g is not None else ""))
if not sotp_in_blend:
    print(f"SOTP 降级为参考项（主分部利润占比 {cfg['seg1_share']:.0%} >= 85%），综合 = PE/DCF 均值")
for lv, msg in out["warnings_global"]:
    print(f"全局  {'⛔' if lv == 'red' else '⚠️'} {msg}")
for n, v in out["scenarios"].items():
    # 被守卫剔出综合的腿打 x（* 仍表示 seg1_share 降级），避免 stdout 看起来像
    # "三法都进了综合"——数字照显示，只是标出它没参与
    _bm = v["blend_methods"]
    print(f"{n:5s}| EPS1 {v['eps1']:8.2f} | "
          f"PE法 {v['pe_target']:9.1f}{' ' if 'pe' in _bm else 'x'}| "
          f"DCF {v['dcf_ps']:9.1f}{' ' if 'dcf' in _bm else 'x'}| "
          f"SOTP {v['sotp_ps']:9.1f}"
          f"{'*' if not sotp_in_blend else (' ' if 'sotp' in _bm else 'x')}| "
          f"综合 {v['blend']:9.1f} | {v['upside']:+.1%}"
          + (f" | 腿区间 {v['blend_range'][0]:.1f}~{v['blend_range'][1]:.1f}"
             if v.get("blend_range") else ""))
    for lv, msg in v["warnings"]:
        print(f"      {'⛔' if lv == 'red' else '⚠️'} {msg}")
