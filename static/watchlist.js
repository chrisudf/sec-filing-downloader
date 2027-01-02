// Watchlist PE 分位页：读 /api/pe_rank（valuation/pe_rank.py 的最近一份 JSON），
// 刷新走 /api/pe_rank/refresh + /api/pe_rank/status 轮询。口径说明见 pe_rank.py 文件头。
const $ = (id) => document.getElementById(id);
const STALE_DAYS = 4;          // 每日盘后定时，周末隔 3 天 + 1 天余量；超过说明定时任务没跑
const POLL_MS = 3000;
const RECHECK_MS = 5000;       // 新加的票在后台现算时，隔多久重读一次表
let data = null;

// ---- 格式 ----
const fmtPE = (v) => v == null ? "—" : v >= 1000 ? ">999x" : `${v.toFixed(1)}x`;
const fmtNum = (v, d = 1) => v == null ? "—" : v >= 1000 ? ">999" : v.toFixed(d);
const pctPct = (v) => `${v >= 0 ? "+" : ""}${Math.round(v * 100)}%`;
const fmtB = (v, plus = false) => `${v < 0 ? "−" : plus ? "+" : ""}$${Math.abs(v / 1e9).toFixed(1)}B`;

// 与 pe_rank.revision_cell 同口径：↑上调/↓下调家数 · 一致预期较 30 天前
// （两头为正报百分比，亏损 / 穿零报绝对值 a→b）；取不到 / 旧结果没有这项 -> —
function revText(rv) {
  if (!rv || rv.err) return "—";
  const s = `↑${rv.up30}/↓${rv.down30}`;
  const cur = rv.eps, ago = rv.eps_30d;
  if (cur == null || ago == null) return s;
  const chg = cur > 0 && ago > 0
    ? `${cur >= ago ? "+" : ""}${((cur / ago - 1) * 100).toFixed(1)}%`
    : `${ago.toFixed(2)}→${cur.toFixed(2)}`;
  return `${s} · ${chg.replace(/-/g, "−")}`;
}

// 与 pe_rank.onetime_note 同口径：营业外超常 ≥ 税前 3%、税率偏离 ≥ 2 个点才列出
function onetimeText(o, m) {
  const parts = [];
  if (Math.abs(o.excess) >= 0.03 * o.pretax)
    parts.push(`营业外超常 ${fmtB(o.excess, true)}（税前，常态每季 ${fmtB(o.base_q)}）`);
  if (Math.abs(o.etr - o.etr_norm) >= 0.02)
    parts.push(`有效税率 ${Math.round(o.etr * 100)}%（常态 ${Math.round(o.etr_norm * 100)}%）`);
  const adj = o.pe == null ? "扣除后 TTM 亏损" : `扣除后约 ${fmtPE(o.pe)}（${o.asof} 收盘）`;
  const raw = [m.r10, m.r5, m.r3].map((v) => v == null ? "—" : `P${Math.round(v)}`).join("/");
  return `TTM 窗口（至 ${o.ttm_end}）疑含一次性项：${parts.join("；") || "营业外与税项合计"}——`
       + `${adj}。这组 PE / 分位 / 近 3 年带都是还原口径：历史每扇 TTM 窗口用同一公式`
       + `扣除一次性项后重算，当前值与历史同口径比。原值 ${fmtPE(m.pe)}${m.fresh ? "" : `†${m.date}`}`
       + `，原始分位 ${raw}`;
}
// 分位有天然中点（P50 = 自己历史的常态），两头才是信息 → 发散色阶：低 = 蓝、高 = 铜，
// 中间退到底色。单色顺序色阶会把一头融进卡片底色、和「—」缺值格分不开（原先 AMZN P1）。
// 不用红绿：那是好坏/状态的编码，会被读成买卖信号；不用橙：离 --warn 的 ⚠ 太近。
// #3987e5 = dashboard 的 --s1。两臂明度各自单调、端点对齐（OKLab L 0.500 / 0.496），
// 端点白字对比度 4.94 / 5.20:1（≥ WCAG AA 4.5）。中点铺一层淡灰，P50 仍与缺值格可分
const mix = (a, b, t) => a.map((c, i) => Math.round(c * (1 - t) + b[i] * t));
const BASE_RGB = mix([20, 21, 28], [128, 128, 140], 0.10);
const LO_RGB = [57, 135, 229], HI_RGB = [200, 102, 60];
const shade = (p) => {
  const d = (p - 50) / 50;
  return `rgb(${mix(BASE_RGB, d < 0 ? LO_RGB : HI_RGB, 0.66 * Math.abs(d)).join(", ")})`;
};

function usMarketOpen(d = new Date()) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York", weekday: "short", hour: "2-digit",
    minute: "2-digit", hourCycle: "h23",
  }).formatToParts(d).map((x) => [x.type, x.value]));
  if (parts.weekday === "Sat" || parts.weekday === "Sun") return false;
  const m = Number(parts.hour) * 60 + Number(parts.minute);
  return m >= 9 * 60 + 30 && m < 16 * 60;
}

// 这组读数停在哪天；说的是现在就返回 null。与 pe_rank.stale_since 同口径：当前 TTM 窗口被剔、又没有
// 拿最新窗口 × 当天收盘还原过（onetime.asof = 价格日）的，都算停住的
function staleSince(m, px) {
  if (m.fresh !== false) return null;
  const asof = m.onetime ? m.onetime.asof : m.date;
  return asof == null || asof === px ? null : asof;
}

// ---- DOM 小工具（服务端文本一律走 textContent）----
function el(tag, { text, cls, title, attrs } = {}, ...kids) {
  const e = document.createElement(tag);
  if (text != null) e.textContent = text;
  if (cls) e.className = cls;
  if (title) e.title = title;
  for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
  for (const k of kids) if (k) e.append(k);
  return e;
}
const mark = (sym, title) => el("span", { text: sym, cls: "mark", title });
const staleMark = (d) => mark("†", `当前 TTM 窗口被剔（一次性畸变 / 亏损 / 近零 / 数据断档），显示的是 ${d} 的末个有效点`);
// 最近四季合计亏损（pe_rank.summarize 的 loss_end）：没有 PE，也没有分位
const lossText = (m) => `最近四季（至 ${m.loss_end}）合计亏损，没有 PE；上一次有 PE 是 ${m.date}`;

function setStatus(msg, kind = "") {
  $("status").textContent = msg;
  $("status").className = "status" + (kind ? " " + kind : "");
}

// ---- 表格 ----
const GROUPS = [
  ["TTM · GAAP P/E", 5, "Trailing P/E：收盘 ÷ 过去四个季度已公告的 GAAP 稀释 EPS"],
  ["营业线", 1, "P/NOPAT（price-to-NOPAT）：市值 ÷ 税后营业利润（营业利润 × (1−21%)）。"
    + "营业线以下的一次性项目（投资重估、利息）影响不到它。绝对值不能和 GAAP P/E 直接比，"
    + "分位在悬停里；和 GAAP 的 10 年分位差 ≥20 个百分点时标 ≠"],
  ["前瞻 · 一致预期", 6, "收盘 ÷ yfinance 分析师一致预期 EPS（通常是调整后口径，与 GAAP 不同）"],
  ["P/S", 1, "市值 ÷ 过去四个季度营收（SEC XBRL）。亏损股 PE 全空时主要看它；10/5/3 年分位在悬停里"],
  ["Yahoo", 1, "Yahoo 自己的 trailingPE（GAAP TTM，一次性项全在里面），供和左边 TTM 原值对账"],
  ["EPS 下修压力测试", 3, "周期股看峰值 PE 会上当：利润在顶部时 PE 最便宜。这组问的是「盈利掉下来、"
    + "倍数也回到历史低位时值多少」。带子是 trailing 口径，高成长股的 P25/P10 仍含增长溢价，读数偏乐观"],
];
const winTitle = (n) => `当前 PE 在近 ${n} 年有效交易日里的分位。P7 = 约 7% 的日子 PE 比现在低`;
const P3_TITLE = "近 3 年的 PE 分布：10% 的交易日低于第一个数，一半低于中间数（中位数），"
               + "90% 低于第三个数";
const BAND_SUBS = [["PE"], ["10y", winTitle(10)], ["5y", winTitle(5)], ["3y", winTitle(3)],
                   ["近3年 P10/50/90", P3_TITLE]];
const SUBS = [...BAND_SUBS,
              ["P/NOPAT", "营业线 PE；悬停看 10/5/3 年分位和近 3 年带"],
              ["未来12个月", "收盘 ÷ 未来 12 个月 EPS = 本财年与下财年一致预期按剩余月份加权"
                + "（FactSet forward 12M 同口径）。各家财年截止月份不同，这一列才能横比；"
                + "本财年 PE 在悬停里"],
              ["下财年", "收盘 ÷ 下财年一致预期 EPS——Yahoo 的 forwardPE 就是这个，不是未来 12 个月"],
              ["下财年区间", "收盘 ÷ 最高预期 … 收盘 ÷ 最低预期"],
              ["EPS 增速", "下财年 ÷ 本财年一致预期 − 1（两期都为正才算）。负数 = 预期盈利下降，"
                + "常见原因是本财年含一次性收益"],
              ["下财年修正 30天", "近 30 天上调 / 下调下财年 EPS 预期的分析师家数 · 一致预期较 30 天前"
                + "（亏损股报绝对值）。只做展示，未经回测"],
              ["下财年止"],
              ["P/S", "市值 ÷ TTM 营收"],
              ["tPE", "Yahoo 的 trailingPE = 现价 ÷ Yahoo 的 GAAP TTM EPS。和左边 TTM 原值（悬停 ⚠ 可见）"
                + "差很多，说明 TTM 里有一次性项，比如 GOOG 17.5 含 2026 上半年的持股重估收益"],
              ["隐含下修", "1 − 收盘 ÷ (TTM EPS × 近 3 年 P25)：现价相当于 EPS 已经下修了多少、"
                + "再给历史偏低的倍数。「无」= 现价比 EPS 不变 × P25 还高"],
              ["EPS −30% / −50%", "TTM EPS × (1−30%) 或 (1−50%) × 近 3 年 P10：盈利下修、倍数也落到"
                + "历史低位时的价格。卖 put 时拿行权价和它比"],
              ["营业利润最大回撤", "SEC 年报营业利润从峰值起的最大跌幅（转亏 = 跌穿零）。"
                + "用来判断 30–50% 的下修对这只票现不现实"]];
const GSTART = new Set([0, 5, 6, 12, 13, 14]);     // 每组第一列画左边线

function head() {
  const r1 = el("tr", {}, el("th", { text: "票", cls: "tk", attrs: { rowspan: 2 } }),
                el("th", { text: "收盘", attrs: { rowspan: 2 } }));
  for (const [name, n, title] of GROUPS)
    r1.append(el("th", { text: name, title, cls: "grp gstart", attrs: { colspan: n } }));
  const r2 = el("tr");
  SUBS.forEach(([s, title], i) =>
    r2.append(el("th", { text: s, title, cls: GSTART.has(i) ? "gstart" : "" })));
  return el("thead", {}, r1, r2);
}

function bandCells(m, hg, px) {
  if (m.err) {
    return [el("td", { text: "n/a", cls: "na", title: m.err }),
            ...[0, 1, 2, 3].map(() => el("td", { text: "—", cls: "na" }))];
  }
  // 疑含一次性项：整组换成还原口径——当前值与历史逐窗用同一公式扣除一次性项后再排分位
  // （pe_rank.clean_band）。斜纹 = 估算口径；原值在 PE 格 ⚠ 的悬停里
  const ot = m.onetime;
  const est = ot ? (ot.clean || {}) : null;
  const pe = m.loss_end ? el("td", { text: "亏损", title: lossText(m) })
    : el("td", { text: ot ? (ot.pe == null ? "亏损" : `≈${fmtPE(ot.pe)}`) : fmtPE(m.pe) });
  // 外国发行人（20-F 无季度 XBRL）：分子换成 Yahoo 季度 EPS、经 20-F 年度数核对（foreign_band.py）
  if (m.src === "yahoo") pe.append(mark("ʸ", m.src_note || "TTM 分子 = Yahoo 季度 EPS，经 20-F 年度数核对"));
  if (ot) pe.append(mark("⚠", onetimeText(ot, m)));
  const old = m.loss_end ? null : staleSince(m, px);
  if (old) pe.append(staleMark(old));
  if (hg) pe.append(mark("⇡", `下财年 EPS 预期增长 ${Math.round(hg.growth * 100)}%：盈利涨得比股价快，`
                              + `TTM 分位 P${Math.round(hg.rank)} 主要来自分母变大，不等于历史级别的便宜。`
                              + "看未来 12 个月 / 下财年 PE"));
  const why = m.loss_end ? lossText(m)
    : m.etf ? "ETF：成分股合成，没有历史 EPS，不给分位"
    : ot ? "还原口径有效样本不足 250 天"
    : m.thin ? `有效样本仅 ${m.days10} 天，不给分位` : "该窗口有效样本不足 250 天";
  // 斜纹叠在 background-image 上，底色只能写 background-color（background 简写会把斜纹清掉）
  // 有效样本起点晚于短窗口起点：长窗口和短窗口是同一段样本，后端置空并在 short 里列出（pe_band.blank_redundant_windows）
  const src = ot ? est : m;
  const pct = (v, n) => {
    if (v == null) {
      const short = (src.short || []).includes(n);
      return el("td", { text: "—", cls: "na", title: short
        ? `有效样本从 ${src.first} 才开始，不够 ${n} 年：这一列和更短的窗口是同一段样本，不重复给`
        : why });
    }
    return el("td", { text: `P${Math.round(v)}`, cls: ot ? "pct est" : "pct",
                      title: (ot ? "还原口径：" : "")
                             + `近 ${n} 年里约 ${Math.round(v)}% 的有效交易日 PE 比现在低`,
                      attrs: { style: `background-color:${shade(v)}` } });
  };
  const p3 = ot ? est.p3 : m.p3;
  const [lo, mid, hi] = p3 ? [p3["10"], p3["50"], p3["90"]].map(Math.round) : [];
  const band = el("td", p3
    ? { text: `${lo} / ${mid} / ${hi}`,
        title: `${ot ? "还原口径，" : ""}近 3 年：10% 的交易日 PE 低于 ${lo}x，`
               + `一半低于 ${mid}x，90% 低于 ${hi}x` }
    : { text: "—", cls: "na" });
  const r = ot ? est : m;
  return [pe, pct(r.r10, 10), pct(r.r5, 5), pct(r.r3, 3), band];
}

// 营业线 PE 合成一格：分位进悬停；和 GAAP（还原口径优先）的 10 年分位差 ≥ OP_DIVERGE 标 ≠
const OP_DIVERGE = 20;
function opCell(r) {
  const o = r.op || {};
  if (o.err) return el("td", { text: "n/a", cls: "na", title: o.err });
  if (o.loss_end) return el("td", { text: "亏损", title: `营业线：${lossText(o)}` });
  const p = (v) => v == null ? "—" : `P${Math.round(v)}`;
  const b = o.p3 ? ` · 近 3 年 ${[o.p3["10"], o.p3["50"], o.p3["90"]].map(Math.round).join(" / ")}` : "";
  const td = el("td", { text: fmtPE(o.pe),
                        title: `营业线分位 10y ${p(o.r10)} / 5y ${p(o.r5)} / 3y ${p(o.r3)}${b}` });
  const g = r.gaap || {};
  const old = staleSince(o, r.px_date);
  if (old) td.append(staleMark(old));
  const gr = g.onetime ? (g.onetime.clean || {}).r10 : g.r10;
  // 任意一边停在旧日期就不比：不是同一天的分位
  if (!old && !staleSince(g, r.px_date)
      && o.r10 != null && gr != null && Math.abs(o.r10 - gr) >= OP_DIVERGE) {
    td.append(mark("≠", `营业线 10 年分位 ${p(o.r10)}，GAAP ${p(gr)}：差 ${Math.round(Math.abs(o.r10 - gr))} `
                        + "个百分点。营业线以下的项目（利息、投资收益、税）在拉开两者，看哪个更代表常态"));
  }
  return td;
}

function psCell(m, px) {
  if (!m || m.err) return el("td", { text: "—", cls: "na", title: (m && m.err) || "旧结果没有这一项" });
  const p = (v) => v == null ? "—" : `P${Math.round(v)}`;
  const old = staleSince(m, px);
  return el("td", { text: fmtPE(m.pe), title: `P/S 分位 10y ${p(m.r10)} / 5y ${p(m.r5)} / 3y ${p(m.r3)}` },
            old && staleMark(old));
}

function fwdCells(fw, labels, rv) {
  fw = fw || {};
  const eps = (k) => fw[`${k}_eps`] == null ? null
    : fw.synthetic
      ? `${fw[`${k}_n`]} 只成分股的一致预期按股数合成（按日历年折算），每股 EPS ${fw[`${k}_eps`].toFixed(2)}`
      : `${fw[`${k}_n`]} 位分析师，一致预期 EPS ${fw[`${k}_eps`].toFixed(2)}`;
  const w = fw.ntm_w1;
  const ntm = el("td", { text: fmtPE(fw.ntm_pe), title: w == null
    ? "旧结果没有这一项，或缺财年截止日"
    : `未来 12 个月 EPS ${fw.ntm_eps.toFixed(2)} = ${Math.round(w * 100)}% × 本财年 + `
      + `${Math.round((1 - w) * 100)}% × 下财年。本财年 PE ${fmtPE(fw.fy1_pe)}（${eps("fy1") || "—"}）` });
  if (fw.fy1_suspect && w > 0) {      // w = 0 时 NTM 就是下财年，不含可疑的本财年预期
    const f = fw.fy1_suspect;
    ntm.append(mark("⚠", `本财年一致预期 90 天内 ${pctPct(f.j0)}、下财年仅 ${pctPct(f.j1)}——`
                          + "疑似一次性收益进了预期，混了本财年的 NTM PE 偏低不可信，看下财年"));
  }
  const pctTxt = (v) => `${v >= 0 ? "+" : "−"}${Math.abs(Math.round(v * 100))}%`;
  const adj = fw.fy1_onetime;      // 本财年预期含一次性项（pe_rank.fy1_onetime）：显示扣除后的增速
  const g = adj ? adj.growth_adj : fw.growth;
  const growth = el("td", g == null
    ? { text: "—", cls: "na", title: "本财年或下财年预期不为正，增速没有意义" }
    : { text: (adj ? "≈" : "") + pctTxt(g),
        attrs: g < 0 ? { style: "color: var(--err)" } : {},
        title: "下财年 ÷ 本财年一致预期 EPS − 1" });
  if (adj) {
    growth.append(mark("⚠", `本财年一致预期 EPS ${fw.fy1_eps.toFixed(2)} 含 TTM 里的一次性项`
      + `（约每股 ${adj.ps >= 0 ? "+" : "−"}${Math.abs(adj.ps).toFixed(2)}，见 TTM PE 的 ⚠），下财年 `
      + `${fw.fy2_eps.toFixed(2)} 不含。扣除后本财年约 ${adj.fy1_adj.toFixed(2)}，增速 `
      + `${g == null ? "—" : pctTxt(g)}；原始口径 ${fw.growth == null ? "—" : pctTxt(fw.growth)}`));
  }
  let rng = "—";
  if (fw.fy2_pe_lo !== undefined) {
    rng = `${fmtNum(fw.fy2_pe_lo)}–${fw.fy2_low_nonpos ? "含亏损" : fmtNum(fw.fy2_pe_hi)}`;
  }
  const fy2 = el("td", { text: fmtPE(fw.fy2_pe), title: eps("fy2") });
  if (fw.fy2_down) {
    fy2.append(mark("↓", `下财年 30 天 ${revText(rv)}——分母在被下修，下财年 PE 偏低、便宜得不实`
                          + "（家数与幅度同时朝下才标，阈值见脚注；未经回测）"));
  }
  const rev = el("td", rv && !rv.err
    ? { text: revText(rv), title: "近 30 天上调 / 下调下财年 EPS 预期的分析师家数 · 一致预期较 30 天前" }
    : { text: "—", cls: "na", title: (rv && rv.err) || "ETF / 无覆盖 / 旧结果没有这一项" });
  return [ntm, fy2,
          el("td", { text: rng, title: "收盘 ÷ 最高预期 … 收盘 ÷ 最低预期" }),
          growth, rev, el("td", { text: (labels && labels[1]) || "—" })];
}

// EPS 下修压力测试三格（pe_rank.bear_reading / op_max_drawdown）；旧 json 没有这两项 -> —
function bearCells(r) {
  const b = r.bear, d = r.op_dd;
  const na = (why) => el("td", { text: "—", cls: "na", title: why });
  const cells = [];
  if (!b) {
    const why = "缺 TTM EPS 或近 3 年带（† 行 / 亏损 / 样本不足 / 旧结果没有这一项）";
    cells.push(na(why), na(why));
  } else {
    const c = b.implied_cut;
    cells.push(el("td", {
      text: c > 0 ? `−${Math.round(c * 100)}%` : "无",
      title: `TTM EPS ${b.eps.toFixed(2)} × 近 3 年 P25 ${b.p_mid.toFixed(1)}x = `
             + `${(b.eps * b.p_mid).toFixed(2)}；现价相当于 EPS ${c > 0 ? `下修 ${Math.round(c * 100)}%` : "不变甚至更高"}` }));
    const px30 = b.px["0.3"], px50 = b.px["0.5"];
    cells.push(el("td", {
      text: `${Math.round(px30)} / ${Math.round(px50)}`,
      title: `TTM EPS ${b.eps.toFixed(2)} × 0.7 / 0.5 × 近 3 年 P10 ${b.p_lo.toFixed(1)}x` }));
  }
  if (!d) cells.push(na("SEC 没有年度营业利润、不足两年或从未回撤"));
  else {
    cells.push(el("td", {
      text: `−${Math.round(-d.dd * 100)}%${d.dd < -1 ? " 转亏" : ""}`,
      title: `${d.peak} 财年峰值 → ${d.trough} 财年：−${Math.round(-d.dd * 100)}%`
             + (d.dd < -1 ? `（跌穿零：谷底营业亏损约为峰值的 ${Math.round((-d.dd - 1) * 100)}%）` : "") }));
  }
  return cells;
}

function bodyRow(r) {
  const tk = el("td", { cls: "tk" }, el("a", {
    text: r.ticker + " ", title: "在新标签页打开财务图表",
    attrs: { href: `/dashboard.html?ticker=${encodeURIComponent(r.ticker)}`,
             target: "_blank", rel: "noopener" } }, el("span", { text: "↗" })));
  if (r.kind === "etf" && r.etf) {
    const e = r.etf;
    tk.append(mark("ᴱ", `成分股合成（持仓 ${e.holdings_asof || "?"}${e.stale ? "，今天没下载到" : ""}，`
                        + `${e.n} 只）：PE = 总市值 ÷ 总盈利，各家财年折成日历年；没有历史分位。详见脚注`));
  }
  // 这次没取到数、沿用上一份的行（pe_rank.carry_over）：直接标出是哪天算的
  if (r.carried) {
    tk.append(mark((r.asof || "").slice(5), `最近一次没取到数（${r.carried}），这一行是 ${r.asof} 算的`));
  }
  const yh = r.yh || {};
  // 分组左边线按组画、不按列序号（各组格数不同）
  const groups = [bandCells(r.gaap, (r.fwd || {}).hg_low, r.px_date), [opCell(r)],
                  fwdCells(r.fwd, r.fy_labels, r.rev), [psCell(r.ps, r.px_date)],
                  [el("td", { text: fmtNum(yh.tpe) })], bearCells(r)];
  groups.forEach((g) => g[0].classList.add("gstart"));
  return el("tr", {}, tk, el("td", { text: r.close == null ? "—" : r.close.toFixed(2) }),
            ...groups.flat());
}

// 排序档位：有值(0) < 缺值(1)，同档再按数值——不能用 Infinity 当哨兵，
// Infinity − Infinity = NaN 会让 sort 的比较结果不自洽
function sortKey(r, path) {
  const [grp, k] = path.split(".");
  // 疑含一次性项的 GAAP 分位按还原口径排（与表格显示的一致）
  if (grp === "bear" || grp === "op_dd") {
    const v = (r[grp] || {})[k];
    return v == null ? [1, 0] : [0, v];
  }
  // 本财年预期含一次性项的增速按扣除后排（与表格显示的一致）
  if (path === "fwd.growth" && (r.fwd || {}).fy1_onetime) {
    const v = r.fwd.fy1_onetime.growth_adj;
    return v == null ? [1, 0] : [0, v];
  }
  const ot = grp === "gaap" && (r.gaap || {}).onetime;
  const v = ot ? (ot.clean || {})[k] : (r[grp] || {})[k];
  return v == null ? [1, 0] : [0, v];
}
const byKey = (path) => (a, b) => {
  const [ta, va] = sortKey(a, path), [tb, vb] = sortKey(b, path);
  return ta - tb || va - vb;
};

// 跳过的票（ETF/指数、取数失败）不占表格行，汇成表下一行。新 json 带现成的
// skipped 文案（与 md 同源）；旧 json 没有该字段时在这里按原因分组兜底
function skippedLine(rows) {
  const groups = new Map();
  for (const r of rows.filter((x) => x.skip)) {
    groups.set(r.skip, [...(groups.get(r.skip) || []), r.ticker]);
  }
  if (!groups.size) return "";
  return "未纳入：" + [...groups].map(([why, ts]) => `${ts.join("、")}（${why}）`).join("；");
}

function render() {
  const path = $("sort").value;
  const rows = data.rows.filter((r) => !r.skip);
  if (path) rows.sort(byKey(path));
  $("tbl").replaceChildren(head(), el("tbody", {}, ...rows.map(bodyRow)));
  $("skipped").textContent = data.skipped ?? skippedLine(data.rows);
  const wait = data.computing || [], miss = data.missing || [];
  $("pending").textContent = [
    wait.length ? `正在算：${wait.join("、")}（每只约 10 秒，算好自动出现）` : "",
    miss.length ? `还没算出来：${miss.join("、")}（过一会儿重新打开页面再试；一直没有，先核对代码）` : ""].filter(Boolean).join("；");
  $("notes").replaceChildren(...data.notes.map((n) => el("li", { text: n })));

  const gen = new Date(data.generated_at);
  const ageDays = (Date.now() - gen) / 864e5;
  $("meta").replaceChildren(
    "数据截至 ", el("b", { text: data.px_date || "—" }),
    data.intraday ? " 盘中价" : " 收盘",
    ` · 生成于 ${gen.toLocaleString("zh-CN", { hour12: false })}`);
  const warns = [];
  if (data.intraday) warns.push("这份结果是美股盘中跑的：「收盘」列是盘中价，分位与前瞻 PE 会随之浮动。");
  if (ageDays > STALE_DAYS) {
    warns.push(`这份结果已是 ${Math.floor(ageDays)} 天前的——每天早上的盘后定时任务可能没跑（电脑没开？），`
               + "点「刷新」手动更新。");
  }
  $("banner").textContent = warns.join(" ");
  $("banner").style.display = warns.length ? "" : "none";
}

// ---- 自己的名单 ----
// 默认名单在服务器上；这里只记自己加了、删了哪些，默认名单以后改了也跟得上。
const LIST_KEY = "wl.list";
const codesOf = (v) => Array.isArray(v) ? v.filter((t) => /^[A-Z.-]{1,10}$/.test(t)) : [];
function readOwn() {
  try {
    const o = JSON.parse(localStorage.getItem(LIST_KEY)) || {};
    return { add: codesOf(o.add), remove: codesOf(o.remove) };
  } catch { return { add: [], remove: [] }; }      // 隐私模式，或存的东西坏了
}
let own = readOwn();
// 存不进去（隐私模式）返回 false：这次打开期间照样用，关掉就没了
function keepOwn(next) {
  own = next;
  try {
    if (own.add.length || own.remove.length) localStorage.setItem(LIST_KEY, JSON.stringify(own));
    else localStorage.removeItem(LIST_KEY);
    return true;
  } catch { return false; }
}
function ownQuery({ add, remove }) {
  const q = [["add", add], ["remove", remove]].filter(([, v]) => v.length)
    .map(([k, v]) => `${k}=${encodeURIComponent(v.join(","))}`);
  return q.length ? "?" + q.join("&") : "";
}

// ---- 数据 ----
let recheck = null, loads = 0;
async function load() {
  clearTimeout(recheck);
  const mine = ++loads;                    // 又发了一次更新的：这次的回应作废，不能把刚改的名单盖回去
  const r = await fetch("/api/pe_rank" + ownQuery(own));
  if (mine !== loads) return;
  if (r.status === 404) {
    $("main").style.display = "none";
    $("empty").style.display = "";
    $("meta").textContent = "";
    return;
  }
  if (!r.ok) {
    const d = await r.json().catch(() => ({}));
    throw new Error(d.detail || `HTTP ${r.status}`);
  }
  const d = await r.json();
  if (mine !== loads) return;
  data = d;
  $("empty").style.display = "none";
  $("main").style.display = "";
  render();
  if ((data.computing || []).length)
    recheck = setTimeout(() => load().catch((e) => setStatus(e.message, "err")), RECHECK_MS);
}

let timer = null;
async function poll() {
  clearTimeout(timer);
  $("refresh").disabled = true;
  let st;
  try {
    st = await (await fetch("/api/pe_rank/status")).json();
  } catch {
    setStatus("连不上服务", "err");
    $("refresh").disabled = false;
    return;
  }
  if (st.status === "running") {
    setStatus(st.total ? `刷新中 ${st.done + 1}/${st.total} · ${st.current}`
                       : "刷新中…（全表约 5 分钟）");
    timer = setTimeout(poll, POLL_MS);
    return;
  }
  $("refresh").disabled = false;
  if (st.status === "done") {
    setStatus(st.note ? `已刷新（${st.note}）` : "已刷新", "ok");
    await load().catch((e) => setStatus(e.message, "err"));
  } else if (st.status === "failed") {
    setStatus("刷新失败：" + (st.error || "未知错误"), "err");
  } else {      // 进度在服务的内存里：刷到一半服务重启，回来就是 idle
    setStatus("刷新被中断（服务重启过），请再点一次「刷新」", "err");
  }
}

async function refresh() {
  if (usMarketOpen() && !confirm(
      "美股正在交易：现在刷新拿到的是盘中价，分位和前瞻 PE 会随盘中价浮动。\n仍然刷新？")) return;
  $("refresh").disabled = true;
  setStatus("启动中…");
  try {
    const r = await fetch("/api/pe_rank/refresh", { method: "POST" });
    if (!r.ok && r.status !== 409) {           // 409 = 已经在跑，直接接上轮询
      const d = await r.json().catch(() => ({}));
      throw new Error(d.detail || `HTTP ${r.status}`);
    }
  } catch (e) {
    setStatus(e.message, "err");
    $("refresh").disabled = false;
    return;
  }
  poll();
}

// ---- 编辑名单 ----
let saved = [], draft = [], base = [];       // 存着的、正在改的、服务器默认的

function setEditStatus(msg, kind = "") {
  $("editStatus").textContent = msg;
  $("editStatus").className = "status" + (kind ? " " + kind : "");
}

function renderChips() {
  $("chips").replaceChildren(...draft.map((t) => {
    const x = el("button", { text: "×", title: `删掉 ${t}`, attrs: { type: "button", "aria-label": `删掉 ${t}` } });
    x.addEventListener("click", () => { draft = draft.filter((d) => d !== t); renderChips(); });
    return el("span", { text: t, cls: saved.includes(t) ? "chip" : "chip new" }, x);
  }));
  const gone = saved.filter((t) => !draft.includes(t)), added = draft.filter((t) => !saved.includes(t));
  setEditStatus([gone.length ? `删掉 ${gone.join("、")}` : "", added.length ? `新加 ${added.join("、")}` : ""]
    .filter(Boolean).join("；") + (gone.length || added.length ? "（还没保存）" : ""));
  $("resetEdit").disabled = draft.join() === base.join();
}

function addTyped() {
  const typed = $("addInput").value.toUpperCase().split(/[\s,，、;；]+/).filter(Boolean).map((t) => t.replace(/\./g, "-"));
  draft = [...new Set([...draft, ...typed])];
  $("addInput").value = "";
  renderChips();
}

async function watchlistApi(mine) {
  const r = await fetch("/api/pe_rank/watchlist" + ownQuery(mine));
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : `HTTP ${r.status}`);
  return d;
}

function closeEditor() { $("editor").style.display = "none"; }

async function openEditor() {
  if ($("editor").style.display !== "none") return closeEditor();
  try {
    const d = await watchlistApi({ add: [], remove: [] });
    base = d.default;
    saved = [...base.filter((t) => !own.remove.includes(t)), ...own.add.filter((t) => !base.includes(t))];
  } catch (e) {
    setStatus(`读不到名单：${e.message}`, "err");
    return;
  }
  draft = [...saved];
  renderChips();
  $("editor").style.display = "";
}

async function saveEditor() {
  addTyped();                              // 输入框里打了、没点「添加」的也算
  $("saveEdit").disabled = true;
  try {
    if (!draft.length) throw new Error("名单不能是空的");
    const next = { add: draft.filter((t) => !base.includes(t)), remove: base.filter((t) => !draft.includes(t)) };
    await watchlistApi(next);              // 服务器只检查代码和只数，不存
    const kept = keepOwn(next);
    closeEditor();
    if (!kept) setStatus("浏览器不让保存：名单只在这次打开期间有效", "err");
    else setStatus(ownQuery(own) ? "名单已存在这台设备的浏览器里" : "现在是默认名单", "ok");
    await load().catch((e) => setStatus(e.message, "err"));
  } catch (e) {
    setEditStatus(`没保存：${e.message}`, "err");
  } finally {
    $("saveEdit").disabled = false;
  }
}

$("edit").addEventListener("click", openEditor);
$("resetEdit").addEventListener("click", () => { draft = [...base]; renderChips(); });
$("cancelEdit").addEventListener("click", closeEditor);
$("saveEdit").addEventListener("click", saveEditor);
$("addForm").addEventListener("submit", (e) => { e.preventDefault(); addTyped(); });

// ---- 启动 ----
for (const p of [0, 25, 50, 75, 100]) {
  $("legend").append(el("i", { title: `P${p}`, attrs: { style: `background:${shade(p)}` } }));
}
try { $("sort").value = localStorage.getItem("wl.sort") || ""; } catch { /* 隐私模式 */ }
$("sort").addEventListener("change", () => {
  try { localStorage.setItem("wl.sort", $("sort").value); } catch { /* 忽略 */ }
  if (data) render();
});
$("refresh").addEventListener("click", refresh);
load().catch((e) => setStatus(e.message, "err"));
fetch("/api/pe_rank/status").then((r) => r.json())
  .then((st) => { if (st.status === "running") poll(); }).catch(() => {});
