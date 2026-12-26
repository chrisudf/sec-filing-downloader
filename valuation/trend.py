# -*- coding: utf-8 -*-
"""估值 vintage 趋势视图：把最近 N 个报告期排成一行一期，看估计值怎么被修正。

用法:
  python trend.py TICKER                      # 渲染趋势表
  python trend.py TICKER --scenario bear      # 换情景（默认 base）
  python trend.py TICKER --ingest a.json ...  # 从历史 valuation.json 回填归档
  python trend.py TICKER --include-flagged    # 把带 red 红旗的运行也算进聚合

compare.py 是两期对比，本脚本是 N 期趋势——布局对齐所追踪的那份参考表
（一行一个季度快照，末行最新），但多做一件它做不到的事：**把季度间的变化
拿去和同一报告期内的采样噪声比**，回答"这次变了，是新财报导致的还是判断层抖的"。

显著性怎么判
------------
同一报告期跑 n 次得到 n 个样本，组内标准差 sd 就是判断层噪声的直接估计。
比较相邻两期的均值差时，标准误 SE = sqrt(sd1²/n1 + sd2²/n2)，ratio = |Δ|/SE：

  ratio < 1     变化落在噪声里，不可区分
  1 ≤ ratio < 2 弱信号
  ratio ≥ 2     显著

SE 有下限：同一输入重跑，综合价的变异系数实测 base ≈3.5%、bear ≈12%（NVDA 5 次，见
docs/todo/valuation.md；bull 没测过，按 12% 算）。重跑会参考上一次的假设，样本之间不独立，
组内离散往往只有零点几个百分点，照它算什么变化都「显著」。

n < 2 时无法估计组内噪声，只报变化幅度、不下判断——**这不是统计检验**
（n=3 时任何秩检验都到不了 p<0.05），只是把噪声量级摆到变化旁边做量纲对照。
要让它有意义，每个报告期至少跑 3 次。
"""
import argparse
import json
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vintages  # noqa: E402


# 同一输入重跑的综合价变异系数，作标准误的下限（见模块说明）
NOISE_CV = {"base": 0.035, "bear": 0.12, "bull": 0.12}


def agg(samples, scenario, field, top=False):
    """取一组样本里某字段的 (中位数, n, 样本标准差)。top=True 读顶层字段。"""
    vals = [(s if top else s.get("scenarios", {}).get(scenario, {})).get(field)
            for s in samples]
    vals = [v for v in vals if isinstance(v, (int, float))]
    if not vals:
        return None, 0, None
    return (st.median(vals), len(vals),
            st.stdev(vals) if len(vals) >= 2 else None)


def _implied_shares(samples):
    v = [s["adj_ni"] / s["adj_eps"] for s in samples if s.get("adj_ni") and s.get("adj_eps")]
    return st.median(v) if v else None


def fmt(v, spec=",.1f", dash="—"):
    return dash if v is None else format(v, spec)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("--scenario", default="base", choices=("bear", "base", "bull"))
    ap.add_argument("--ingest", nargs="+", metavar="valuation.json",
                    help="从历史 valuation.json 回填归档（bundle zip 里那份）")
    ap.add_argument("--include-flagged", action="store_true",
                    help="把带 red 红旗的运行也算进聚合（默认排除）")
    a = ap.parse_args()
    T = a.ticker.upper()

    if a.ingest:
        for p in a.ingest:
            val = json.loads(Path(p).read_text(encoding="utf-8"))
            if val.get("ticker") != T:
                print(f"跳过 {p}：标的是 {val.get('ticker')} 不是 {T}")
                continue
            # 回填时按 engine 输出的红旗判定 gate_clean，与服务端在线判定口径一致
            reds = (sum(1 for s in val.get("scenarios", {}).values()
                        for lv, _ in s.get("warnings", []) if lv == "red")
                    # 全局通道（0015）与情景通道同权计入 gate_clean，口径与服务端一致
                    + sum(1 for lv, _ in val.get("warnings_global") or []
                          if lv == "red"))
            f = vintages.record(val, gate_clean=(reds == 0))
            print(f"归档 {Path(p).name} -> {f}" if f
                  else f"跳过 {Path(p).name}：无 meta.vintage.report_end（缺 manifest）")
        print()

    recs = vintages.load(T)
    if not recs:
        raise SystemExit(f"{T} 无 vintage 归档。先跑几次估值，或用 --ingest 回填"
                         f"（valuation.json 在每次 bundle zip 里）")

    SC = a.scenario
    rows = []
    for r in recs:
        used = [s for s in r["samples"] if a.include_flagged or s.get("gate_clean")]
        dropped = len(r["samples"]) - len(used)

        # 口径一致才能聚合，两个维度都要看：
        # ① fwd_label——历史样本（fwd_label 服务端派生之前的运行）可能把"下一财年"
        #   理解成不同年份（AMZN 2026-06-30 实测 3 次裂成 FY2026E/FY2027E，差一整年
        #   增长）；派生化之后新样本组内恒一致，分裂只会来自旧样本。
        # ② semantics_version——语义版本改变判断层输出的产生方式（v3 起 base PE 锚
        #   历史带子窗 P50），锚前/锚后样本混在一格取中位数会把语义变化读成基本面
        #   修正。vintages 每个样本都存了版本号，这里必须消费它（存而不用是十七期
        #   review 的 P1-4）。
        # 处理：按 (fwd_label, semantics_version) 复合键分组，只聚合最大组，其余显式报告。
        mixed = None
        if used:
            groups = {}
            for s in used:
                # 旧金融股样本无 semantics_version（engine 当时不输出）→ 视为 v1；
                # standard 样本自 vintages 引入起恒有值，不受影响
                _k = (f"{s.get('fwd_label') or '?'}"
                      f"｜v{s.get('semantics_version') or 1}")
                # blend 权重非默认也是口径（等权与缺省视为同一组，兼容旧样本）
                _bw = {k: v for k, v in (s.get("blend_weights") or {}).items()
                       if isinstance(v, (int, float)) and abs(v - 1) > 1e-9}
                if _bw:
                    _k += "｜w=" + ":".join(f"{k}{v:g}" for k, v in sorted(_bw.items()))
                # 参与综合的**腿集合**同样是口径，而上面的权重归一化恰好把它抹平了
                # （PR #3 review）：等权三腿与等权两腿都产出空 _bw。两处来源——
                #   1) 该情景的 blend_methods：近零/负利润守卫逐情景剔 PE/SOTP 腿，
                #      DCF 独腿的 blend 与 PE/DCF 均值的 blend 不是一个东西
                #   2) sotp_in_blend：seg1_share 跨 0.85 门槛导致 SOTP 进/出综合
                # 两者都缺（本次改动之前归档的老样本）时不进 key——无法追溯的数据
                # 不该拆组，否则新旧样本会因"字段缺失"这一非口径原因分裂。
                _bm = (s.get("scenarios") or {}).get(SC, {}).get("blend_methods")
                if _bm:
                    _k += "｜m=" + "/".join(sorted(_bm))
                elif s.get("sotp_in_blend") is not None:
                    _k += "｜sotp=" + ("in" if s["sotp_in_blend"] else "ref")
                # 战略持股（0033）：DCF/SOTP 腿含持股与不含是两个口径，不能混聚。
                # 只分「有/无」不按金额分——账面值逐季变动是基本面，不是口径
                if s.get("strategic_holdings_ps"):
                    _k += "｜持股"
                groups.setdefault(_k, []).append(s)
            if len(groups) > 1:
                mixed = {k: len(v) for k, v in groups.items()}
                ranked = sorted(groups, key=lambda k: len(groups[k]), reverse=True)
                # 无严格多数（如 1:1）时拒绝聚合：任意挑一边等于把口径分歧藏起来。
                # 有严格多数时取最大组聚合，其余样本显式报告为未计入。
                used = (groups[ranked[0]]
                        if len(groups[ranked[0]]) > len(groups[ranked[1]]) else [])
        if not used:
            rows.append({"report_end": r["report_end"], "n": 0, "dropped": dropped,
                         "mixed": mixed})
            continue
        blend, n, sd = agg(used, SC, "blend")
        rows.append({
            "report_end": r["report_end"], "n": n, "dropped": dropped, "mixed": mixed,
            "fwd_label": used[0].get("fwd_label"),
            "semantics": used[0].get("semantics_version") or 1,
            "blend": blend, "blend_sd": sd,
            "eps1": agg(used, SC, "eps1")[0], "pe": agg(used, SC, "pe")[0],
            "pe_pctile": agg(used, SC, "pe_pctile")[0],
            "upside": agg(used, SC, "upside")[0],
            "price": agg(used, "", "price", top=True)[0],
            "adj_eps": agg(used, "", "adj_eps", top=True)[0],
            "ttm_revenue": agg(used, "", "ttm_revenue", top=True)[0],
            "judges": sorted({s["judge"] for s in used if s.get("judge")}),
            # 老归档没存股本，用 净利 ÷ EPS 反推，够看出拆股
            "shares": agg(used, "", "shares", top=True)[0] or _implied_shares(used),
            "adr": used[-1].get("adr_multiple"),
            "holdings": bool(used[0].get("strategic_holdings_ps")),
            "legs": (used[0].get("scenarios") or {}).get(SC, {}).get("blend_methods"),
            "run_dates": sorted({s["run_date"] for s in used}),
        })

    print(f"===== {T} 估值 vintage 趋势 · {SC} 情景 =====")
    print(f"{len(rows)} 个报告期 | 每期取样本中位数，组内离散 = 样本标准差/中位数"
          + ("" if a.include_flagged else " | 已排除带 red 红旗的运行"))
    print()
    hdr = (f"{'报告期':<12}{'n':>3}{'TTM营收':>12}{'调整后EPS':>10}{'下财年EPS':>10}"
           f"{'目标PE':>7}{'PE分位':>7}{'综合目标价':>11}{'组内离散':>9}"
           f"{'现价':>9}{'距现价':>8}")
    print(hdr)
    print("-" * (len(hdr) + 12))
    for r in rows:
        if not r["n"]:
            if r.get("mixed"):
                detail = "，".join(f"{k} {v}次" for k, v in r["mixed"].items())
                print(f"{r['report_end']:<12}{0:>3}   ⛔ 口径分裂且无多数（{detail}）"
                      f"——拒绝聚合。fwd_label 已由服务器派生（2026-08-06 起），"
                      f"分裂通常来自派生前的旧样本或语义版本混杂：同一 report_end "
                      f"里补跑 ≥2 次当前版本即可形成多数"
                      + (f"（另有 {r['dropped']} 次带 red 红旗已排除）" if r["dropped"] else ""))
            else:
                print(f"{r['report_end']:<12}{0:>3}   （{r['dropped']} 次运行全部带 red 红旗，已排除）")
            continue
        disp = ("n=1" if r["n"] < 2 or not r["blend"] else
                f"±0%（{r['n']} 次相同）" if not r["blend_sd"] else
                f"±{100 * r['blend_sd'] / r['blend']:.1f}%")
        print(f"{r['report_end']:<12}{r['n']:>3}{fmt(r['ttm_revenue'], ',.0f'):>12}"
              f"{fmt(r['adj_eps'], '.2f'):>10}{fmt(r['eps1'], '.2f'):>10}"
              f"{fmt(r['pe'], 'g'):>7}{fmt(r['pe_pctile'], '.0f'):>7}"
              f"{fmt(r['blend']):>11}{disp:>9}{fmt(r['price'], ',.2f'):>9}"
              f"{fmt(r['upside'], '+.1%'):>8}")
        if r["dropped"]:
            print(f"{'':<12}   （另有 {r['dropped']} 次带 red 红旗已排除）")
        if r.get("mixed"):
            detail = "，".join(f"{k} {v}次" for k, v in r["mixed"].items())
            print(f"{'':<12}   ⛔ 口径不一致（{detail}）——前瞻窗口或语义版本不同的"
                  f"样本不可混合聚合。已只取最大组「{r['fwd_label']}」，其余样本未计入")

    live = [r for r in rows if r["n"]]
    if len(live) >= 2:
        print(f"\n相邻期变化（综合目标价，{SC}）—— 与组内采样噪声对照")
        for p, q in zip(live, live[1:]):
            if not (p["blend"] and q["blend"]):
                continue
            d = q["blend"] / p["blend"] - 1
            if p["n"] >= 2 and q["n"] >= 2 and not (p["blend_sd"] or q["blend_sd"]):
                tag = "两期各自重跑的结果完全相同，测不出噪声 → 无法判定"
            elif p["n"] >= 2 and q["n"] >= 2:
                se = (p["blend_sd"] ** 2 / p["n"] + q["blend_sd"] ** 2 / q["n"]) ** 0.5
                floor = NOISE_CV[SC] * (abs(p["blend"]) + abs(q["blend"])) / 2
                ratio = abs(q["blend"] - p["blend"]) / max(se, floor)
                verdict = ("噪声内，不可区分" if ratio < 1 else
                           "弱信号" if ratio < 2 else "显著")
                # 两位小数：0.98 显示成 1.0 会和"< 1 判噪声内"看起来自相矛盾
                tag = f"|Δ|/SE = {ratio:.2f} → {verdict}" + (
                    f"（SE 用实测噪声下限 {NOISE_CV[SC]:.1%}）" if floor > se else "")
            else:
                tag = "样本不足（需每期 ≥2 次运行）→ 无法判定"
            # 复合键只隔离同格混聚；跨报告期的语义切换（v2→v3 锚上线）表现为
            # 前后两行版本不同——变化里混着语义变化，显著性判定必须打折说明
            if p.get("semantics") != q.get("semantics"):
                tag += (f"  ⚠ 语义 v{p.get('semantics')}→v{q.get('semantics')}，"
                        "变化含口径成分，先归因语义再谈基本面")
            if p["judges"] and q["judges"] and p["judges"] != q["judges"]:
                tag += f"  ⚠ 换了模型（{'/'.join(p['judges'])} → {'/'.join(q['judges'])}）"
            if p["holdings"] != q["holdings"]:
                tag += "  ⚠ 一期计入战略持股、一期没有"
            if p["legs"] and q["legs"] and set(p["legs"]) != set(q["legs"]):
                tag += "  ⚠ 参与综合的方法不同"
            split = vintages.share_note(p["shares"], q["shares"], p["adr"], q["adr"])
            if split:
                tag = f"⚠ 股本 {p['shares']:,.0f}M → {q['shares']:,.0f}M，{split}：每股数没有折算，不能直接比"
            print(f"  {p['report_end']} → {q['report_end']}  "
                  f"{p['blend']:,.1f} → {q['blend']:,.1f} ({d:+.1%})  |  {tag}")

        f, l = live[0], live[-1]
        print(f"\n累计修正（{f['report_end']} → {l['report_end']}）")
        for label, k, spec in (("下财年 EPS", "eps1", ".2f"),
                               ("目标 PE", "pe", "g"),
                               ("综合目标价", "blend", ",.1f"),
                               ("调整后 EPS", "adj_eps", ".2f")):
            if f.get(k) and l.get(k):
                print(f"  {label:<11} {format(f[k], spec)} → {format(l[k], spec)} "
                      f"({l[k] / f[k] - 1:+.1%})")
        print("\n  修正方向本身不判对错——要判，得等该财年实现值出来再回看"
              "（参照：MSFT FY26 市场估计四季内上修 +9.1%，实际落在起点附近）。")


if __name__ == "__main__":
    sys.exit(main())
