const $ = (id) => document.getElementById(id);
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const C = { s1: css("--s1"), s2: css("--s2"), s3: css("--s3"), s4: css("--s4"),
            s5: css("--s5"), s6: css("--s6"), s7: css("--s7"), s8: css("--s8"),
            text: css("--text"), muted: css("--muted"), border: css("--border"),
            card2: css("--card2") };

const state = { freq: "quarterly", data: null, charts: {}, seq: 0, segSeq: 0,
                segMode: "abs", segData: null, insSeq: 0, insData: null, insYears: 1,
                offSeq: 0, cardSeq: 0 };
const esc = (s) => String(s).replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// ---- 控件与 URL 同步 ----
const qs = new URLSearchParams(location.search);
if (qs.get("ticker")) $("ticker").value = qs.get("ticker").toUpperCase();
if (qs.get("compare")) $("compare").value = qs.get("compare").toUpperCase();
if (qs.get("freq") === "annual") setFreq("annual");
if (["3", "5", "10"].includes(qs.get("years"))) $("years").value = qs.get("years");
// 首页「内部人交易」按钮带 #insider：首次加载完直接滚到那张卡（只滚一次，换票不再跳）
let scrollToInsider = location.hash === "#insider";
const keepHash = () => location.hash === "#insider" ? "#insider" : "";
// 吸顶工具栏随窗口宽度折成 1-3 行（64-190px），按实际高度留边，不写死
function scrollToCard(id) {
  const bar = document.querySelector(".topbar").offsetHeight;
  window.scrollTo({ top: $(id).getBoundingClientRect().top + window.scrollY - bar - 12 });
}

function setFreq(v) {
  state.freq = v;
  for (const b of $("freqSeg").querySelectorAll("button"))
    b.classList.toggle("on", b.dataset.v === v);
}
$("freqSeg").addEventListener("click", (e) => {
  // 守卫用输入框而不是 state.data：首次加载在途时切换也要生效（seq 会作废旧请求）
  // 手点频率 = 用户自己的选择，作废「自动切到年度」的记忆
  if (e.target.dataset.v) {
    state.autoAnnual = null;
    setFreq(e.target.dataset.v);
    reload();
  }
});
// 只换口径 / 年数 / 对比票时，内部人、增发、概况三张卡的内容不变，不重取
function reload() { if ($("ticker").value.trim()) load({ keepCards: true }); }
$("years").addEventListener("change", reload);
$("go").addEventListener("click", () => load());
$("ticker").addEventListener("keydown", (e) => { if (e.key === "Enter") load(); });
$("compare").addEventListener("keydown", (e) => { if (e.key === "Enter") load(); });
$("compare").addEventListener("change", reload);

function setStatus(cls, msg, title) {
  const el = $("status");
  el.className = "status " + cls;
  el.textContent = msg;
  el.title = title || "";
}

// 非美元申报：后端按取数时的现汇把所有期统一折成美元（恒定汇率）。不说出来的话，
// 同一笔 ASML FY25 营收 €32.67B 今天显示 $35.7B、上个月显示 $36.7B，没人知道为什么
const CUR_CN = { EUR: "欧元", TWD: "新台币", JPY: "日元", CNY: "人民币", GBP: "英镑",
                 DKK: "丹麦克朗", INR: "印度卢比", BRL: "雷亚尔", CAD: "加元", CHF: "瑞士法郎",
                 HKD: "港元", KRW: "韩元", AUD: "澳元", CLP: "智利比索", MXN: "墨西哥比索" };
// 外国发行人的 Form 4 常申报本地挂牌的普通股（TSM：「Common Shares (2330.TW)」，NT$1,995 按汇率折成
// $60.57），却画在 ADR 股价线（~$319）上——不换算，只提醒这不是 ADR 价（用户 2026-11-30 的要求）
function nonAdrRow(r) {
  const fpi = state.data && (state.data.adr_ratio || (state.data.taxonomy || "us-gaap") !== "us-gaap");
  return !!(fpi && r.security && !/ADS|ADR|American Depositary/i.test(r.security));
}

function fxNote(d) {
  const f = d.fx;
  if (!f || !f.rate) return null;
  const cur = f.currency, name = CUR_CN[cur] || cur;
  // 弱币种倒过来写：「1 USD = 32.94 TWD」比「1 TWD = 0.03036 USD」好读
  const rate = f.rate >= 0.2 ? `1 ${cur} = ${f.rate.toPrecision(4)} USD`
    : `1 USD = ${(1 / f.rate).toPrecision(4)} ${cur}`;
  const day = f.asof ? new Date(f.asof).toLocaleDateString("sv-SE") : "";   // 本地 YYYY-MM-DD
  const when = day ? `（${day}）` : "";
  return {
    text: `${name}申报，按 ${rate}${when}统一折算`,
    title: `金额按取数时${when}的现汇 ${rate} 把所有期统一折成美元（恒定汇率）：柱子的涨跌是` +
      `${name}口径的涨跌，不含汇率变动；和公司新闻稿或按当年汇率折算的美元数字不能直接比，` +
      "汇率变了同一期的美元金额也会跟着变",
  };
}

// ---- 数值格式 ----
function fmtUSD(v) {
  if (v == null) return "—";
  const a = Math.abs(v);
  if (a >= 1e12) return (v / 1e12).toFixed(2) + "T";
  if (a >= 1e9) return (v / 1e9).toFixed(1) + "B";
  return (v / 1e6).toFixed(0) + "M";
}
const fmtPct = (v) => v == null ? "—" : (v * 100).toFixed(1) + "%";
// 同比：按期末日期找一年前（±20 天，容得下 52/53 周）的那一期，不按位置往前数——中间缺一季时
// 往前数四格会数到五个季度前。找不到就不给；负基数（去年亏损）也不算同比
const DAY = 864e5;
function yoy(arr, i, periods) {
  if (!arr || arr[i] == null) return null;
  const t = Date.parse(periods[i].end) - 365 * DAY;
  let best = -1, gap = 20 * DAY + 1;
  periods.forEach((p, j) => {
    const g = Math.abs(Date.parse(p.end) - t);
    if (g < gap && !p.placeholder) { best = j; gap = g; }
  });
  return best >= 0 && arr[best] > 0 ? arr[i] / arr[best] - 1 : null;
}
// 对比票按日历季对齐：NVDA(1月年结) vs AAPL(9月年结) 的期末就近匹配
function alignCompare(mainPeriods, cmpPeriods, cmpArr, winDays) {
  const cmpDates = cmpPeriods.map(p => new Date(p.end).getTime());
  return mainPeriods.map(p => {
    const t = new Date(p.end).getTime();
    let best = -1, bestGap = (winDays || 45) * 864e5;
    cmpDates.forEach((ct, j) => {
      const gap = Math.abs(ct - t);
      if (gap < bestGap) { best = j; bestGap = gap; }
    });
    return best >= 0 ? cmpArr[best] : null;
  });
}
const fmtYoY = (v) => v == null ? "" :
  `（YoY ${v >= 0 ? "+" : ""}${(v * 100).toFixed(1)}%）`;

// ---- ECharts 公共外观 ----
function baseOpt() {
  return {
    textStyle: { color: C.muted, fontFamily: '"Segoe UI","Microsoft YaHei",system-ui,sans-serif' },
    tooltip: {
      trigger: "axis",
      axisPointer: { type: "shadow" },
      backgroundColor: C.card2, borderColor: C.border,
      textStyle: { color: C.text, fontSize: 12, fontFamily: "inherit" },
      valueFormatter: fmtUSD,
    },
    legend: { bottom: 0, left: 10, right: 10, textStyle: { color: C.muted, fontSize: 12 }, itemWidth: 14, itemHeight: 10 },
    grid: { left: 56, right: 20, top: 24, bottom: 56 },
  };
}
const catAxis = (labels) => ({
  type: "category", data: labels,
  axisLine: { lineStyle: { color: C.border } },
  axisTick: { show: false },
  axisLabel: { color: C.muted, fontSize: 11 },
});
const usdAxis = () => ({
  type: "value",
  splitLine: { lineStyle: { color: C.border, opacity: .6 } },
  axisLabel: { color: C.muted, fontSize: 11, formatter: fmtUSD },
});
function mount(id, opt) {
  if (opt.toolbox === undefined) {
    opt.toolbox = { right: 4, top: 0, iconStyle: { borderColor: C.muted },
      feature: { saveAsImage: {
        name: `${state.data ? state.data.ticker : "chart"}_${id}`,
        backgroundColor: css("--card"), title: "存图" } } };
  }
  if (!state.charts[id]) state.charts[id] = echarts.init($(id));
  state.charts[id].setOption(opt, true);
}
window.addEventListener("resize", () => Object.values(state.charts).forEach(c => c.resize()));

const bar = (name, data, color, extra = {}) => Object.assign({
  name, type: "bar", data,
  itemStyle: { color, borderRadius: [3, 3, 0, 0] },
  barMaxWidth: 26, emphasis: { focus: "series" },
}, extra);

// TTM 窗口里一次性/投资项的合计：pre=税前影响，ni=剔除（逐季税后化）后的 TTM 净利。
// 只在季度频率、且 TTM 四季都在当前图表窗口里时算（年度期末不等于 TTM 窗口）；
// 影响不足 TTM 净利 20% 返回 null——与图上 ⚡ 标记同一门槛
function ttmOneoff(d) {
  const t = d.ttm || {};
  const q = t.net_income && t.net_income.quarters;
  const niv = t.net_income && t.net_income.value;
  if (d.freq !== "quarterly" || !q || q.length !== 4 || niv == null) return null;
  const idx = q.map(e => d.periods.findIndex(p => p.end === e));
  if (idx.some(i => i < 0)) return null;
  const pre = idx.reduce((s, i) => s + oneoffImpact(d, i), 0);
  if (!pre || Math.abs(pre) < Math.abs(niv) * 0.2) return null;
  return { pre, ni: niv - idx.reduce((s, i) => s + oneoffAfterTax(d, i), 0) };
}

// FCF 扣融资租赁本金：服务端只在近四季都单独标了才给 ok，其余状态说清楚为什么
// 没扣（「没标」≠「没有」，不能当 0 扣）。措辞不写「公司口径」：META 自己这么算，
// MSFT 不扣——它讲的「含融资租赁的资本开支」加的是新增租赁资产，不是本金偿付
function finLeaseNote(fl, fcf) {
  if (!fl) return null;
  // 不到 1M 时 fmtUSD 印成「0M」，看着像没取到数（RKLB 四季合计约 0.4M）
  const amt = (v) => Math.abs(v) < 1e6 ? "不到 1M" : fmtUSD(v);
  return fl.status === "ok"
      ? `扣融资租赁本金 ${amt(fl.ttm_principal)} 后 ${fmtUSD(fcf - fl.ttm_principal)}`
    : fl.status === "incomplete"
      ? `融资租赁本金季度不全（缺 ${fl.missing.join("、")}），未扣`
    : fl.status === "annual_only"
      ? `融资租赁本金仅年报披露（${fl.fy_end} 财年 ${amt(fl.fy_principal)}），未扣`
    : fl.status === "not_disclosed"
      ? `有融资租赁负债约 ${amt(fl.liability)}，本金偿付未单独披露，未扣`
    : null;
}

// ---- TTM 汇总 tiles：估值锚定的分母（P/E、EV/FCF 都用 TTM）----
function renderTtm(d) {
  const box = $("ttmTiles");
  box.textContent = "";
  const t = d.ttm || {};
  const bank = !!d.bank_format;
  const fcf = (!bank && t.cfo && t.cfo.value != null
               && t.capex && t.capex.value != null)
    ? t.cfo.value - t.capex.value : null;
  const niv = t.net_income && t.net_income.value;
  const rev = t.revenue && t.revenue.value;
  // 一次性/投资项污染 TTM 净利 ≥20% 时，受影响的三张卡片直接给剔除后的量级
  // （AMZN：TTM 净利 135.3B 里约 55B 是 Anthropic 重估的税后贡献，卡片此前只字不提）
  const adj = ttmOneoff(d);
  const epsNote = (e) => [e.note, `⚡ 剔除一次性后约 $${(e.value * adj.ni / niv).toFixed(2)}`]
    .filter(Boolean).join("；");
  const defs = [
    ["TTM 营收", t.revenue, fmtUSD],
    ["TTM 营业利润", t.op_income, fmtUSD],
    ["TTM 净利", adj ? { ...t.net_income, note:
        `⚡ 含一次性/投资项 ${adj.pre >= 0 ? "+" : "−"}${fmtUSD(Math.abs(adj.pre))}（税前），` +
        `剔除后约 ${fmtUSD(adj.ni)}` } : t.net_income, fmtUSD],
    ["TTM OCF", t.cfo && (bank ? { ...t.cfo, note: "银行口径：含贷款业务现金流" }
                                : t.cfo), fmtUSD],
    ["TTM FCF", bank ? null
      : { value: fcf, note: fcf != null
            ? ["OCF−资本开支", finLeaseNote(t.finance_lease, fcf)].filter(Boolean).join("；")
            : fcfGap(t) }, fmtUSD],
    ["TTM EPS", adj && t.eps_diluted && t.eps_diluted.value != null
      ? { ...t.eps_diluted, note: epsNote(t.eps_diluted) } : t.eps_diluted,
     (v) => "$" + v.toFixed(2)],
    ["TTM 净利率", { value: (niv != null && rev) ? niv / rev : null,
                    note: adj && rev ? `⚡ 剔除一次性后约 ${fmtPct(adj.ni / rev)}` : null },
     fmtPct],
  ];
  let shown = 0;
  for (const [k, item, fmt] of defs) {
    if (!item) continue;
    const tile = document.createElement("div");
    tile.className = "tile";
    const kd = document.createElement("div"); kd.className = "k"; kd.textContent = k;
    const vd = document.createElement("div"); vd.className = "v";
    vd.textContent = item.value != null ? fmt(item.value) : "—";
    tile.appendChild(kd); tile.appendChild(vd);
    const note = item.error || item.note;
    if (note) {
      const nd = document.createElement("div"); nd.className = "n";
      nd.textContent = note;                     // 宁缺勿错：口径注记原样展示
      tile.appendChild(nd);
    }
    box.appendChild(tile);
    if (item.value != null) shown++;
  }
  box.style.display = shown ? "grid" : "none";
}

// FCF 算不出来时说清楚缺的是哪一半、为什么
function fcfGap(t) {
  return [["经营现金流", t.cfo], ["资本开支", t.capex]]
    .filter(([, e]) => e && e.value == null && e.error)
    .map(([name, e]) => `${name}${e.error}`).join("；") || null;
}

// ---- 图 1：损益摘要（上金额 / 下利润率，共用时间轴）----
function renderIncome(d, labels) {
  const inc = d.income, m = inc.margins;
  const opt = baseOpt();
  opt.axisPointer = { link: [{ xAxisIndex: "all" }] };
  const seriesData = { "营收": inc.revenue, "营业成本": inc.cogs,
                       "运营费用": inc.opex, "净利润": inc.net_income };
  opt.tooltip.formatter = (ps) => {
    let html = `<b>${ps[0].axisValue}</b>`;
    for (const p of ps) {
      const pct = p.axisIndex === 1 || p.seriesName.includes("率") || p.seriesName.includes("YoY");
      const g = yoy(seriesData[p.seriesName], p.dataIndex, d.periods);
      html += `<br>${p.marker} ${p.seriesName}: ${pct ? fmtPct(p.value) : fmtUSD(p.value)}${fmtYoY(g)}`;
    }
    // 一次性/市值波动项污染净利 ≥20% 的期，hover 直接给明细
    const i = ps[0].dataIndex;
    const ni = d.income.net_income[i];
    const impact = oneoffImpact(d, i);
    if (ni && Math.abs(impact) >= Math.abs(ni) * 0.2) {
      html += `<br><span style="color:${C.s7}">⚡ 本期含大额一次性/投资项：</span>`;
      for (const cx of oneoffAt(d, i))
        if (!["interest_income", "interest_expense_nonop", "fx_gain", "other_nonop"].includes(cx.key))
          html += `<br>&nbsp;&nbsp;${esc(cx.label)}: ${cx.val >= 0 ? "+" : "−"}${fmtUSD(Math.abs(cx.val))}`;
    }
    return html;
  };
  // 利润率面板给足高度：太矮时 0-100% 的刻度会把 20-50% 的正常波段挤成一团
  opt.grid = [
    { left: 56, right: 20, top: 24, height: "42%" },
    { left: 56, right: 20, top: "58%", height: "28%" },
  ];
  opt.xAxis = [
    Object.assign(catAxis(labels), { gridIndex: 0, axisLabel: { show: false } }),
    Object.assign(catAxis(labels), { gridIndex: 1 }),
  ];
  opt.yAxis = [
    Object.assign(usdAxis(), { gridIndex: 0 }),
    // scale:true 让利润率轴贴合数据范围：GOOG 净利率被投资收益推到 94% 时，
    // 0-100% 固定刻度会把正常的 20-40% 区间压成一条线
    { type: "value", gridIndex: 1, scale: true,
      splitLine: { lineStyle: { color: C.border, opacity: .6 } },
      axisLabel: { color: C.muted, fontSize: 11, formatter: (v) => (v * 100).toFixed(0) + "%" } },
  ];
  const line = (name, data, color) => ({
    name, type: "line", data, xAxisIndex: 1, yAxisIndex: 1,
    lineStyle: { width: 2, color }, itemStyle: { color },
    symbol: "circle", symbolSize: 5, connectNulls: false,
  });
  // 调整后净利率：净利剔除一次性/投资项（按当期有效税率税后化，
  // eff = 税额/税前，越界回退 21% 法定税率）——GOOG 报表净利率被
  // +99B 浮盈推到 94% 时，这条虚线还原经营内核（~27%）
  const adjNet = inc.net_income.map((ni, i) => {
    const rev = inc.revenue[i];
    if (ni == null || !rev || !oneoffImpact(d, i)) return null;
    return (ni - oneoffAfterTax(d, i)) / rev;
  });
  const hasAdj = adjNet.some((v, i) =>
    v != null && m.net[i] != null && Math.abs(v - m.net[i]) > 0.01);

  // 整列为空的系列不画也不进图例（银行没有营业成本/毛利率，硬挂着会误导）
  // ⚡ 标记：一次性/投资项污染净利 ≥20% 的期，净利润柱顶加标（hover 有明细）
  const flags = inc.net_income.map((ni, i) =>
    ni && Math.abs(oneoffImpact(d, i)) >= Math.abs(ni) * 0.2 ? i : null)
    .filter(v => v !== null);
  const niBar = bar("净利润", inc.net_income, C.s4, {
    markPoint: {
      symbol: "circle", symbolSize: 1, silent: true,
      label: { show: true, formatter: "⚡", fontSize: 13, color: C.s7 },
      data: flags.map(i => ({ coord: [i, inc.net_income[i]],
                              symbolOffset: [0, -12] })),
    },
  });
  opt.series = [
    bar("营收", inc.revenue, C.s1),
    bar("营业成本", inc.cogs, C.s2),
    bar("运营费用", inc.opex, C.s3),
    niBar,
    line("毛利率", m.gross, C.s5),
    line("营业利润率", m.operating, C.s6),
    line("净利润率", m.net, C.s7),
    { name: "净利率(剔一次性)", type: "line", data: hasAdj ? adjNet : [],
      xAxisIndex: 1, yAxisIndex: 1, connectNulls: false,
      lineStyle: { width: 2, type: "dashed", color: C.s8 },
      itemStyle: { color: C.s8 }, symbol: "circle", symbolSize: 4 },
    // 营收 YoY 线默认藏在图例里（点图例开），财报前第一问是增速拐点
    { name: "营收 YoY%", type: "line",
      data: inc.revenue.map((_, i) => yoy(inc.revenue, i, d.periods)),
      xAxisIndex: 1, yAxisIndex: 1, connectNulls: false,
      lineStyle: { width: 2, color: C.s1 }, itemStyle: { color: C.s1 },
      symbol: "circle", symbolSize: 4 },
  ].filter(s => s.data.some(v => v != null));
  opt.legend.selected = { "营收 YoY%": false };
  // 对比票 overlay：只叠无量纲的比率线（利润率/YoY），绝对金额不混叠
  if (state.cmp && state.cmp.data) {
    const cd = state.cmp.data, ct = state.cmp.ticker;
    // 年度间距 365 天，窗口放宽到 183 天才能对上错位财年（AAPL 9月年结
    // vs NVDA 1月年结）；季度维持 45 天防止重复映射
    const win = d.freq === "annual" ? 183 : 45;
    const al = (arr) => alignCompare(d.periods, cd.periods, arr, win);
    const cmpLine = (name, arr, color) => ({
      name: `${name}(${ct})`, type: "line", data: al(arr),
      xAxisIndex: 1, yAxisIndex: 1, connectNulls: false,
      lineStyle: { width: 2, type: "dashed", color, opacity: .8 },
      itemStyle: { color, opacity: .8 }, symbol: "diamond", symbolSize: 4,
    });
    const cm = cd.income.margins;
    const cmpYoY = cd.income.revenue.map((_, i) =>
      yoy(cd.income.revenue, i, cd.periods));
    const cmpSeries = [
      cmpLine("毛利率", cm.gross, C.s5),
      cmpLine("营业利润率", cm.operating, C.s6),
      cmpLine("净利润率", cm.net, C.s7),
      cmpLine("营收 YoY%", cmpYoY, C.s1),
    ].filter(x => x.data.some(v => v != null));
    opt.series.push(...cmpSeries);
    opt.legend.selected[`营收 YoY%(${ct})`] = false;
  }
  mount("cIncome", opt);
}

// ---- 图 1b：每股与股本（上 EPS / 下稀释股本，共用时间轴）----
function renderEps(d, labels) {
  const inc = d.income;
  const card = $("epsCard");
  if (!inc.eps_diluted.some(v => v != null)) {
    card.style.display = "none";
    if (state.charts.cEps) { state.charts.cEps.dispose(); delete state.charts.cEps; }
    return;
  }
  card.style.display = "block";
  const opt = baseOpt();
  opt.axisPointer = { link: [{ xAxisIndex: "all" }] };
  opt.tooltip.formatter = (ps) => {
    let html = `<b>${ps[0].axisValue}</b>`;
    for (const p of ps) {
      if (p.seriesName === "稀释 EPS") {
        const g = yoy(inc.eps_diluted, p.dataIndex, d.periods);
        html += `<br>${p.marker} 稀释 EPS: ${p.value == null ? "—" : "$" + p.value.toFixed(2)}${fmtYoY(g)}`;
        // ADR：XBRL 是每普通股，补一个每 ADS 的折算，好和 Yahoo / 券商对数
        if (p.value != null && d.adr_ratio && d.adr_ratio !== 1)
          html += `<br>　（每普通股；1 ADS = ${d.adr_ratio} 股 → 每 ADS $${(p.value * d.adr_ratio).toFixed(2)}）`;
      } else {
        html += `<br>${p.marker} 稀释股本: ${p.value == null ? "—" : (p.value / 1e9).toFixed(2) + "B 股"}`;
      }
    }
    return html;
  };
  opt.grid = [
    { left: 56, right: 20, top: 24, height: "44%" },
    { left: 56, right: 20, top: "62%", height: "26%" },
  ];
  opt.xAxis = [
    Object.assign(catAxis(labels), { gridIndex: 0, axisLabel: { show: false } }),
    Object.assign(catAxis(labels), { gridIndex: 1 }),
  ];
  opt.yAxis = [
    // 柱轴必须包含 0：全负 EPS 票（RKLB）用 scale 会把零基线推出网格，
    // 柱形从面板顶边倒挂、越亏柱越长
    { type: "value", gridIndex: 0,
      min: (v) => Math.min(0, v.min), max: (v) => Math.max(0, v.max),
      splitLine: { lineStyle: { color: C.border, opacity: .6 } },
      axisLabel: { color: C.muted, fontSize: 11, formatter: (v) => "$" + v } },
    { type: "value", gridIndex: 1, scale: true,
      splitLine: { lineStyle: { color: C.border, opacity: .6 } },
      axisLabel: { color: C.muted, fontSize: 11,
                   formatter: (v) => v >= 1e9 ? (v / 1e9).toFixed(2) + "B"
                                              : (v / 1e6).toFixed(0) + "M" } },
  ];
  opt.series = [
    bar("稀释 EPS", inc.eps_diluted, C.s1),
    { name: "稀释股本", type: "line", data: inc.shares_diluted,
      xAxisIndex: 1, yAxisIndex: 1, connectNulls: false,
      lineStyle: { width: 2, color: C.s2 }, itemStyle: { color: C.s2 },
      symbol: "circle", symbolSize: 5 },
  ];
  mount("cEps", opt);
}

// ---- 一次性/营业外组件（SEC XBRL 有标准标签，罚款类覆盖较杂）----
const ONEOFF_LABELS = {
  equity_inv_gain: "股权投资公允价值变动", interest_income: "利息收入",
  interest_expense_nonop: "利息支出", fx_gain: "汇兑损益",
  other_nonop: "其他营业外", restructuring: "重组费用",
  impairment: "资产/商誉减值", litigation: "诉讼和解/罚金",
  disposal_gain: "业务处置损益",
  // 服务端只在它确实落在 other_nonop 行里、且不在股权投资损益里时才给值
  // （financials_service._private_equity_gain）——AMZN 的 Anthropic 重估
  private_equity_gain: "私募股权按可观察价上调",
};
// 支出性质的组件按报表口径取负号
const ONEOFF_SIGN = { interest_expense_nonop: -1, restructuring: -1,
                      impairment: -1, litigation: -1 };

function oneoffAt(d, i) {
  const out = [];
  for (const [k, arr] of Object.entries(d.oneoff || {})) {
    const v = arr[i];
    if (v == null || v === 0) continue;
    out.push({ key: k, label: ONEOFF_LABELS[k], val: (ONEOFF_SIGN[k] || 1) * v });
  }
  return out;
}

// 一次性/市值波动类（利息收支是经常性的，不算）对净利的污染程度
function oneoffImpact(d, i) {
  return oneoffAt(d, i)
    .filter(x => !["interest_income", "interest_expense_nonop", "fx_gain",
                   "other_nonop"].includes(x.key))
    .reduce((s, x) => s + x.val, 0);
}

// 一次性项的税后影响：按当期有效税率（税额/税前，越界回退 21% 法定税率）
// 税后化——调整后净利率虚线与 TTM 卡片共用同一口径
function oneoffAfterTax(d, i) {
  const imp = oneoffImpact(d, i);
  if (!imp) return 0;
  const pretax = d.income.pretax_income[i], tax = d.income.income_tax[i];
  let eff = 0.21;
  if (pretax && tax != null && pretax > 0)
    eff = Math.min(Math.max(tax / pretax, 0), 0.5);
  return imp * (1 - eff);
}

// ---- 图 2：利润瀑布 ----
function wfItems(d, i) {
  const inc = d.income;
  const v = (arr) => (arr && arr[i] != null) ? arr[i] : null;
  const rev = v(inc.revenue), cogs = v(inc.cogs), rnd = v(inc.rnd), sga = v(inc.sga),
        opex = v(inc.opex), op = v(inc.op_income), pretax = v(inc.pretax_income),
        tax = v(inc.income_tax), ni = v(inc.net_income);
  if (rev == null || ni == null) return null;
  const items = [{ name: "营收", val: rev, total: true }];
  let run = rev;
  const push = (name, delta) => { items.push({ name, val: delta, total: false }); run += delta; };
  if (cogs != null) push("营业成本", -cogs);
  if (rnd != null) push("研发", -rnd);
  if (sga != null) push("销售及管理", -sga);
  // 运营费用里未拆出的部分（有 opex 披露时对账出「其他运营费用」）
  if (opex != null) {
    const other = opex - (rnd || 0) - (sga || 0);
    // 银行没有「其他运营费用」概念：整块是非利息支出（薪酬/经纪/技术）
    const lbl = d.bank_format ? ((rnd || sga) ? "非利息支出(其他)" : "非利息支出")
                              : "其他运营费用";
    if (Math.abs(other) > Math.abs(rev) * 0.001) push(lbl, -other);
  }
  if (op != null) {
    const drift = op - run;
    if (Math.abs(drift) > Math.abs(rev) * 0.001) push("其他(经营)", drift);
    items.push({ name: "营业利润", val: op, total: true });
    run = op;
  }
  if (pretax != null) {
    const nonop = pretax - run;
    // 银行的税前桥接项主体是信贷损失拨备，不是「营业外」；没有营业利润这个小计时，
    // 没列出来的经营费用也在里面（CVX 的折旧和税费，JNJ 口径不一致而空着的销管）
    if (Math.abs(nonop) > Math.abs(rev) * 0.001)
      push(d.bank_format ? "拨备及其他" : op != null ? "营业外损益" : "其他费用及营业外", nonop);
    run = pretax;
  }
  if (tax != null) push("所得税", -tax);
  const drift = ni - run;
  // 没有税前利润这个小计时，营业外损益也在这一段里
  if (Math.abs(drift) > Math.abs(rev) * 0.001)
    push(pretax != null ? "其他(税后)" : op != null ? "其他(营业外+税后)" : "其他费用及营业外", drift);
  items.push({ name: "净利润", val: ni, total: true });
  return items;
}

function renderWaterfall(d, i) {
  const items = wfItems(d, i);
  // 营业外损益按 XBRL 组件拆解：投资损益主导时改紫色并在 hover 里列明细
  const nonoffComp = oneoffAt(d, i).filter(x =>
    ["equity_inv_gain", "interest_income", "interest_expense_nonop",
     "fx_gain", "other_nonop", "private_equity_gain"].includes(x.key));
  const eqv = nonoffComp.find(x => x.key === "equity_inv_gain");
  const pev = nonoffComp.find(x => x.key === "private_equity_gain");
  if (items) {
    for (const it of items) {
      if (it.name !== "营业外损益") continue;
      let comps = nonoffComp;
      // 私募重估是 other_nonop 行里的子项（服务端给值的前提就是 other_nonop 装得下它），
      // 单列出来就必须从 other_nonop 里扣掉，否则同一笔钱画两次（AMZN Q2'26 50.49B）
      if (pev)
        comps = comps.map(x => x.key !== "other_nonop" ? x
          : { ...x, label: "其他营业外（剔私募重估）", val: x.val - pev.val });
      // equity_inv_gain（附注级 tag）与 other_nonop（利润表「Other, net」行）
      // 可能是同一笔钱的两次标注：NVDA Q1 FY27 两者同为 ~$15.9B，直接并列
      // 会把同一笔拆成三行互相打架（+15.9 / +15.9 / 余项 −15.9）。判据取
      // 数据自身：余项恰好抵消 equity ⇒ other_nonop 含 equity，剔除后重算；
      // 股权收益单列成行的申报（余项≈0，NVDA Q2 FY27）不受影响。
      const other = comps.find(x => x.key === "other_nonop");
      const gap = it.val - comps.reduce((s, x) => s + x.val, 0);
      const tol = Math.max(Math.abs(it.val) * 0.02, 2e6);
      // |eqv| 必须显著大于容差：小额且本就单列的 equity（gap≈0）会让
      // |gap+eqv| 撞进容差、误触发去重，把正确的拆解改坏
      if (eqv && other && Math.abs(eqv.val) > tol &&
          Math.abs(gap + eqv.val) <= tol) {
        comps = comps
          .map(x => x.key !== "other_nonop" ? x
            : { ...x, label: pev ? "其他营业外（剔股权投资与私募重估）"
                                 : "其他营业外（剔股权投资）",
                val: x.val - eqv.val })
          .filter(x => x.key !== "other_nonop" || Math.abs(x.val) >= 1e6);
      }
      it.components = comps;
      it.unexplained = it.val - comps.reduce((s, x) => s + x.val, 0);
      const inv = (eqv ? eqv.val : 0) + (pev ? pev.val : 0);
      it.investmentDriven = !!(eqv || pev) && Math.abs(inv) > Math.abs(it.val) * 0.5;
    }
  }
  const el = $("cWaterfall");
  if (!items) {
    if (state.charts.cWaterfall) { state.charts.cWaterfall.dispose(); delete state.charts.cWaterfall; }
    el.innerHTML = '<div class="empty">该期损益科目不完整，无法绘制瀑布图</div>';
    return;
  }
  // 只在离开空态时清容器：图表活着时清 innerHTML 会把 ECharts 的画布拆下 DOM
  if (!state.charts.cWaterfall) el.innerHTML = "";
  const base = [], vis = [];
  let run = 0;
  for (const it of items) {
    if (it.total) { base.push(0); vis.push({ value: it.val, total: true }); run = it.val; }
    else {
      const lo = Math.min(run, run + it.val);
      base.push(lo); vis.push({ value: Math.abs(it.val), delta: it.val }); run += it.val;
    }
  }
  const opt = baseOpt();
  opt.tooltip.formatter = (ps) => {
    const p = ps.find(x => x.seriesIndex === 1);
    if (!p) return "";
    const it = items[p.dataIndex];
    let html = `<b>${it.name}</b><br>${it.total ? fmtUSD(it.val) : (it.val >= 0 ? "+" : "−") + fmtUSD(Math.abs(it.val))}`;
    if (it.components && it.components.length) {
      html += `<br><span style="color:${C.muted}">按 XBRL 组件拆解：</span>`;
      for (const cx of it.components)
        html += `<br>&nbsp;&nbsp;${esc(cx.label)}: ${cx.val >= 0 ? "+" : "−"}${fmtUSD(Math.abs(cx.val))}`;
      if (Math.abs(it.unexplained) > Math.abs(it.val) * 0.02)
        html += `<br>&nbsp;&nbsp;未拆解余项: ${it.unexplained >= 0 ? "+" : "−"}${fmtUSD(Math.abs(it.unexplained))}`;
      if (it.investmentDriven)
        html += `<br><span style="color:${C.s7}">◆ 投资损益主导（市值波动，非经营所得）</span>`;
    }
    return html;
  };
  opt.legend = { show: false };
  opt.grid.bottom = 40;
  opt.xAxis = catAxis(items.map(x => x.name));
  opt.xAxis.axisLabel.interval = 0;
  opt.xAxis.axisLabel.rotate = items.length > 7 ? 30 : 0;
  opt.yAxis = usdAxis();
  // stackStrategy "all"：默认 samesign 会让负基座+正可见段从 0 起画，
  // 亏损期（运行小计跨零）的悬空条会整个错位到零轴上方
  opt.series = [
    { type: "bar", stack: "wf", stackStrategy: "all", data: base,
      itemStyle: { color: "transparent" },
      emphasis: { itemStyle: { color: "transparent" } }, tooltip: { show: false }, barMaxWidth: 44 },
    { type: "bar", stack: "wf", stackStrategy: "all",
      data: vis.map((v, idx) => ({
        value: v.value,
        // 蓝=小计，橙=扣减，绿=增加，紫=投资损益主导的营业外项（市值波动）
        itemStyle: { color: v.total ? C.s1
                     : items[idx].investmentDriven ? C.s7
                     : (items[idx].val >= 0 ? C.s3 : C.s2),
                     borderRadius: 3 },
        label: {
          show: true, position: v.total ? "top" : (items[idx].val >= 0 && !v.total ? "top" : "bottom"),
          color: C.muted, fontSize: 11,
          formatter: () => v.total ? fmtUSD(items[idx].val)
                                   : (items[idx].val >= 0 ? "+" : "−") + fmtUSD(Math.abs(items[idx].val)),
        },
      })),
      barMaxWidth: 44 },
  ];
  mount("cWaterfall", opt);
}

// ---- 图 2b：各细分业务营收（独立异步加载，冷取数要逐份解析申报文件）----
const SEG_COLORS = [C.s1, C.s2, C.s3, C.s4, C.s5, C.s6, C.s7];
const OTHER_COLOR = "#7a7b88";

// 98%–102% 之间多给一位小数，免得写成「100%」
const pctOf = (r) => (r * 100).toFixed(Math.abs(r - 1) < 0.02 ? 1 : 0) + "%";

function segWarn(axis) {
  const parts = [state.segData && state.segData.warning, axis && axis.note].filter(Boolean);
  $("segWarn").textContent = parts.length ? "⚠ " + parts.join("；") : "";
  $("segWarn").style.display = parts.length ? "" : "none";
}

function renderSegments(axis) {
  segWarn(axis);
  const el = $("cSegments");
  if (state.charts.cSegments) { state.charts.cSegments.dispose(); delete state.charts.cSegments; }
  el.innerHTML = "";
  const labels = axis.periods.map(p => p.label);
  const pctMode = state.segMode === "pct";
  // 占比模式：各成员除以当期成员合计（含其他），回答 mix-shift；
  // 总营收线在占比下无意义，隐藏
  const rowSum = labels.map((_, i) => {
    let t = 0;
    for (const arr of axis.series) t += arr[i] || 0;
    if (axis.other) t += axis.other[i] || 0;
    return t || null;
  });
  const toPct = (arr) => arr.map((v, i) =>
    v != null && rowSum[i] ? v / rowSum[i] : null);
  const opt = baseOpt();
  const rawByName = {};
  axis.members.forEach((m, j) => { rawByName[m.label] = axis.series[j]; });
  if (axis.other) rawByName["其他"] = axis.other;
  opt.tooltip.formatter = (ps) => {
    let html = `<b>${esc(ps[0].axisValue)}</b>`;
    const i = ps[0].dataIndex;
    for (const p of [...ps].reverse()) {
      if (p.value == null) continue;
      if (p.seriesName === "总营收") {
        const mark = axis.derived[i] ? "（Q4=年度-前三季推导）" : "";
        html += `<br>${p.marker} 总营收: ${fmtUSD(p.value)}${mark}`;
        continue;
      }
      // 成员名源自申报文件（第三方数据），拼 HTML 前必须转义
      const raw = rawByName[p.seriesName] ? rawByName[p.seriesName][i] : null;
      const share = raw != null && rowSum[i] ? ` · 占 ${(raw / rowSum[i] * 100).toFixed(1)}%` : "";
      const g = yoy(rawByName[p.seriesName], i, axis.periods);
      html += `<br>${p.marker} ${esc(p.seriesName)}: ${fmtUSD(raw)}${share}${fmtYoY(g)}`;
    }
    // 分母是图上各项的合计，不是总营收；两者对不上时说清楚差多少
    if (axis.reconciled[i] === false && axis.total[i] && rowSum[i])
      html += `<br>⚠ 各项合计是总营收的 ${pctOf(rowSum[i] / axis.total[i])}`;
    return html;
  };
  // 图例一键隔离：点亮目标后按「反选」即单看一个分部
  opt.legend.selector = [{ type: "all", title: "全选" },
                         { type: "inverse", title: "反选" }];
  opt.xAxis = catAxis(labels);
  opt.yAxis = pctMode
    ? { type: "value", max: 1,
        splitLine: { lineStyle: { color: C.border, opacity: .6 } },
        axisLabel: { color: C.muted, fontSize: 11,
                     formatter: (v) => (v * 100).toFixed(0) + "%" } }
    : usdAxis();
  opt.series = axis.members.map((m, i) => ({
    name: m.label, type: "bar", stack: "seg",
    data: pctMode ? toPct(axis.series[i]) : axis.series[i],
    itemStyle: { color: SEG_COLORS[i % SEG_COLORS.length] },
    barMaxWidth: 30, emphasis: { focus: "series" },
  }));
  if (axis.other) {
    opt.series.push({ name: "其他", type: "bar", stack: "seg",
      data: pctMode ? toPct(axis.other) : axis.other,
      itemStyle: { color: OTHER_COLOR }, barMaxWidth: 30 });
  }
  if (!pctMode) {
    opt.series.push({ name: "总营收", type: "line", data: axis.total,
      lineStyle: { width: 2, type: "dashed", color: C.text },
      itemStyle: { color: C.text }, symbol: "circle", symbolSize: 5,
      connectNulls: false });
  }
  mount("cSegments", opt);
}

$("segMode").addEventListener("click", (e) => {
  const m = e.target.dataset.m;
  if (!m || m === state.segMode) return;
  state.segMode = m;
  for (const b of $("segMode").querySelectorAll("button"))
    b.classList.toggle("on", b.dataset.m === m);
  if (state.segData) {
    const cur = state.segData.axes.find(x => x.key === state.segAxis)
      || state.segData.axes[0];
    if (cur) renderSegments(cur);
  }
});

function renderSegAxisToggle(axes, active) {
  const seg = $("segAxis");
  seg.innerHTML = "";
  seg.style.display = axes.length > 1 ? "flex" : "none";
  for (const a of axes) {
    const b = document.createElement("button");
    b.textContent = a.label;
    b.classList.toggle("on", a.key === active);
    b.onclick = () => { state.segAxis = a.key; renderSegAxisToggle(axes, a.key); renderSegments(axes.find(x => x.key === a.key)); };
    seg.appendChild(b);
  }
}

function segEmpty(msg) {
  if (state.charts.cSegments) { state.charts.cSegments.dispose(); delete state.charts.cSegments; }
  $("segAxis").style.display = "none";
  $("cSegments").innerHTML = `<div class="empty">${""}</div>`;
  $("cSegments").firstChild.textContent = msg;
}

async function loadSegments(ticker, freq, years) {
  // 分部卡片用独立序号：主请求失败的新一轮不该作废仍然有效的在途分部
  // 响应，否则卡片会永久停在「加载中…」
  const seq = ++state.segSeq;
  state.segData = null;  // 加载窗口内点占比/金额不许渲染上一只票
  segEmpty("分部数据加载中…（冷启动要逐份解析 10-K/10-Q，约 10-60 秒）");
  concReset("集中度数据加载中…");  // 别让上一只股票的风险横幅挂在加载窗口里
  $("segWarn").style.display = "none";
  try {
    const res = await fetch(`/api/segments/${encodeURIComponent(ticker)}?freq=${freq}&years=${years}`);
    if (seq !== state.segSeq) return;
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.detail || `请求失败（HTTP ${res.status}）`);
    }
    const d = await res.json();
    if (seq !== state.segSeq) return;
    state.segData = d;
    // 有申报没读到、分项合计和总营收对不上：如实展示，别让缺柱看起来像没披露
    segWarn(null);
    if (d.axes.length) {
      // 记住用户上次选的轴；没有同名轴再回默认（业务线>经营分部>地区）
      const pick = d.axes.find(x => x.key === state.segAxis) || d.axes[0];
      renderSegAxisToggle(d.axes, pick.key);
      renderSegments(pick);
    } else {
      segEmpty("该公司没有可用的分部营收数据");
    }
    renderConcentration(d.concentration);
  } catch (e) {
    if (seq === state.segSeq) {
      segEmpty(e.message);
      // 瞬态失败不能说成「未披露集中度」——那是错误的肯定信号
      // 外国发行人没有 10-K/10-Q 是确定的「没有」，不是加载失败
      concReset((/外国发行人/.test(e.message) ? "集中度：" : "集中度数据加载失败：") + e.message);
    }
  }
}

// ---- 顶部一行：最近一次定价增发（424B 封面） ----
// 只展示事实，不把发行价画成关键价位：10-19 全样本回测显示它既不是压力位也不托底，
// 稳定的只有增发后整体跑输（分档与数字见 app/services/offering_service.py 文档）。EDGAR 数据一律走 textContent。
// ---- 一只票一页：顶部概况卡 (/api/ticker_card) ----
const tFail = (e) => (e.startsWith("取数失败") ? e : `取数失败：${e}`);   // scanner 的错误文字有的自带这四个字
// PE 分位表 + watchlist-scanner 最近一份报告 + ibkr 持仓快照，各块带自己的数据日期。
// SEC 申报摘要等外部文本一律 textContent，不进 innerHTML。
function tEl(tag, text, cls) {
  const e = document.createElement(tag);
  if (text != null) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}

function tRow(label, parts, src) {
  const row = tEl("div", null, "trow");
  row.appendChild(tEl("div", label, "tk"));
  const v = tEl("div");
  for (const p of parts) v.appendChild(typeof p === "string" ? document.createTextNode(p) : p);
  if (src) v.appendChild(tEl("span", src, "src"));
  row.appendChild(v);
  return row;
}

const tNum = (v, d = 1) => (v == null ? "—" : Number(v).toFixed(d));
const tSign = (v) => (v == null ? "—" : `${v > 0 ? "+" : ""}${Number(v).toFixed(1)}%`);

function renderTickerCard(d) {
  const box = $("tickerCard");
  box.textContent = "";
  const head = tEl("div", null, "chart-head");
  const h = tEl("div");
  h.appendChild(tEl("h2", `${d.ticker} 概况`));
  h.appendChild(tEl("div", "估值取自 Watchlist PE 表，技术面 / 申报取自 watchlist-scanner 最近一份报告，持仓取自 ibkr-portfolio 快照；每行标数据日期", "sub"));
  head.appendChild(h);
  box.appendChild(head);
  // 顶上一行为空不一定是"不在 watchlist"：PE 文件或 scanner 报告暂时缺失时也会空。
  // 只有后端明确说了不在表里 / 不在 scanner 里，才这么提示
  const notListed = (d.valuation && d.valuation.missing) || (d.scanner && d.scanner.missing);
  box.appendChild(tEl("div", d.status || (notListed
    ? "（这只票不在 watchlist 里，下面只有能取到的部分）"
    : "（顶上一行拼不出来：估值或 scanner 数据暂时没有，下面只有能取到的部分）"), "tstatus"));

  const v = d.valuation;
  if (v && !v.missing) {
    const fy = v.fy_labels || [];
    const parts = [];
    if (v.ttm_pe != null) {
      parts.push(tEl("b", `TTM ${tNum(v.ttm_pe)}x`));
      parts.push(`（10 年 P${v.r10 == null ? "—" : Math.round(v.r10)} / 3 年 P${v.r3 == null ? "—" : Math.round(v.r3)}${v.ttm_clean ? "，扣一次性项" : ""}）`);
    }
    else if (v.ttm_loss) parts.push(tEl("b", v.ttm_clean ? "TTM 扣一次性项后亏损" : "TTM 亏损"));
    else if (v.ttm_stale) parts.push(`TTM 没有当前值（上一次有效是 ${v.ttm_stale}）`);
    if (v.fy1_pe != null) parts.push(` · 本财年 ${tNum(v.fy1_pe)}x`);
    if (v.fy2_pe != null) {
      parts.push(" · ");
      parts.push(tEl("b", `下财年 ${tNum(v.fy2_pe)}x`));
      if (v.fy2_lo != null && v.fy2_hi != null) parts.push(`（区间 ${tNum(v.fy2_lo)}–${tNum(v.fy2_hi)}x${fy[1] ? "，" + fy[1] : ""}）`);
    }
    if (v.rev && (v.rev.up30 || v.rev.down30)) parts.push(` · 30 天预期上调 ${v.rev.up30 || 0} / 下调 ${v.rev.down30 || 0}`);
    box.appendChild(tRow("估值", parts, `PE 表 ${v.asof || ""}，收盘 ${v.px_date || ""}`));
  } else if (v && v.missing) {
    box.appendChild(tRow("估值", [v.missing], v.asof ? `PE 表 ${v.asof}` : ""));
  } else {
    box.appendChild(tRow("估值", ["没有（找不到 Watchlist PE 结果文件）"]));
  }

  const s = d.scanner;
  const when = s && s.generated_et ? `scanner ${s.mode === "open" ? "开盘" : "尾盘"} ${s.generated_et.slice(0, 16).replace("T", " ")} ET${s.manual ? "（手动）" : ""}` : "";
  if (s && !s.missing) {
    const tech = [tEl("b", `收 ${tNum(s.close, 2)}`), `（${tSign(s.change_pct)}，${s.as_of || ""}）`,
      ` · 20日线 ${tSign(s.vs_sma20_pct)} · 200日线 ${tSign(s.vs_sma200_pct)} · 距 52 周高 ${tSign(s.from_52w_high_pct)}`];
    box.appendChild(tRow("技术面", tech, when));
    const zone = [tEl("b", s.state_label || "—")];
    if (s.state_since) zone.push(`（自 ${s.state_since}）`);
    if (s.zone) zone.push(` · 价值区 ${s.zone[0]}–${s.zone[1]}`);
    if (s.zone && s.zone_dist_pct != null) zone.push(s.below_floor ? "，已破下沿" : (s.zone_dist_pct > 0 ? `，在上沿上方 ${tSign(s.zone_dist_pct)}` : "，在区内"));
    if (s.has_ticket) zone.push(" · 报告里有期权票");
    // 状态 / 日程 / 申报 / 内部人都来自同一份 scanner 报告，每行都标报告时间
    box.appendChild(tRow("状态", zone, when));
    box.appendChild(tRow("日程", [`财报 ${s.earnings || "未公布 / 没取到"} · 除息 ${s.exdiv || "未公布"}`], when));
    const evs = [];
    if (s.events_error) evs.push(tEl("span", tFail(s.events_error), "tev"));
    for (const e of s.events || []) {
      const line = tEl("span", null, "tev");
      line.appendChild(document.createTextNode(`${e.mark} ${e.form} ${(e.filed || "").slice(5)}：${e.labels}`));
      if (e.snippet) line.appendChild(document.createTextNode(` — ${e.snippet}`));
      if (e.url && /^https:\/\/www\.sec\.gov\//.test(e.url)) {
        line.appendChild(document.createTextNode(" "));
        const a = tEl("a", "原文");
        a.href = e.url; a.target = "_blank"; a.rel = "noopener";
        line.appendChild(a);
      }
      evs.push(line);
    }
    if (!evs.length) evs.push(s.events_note || "近 7 天没有要列的 8-K / 增发");
    box.appendChild(tRow("SEC 申报", evs, `近 7 天 · ${when}`));
    if (s.insider) {
      const i = s.insider;
      box.appendChild(tRow("内部人", [`近 ${i.window_days} 天公开市场买入 ${i.n_buyers} 人 ${i.n} 笔 ≈ ${fmtMoney(i.value)}，均价 ${tNum(i.avg_price, 2)}${i.cluster ? " · 多人买入" : ""}`], when));
    } else if (s.insider_error || s.insider_note) {
      box.appendChild(tRow("内部人", [s.insider_error ? tFail(s.insider_error) : s.insider_note], when));
    }
    if (s.vp) box.appendChild(tRow("筹码峰", [renderVP(s.vp)], "成交集中在哪（日线估算）；回测无支撑/阻力效果，别拿来选行权价"));
    if ((s.notes || []).length) box.appendChild(tRow("提示", s.notes.slice(0, 3).map((n) => tEl("span", n, "tev"))));
  } else if (s && s.missing) {
    box.appendChild(tRow("scanner", [s.missing], when));
  } else {
    box.appendChild(tRow("scanner", ["没有（找不到 latest-open / latest-close 报告）"]));
  }

  const hd = d.holdings;
  if (hd && hd.error) {
    box.appendChild(tRow("持仓", [hd.error]));
  } else if (hd) {
    const parts = [];
    if (hd.shares) parts.push(tEl("b", `正股 ${hd.shares}`), `（均价 ${tNum(hd.avg_cost, 2)}）`);
    for (const o of hd.options) {
      parts.push(tEl("span", `${o.qty < 0 ? "卖" : "买"} ${o.expiry} ${o.strike}${o.right} ×${Math.abs(o.qty)}`, "tev"));
    }
    if (!parts.length) parts.push("没有持仓");
    box.appendChild(tRow("持仓", parts, `两户合计，报表日期 ${hd.asof || "未知"}`
      + (hd.newer ? `（较旧的一户；另一户到 ${hd.newer}）` : "")));
  } else {
    box.appendChild(tRow("持仓", ["没有（未配置持仓快照目录 IBKR_DIR）"]));
  }
  box.style.display = "";
}

// 3/6/12 个月成交量分布：三列横向小直方图，高价在上。价值区内的档实色、POC 加深、
// 收盘所在档右侧标 ◀。数字全部来自 scanner (volprofile.py)，这里不另算。
// 只描述成交集中在哪：scanner 的回测 (watchlist 2011–26) 显示密集区不挡跌也不挡涨，
// 所以文案里不写支撑 / 阻力。
const VP_POS = { above: "上方", inside: "区内", below: "下方" };
function renderVP(vp) {
  const wrap = tEl("div", null, "vpwrap");
  for (const w of ["3M", "6M", "12M"]) {
    const p = vp[w];
    if (!p) continue;
    const col = tEl("div", null, "vpcol");
    col.appendChild(tEl("div", `${w}${p.partial ? "*" : ""} · POC ${tNum(p.poc, 2)}`, "vph"));
    col.appendChild(tEl("div", `价值区 ${tNum(p.val, 2)}–${tNum(p.vah, 2)}，收盘在${VP_POS[p.position] || "—"}`, "vps"));
    const n = p.shares.length, step = (p.high - p.low) / n;
    const mx = Math.max(...p.shares);
    // POC 档按 scanner 给的 poc 价反推，不用 shares 里取最大：shares 已四舍五入到 5 位，
    // 并列时 indexOf 会挑到更低的档
    const row = (x) => Math.min(n - 1, Math.max(0, Math.floor((x - p.low) / step)));
    const poc = row(p.poc);
    const at = row(p.close);
    col.appendChild(tEl("div", tNum(p.high, 2), "vpax"));
    const bars = tEl("div", null, "vpbars");
    for (let i = n - 1; i >= 0; i--) {
      const mid = p.low + step * (i + 0.5);
      const row = tEl("div", null, "vprow");
      const bar = tEl("div", null, "vpbar" + (i === poc ? " poc" : mid >= p.val && mid <= p.vah ? " va" : ""));
      bar.style.width = `${(p.shares[i] / mx) * 100}%`;
      row.appendChild(bar);
      if (i === at) row.appendChild(tEl("span", "◀", "vpnow"));
      bars.appendChild(row);
    }
    col.appendChild(bars);
    col.appendChild(tEl("div", tNum(p.low, 2), "vpax"));
    const z = [];
    if (p.dense_below) z.push(`下方密集区 ${tNum(p.dense_below.lo, 2)}–${tNum(p.dense_below.hi, 2)}`);
    if (p.dense_above) z.push(`上方密集区 ${tNum(p.dense_above.lo, 2)}–${tNum(p.dense_above.hi, 2)}`);
    if (z.length) col.appendChild(tEl("div", z.join(" · "), "vps"));
    wrap.appendChild(col);
  }
  return wrap;
}

async function loadTickerCard(ticker) {
  const seq = ++state.cardSeq;
  const box = $("tickerCard");
  box.style.display = "none";
  try {
    const res = await fetch(`/api/ticker_card/${encodeURIComponent(ticker)}`);
    if (seq !== state.cardSeq) return;
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const d = await res.json();
    if (seq !== state.cardSeq) return;
    renderTickerCard(d);
  } catch (e) {
    if (seq !== state.cardSeq) return;
    state.cardsFor = null;
    box.textContent = "概况卡加载失败：" + e.message;
    box.style.display = "";
  }
}

async function loadOffering(ticker) {
  const seq = ++state.offSeq;
  const box = $("offerLine");
  box.style.display = "none";
  box.textContent = "";
  try {
    const res = await fetch(`/api/offering/${encodeURIComponent(ticker)}`);
    if (seq !== state.offSeq) return;
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.detail || `请求失败（HTTP ${res.status}）`);
    }
    const d = await res.json();
    if (seq !== state.offSeq) return;
    renderOffering(d);
  } catch (e) {
    if (seq !== state.offSeq) return;
    state.cardsFor = null;
    box.textContent = "定价增发信息加载失败：" + e.message;
    box.style.display = "";
  }
}

// 增发行用万/亿单位；与内部人卡片的 fmtShares（千分位整数）、全局 fmtUSD（M/B）口径不同
function fmtSharesCn(n) {
  if (!n) return null;
  return n >= 1e8 ? `${(n / 1e8).toFixed(2)} 亿股` : `${Math.round(n / 1e4).toLocaleString()} 万股`;
}

function fmtUsdCn(v) {
  return v >= 1e8 ? `$${(v / 1e8).toFixed(2).replace(/\.?0+$/, "")} 亿` : `$${Math.round(v / 1e4).toLocaleString()} 万`;
}

// ATM 额度：只数新开的（修订、续展都不算一次；只有这两种时也要说），悬停列出全部。
// 申报日收盘只是参考价——ATM 按市价陆续卖出，成交价看定期报告（atm_sales）
function atmSummary(list) {
  if (!list.length) return null;
  const fresh = list.filter(a => !a.amendment && !a.rollover);
  const size = (a) => a.usd ? `上限 ${fmtUsdCn(a.usd)}` : a.shares ? `上限 ${fmtSharesCn(a.shares)}` : "额度未注明";
  const ref = (a) => a.close == null ? "" : a.close_src === "封面"
    ? `，封面前收盘 ${a.close_date.slice(5)} $${Number(a.close).toFixed(2)}`
    : `，申报日收盘 $${Number(a.close).toFixed(2)}（参考）`;
  const sold = {};
  for (const a of list) if (a.prior_date && a.prior_sold_usd) sold[a.prior_date] = a.prior_sold_usd;
  const line = (a) => a.amendment ? "修订既有额度"
    : a.rollover ? `旧额度续展（${size(a)}）${ref(a)}`
    : `${size(a)}${sold[a.date] ? `，后实卖 ${fmtUsdCn(sold[a.date])}` : ""}${ref(a)}`;
  const nRoll = list.filter(a => a.rollover).length;
  const title = list.map(a => `${a.date}  ${line(a)}`).join("\n");
  if (!fresh.length) {
    const roll = list.filter(a => a.rollover && !a.amendment).length;
    const kinds = [[roll, "旧额度续展"], [list.length - roll, "修订"]]
      .filter(([n]) => n).map(([n, what]) => `${n} 次${what}`).join("、");
    return { fresh: false, title, url: list[0].url,
             text: `没有新开 ATM 额度，有 ${kinds}，最近一次 ${list[0].date}` };
  }
  const last = fresh[0];
  return {
    fresh: true, title,
    text: `${fresh.length} 次 ATM 额度${nRoll ? `（另 ${nRoll} 次旧额度续展）` : ""}，最近新额度 ${last.date} ${size(last)}`,
    url: last.url,
  };
}

// ATM 实际成交（定期报告附注 + 之后的 8-K 完成公告），服务端已按卖出窗口时间排好
function saleWhat(e) {
  return e.kind === "collar"
    ? `领口远期 ${fmtSharesCn(e.shares)}，价格区间 $${e.avg_price.toFixed(2)}${e.avg_high ? "–" + e.avg_high.toFixed(2) : ""}（交割时定）`
    : `卖出 ${fmtSharesCn(e.shares)}，均价 $${e.avg_price.toFixed(2)}`
      + (e.proceeds_kind === "net" ? "（净收入口径，已扣佣金）" : "");
}

function saleWindow(e) {
  if (!e.window_start) return e.window_end ? `截至 ${e.window_end}` : "期间不详";
  const end = e.window_end || "";
  return `${e.window_start} → ${end.slice(0, 4) === e.window_start.slice(0, 4) ? end.slice(5) : end}`;
}

function saleProgram(e) {
  if (!e.program_date) return "";
  const amt = e.program_usd ? fmtUsdCn(e.program_usd) : "";
  return e.program_rollover ? `续展余额 ${amt}` : `${e.program_date.slice(0, 7)} 协议 ${amt}`;
}

function renderOffering(d) {
  const box = $("offerLine");
  box.textContent = "";
  const add = (text, tag = "span", cls = "") => {
    const n = document.createElement(tag);
    n.textContent = text;
    if (cls) n.className = cls;
    box.appendChild(n);
    return n;
  };
  const o = d.offering;
  const atm = atmSummary(d.atm_programs || []);
  const link = (text, href) => {
    const a = add(text, "a");
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener";
  };
  const sales = d.atm_sales && d.atm_sales.entries.length ? d.atm_sales.entries : [];
  const addAtm = (prefix) => {
    const n = add(prefix + atm.text + " · ");
    n.title = atm.title;
    link("最近一份", atm.url);
    const lastSale = [...sales].reverse().find(e => e.kind !== "collar");
    if (lastSale) {
      add(" · 最近一笔实际成交：");
      add(`${saleWindow(lastSale)} ${saleWhat(lastSale)}`, "b");
    } else if (d.atm_sales && d.atm_sales.report) {
      add(" · 实际成交见 ");
      link(`${d.atm_sales.report.form}（${d.atm_sales.report.report_date}）`, d.atm_sales.report.url);
    }
  };
  // 按时间列出每一笔：卖出窗口 · 所属协议 · 股数与均价 · 来源
  const addSalesList = () => {
    if (!sales.length) return;
    const box2 = document.createElement("div");
    box2.className = "offer-sales";
    const head = document.createElement("div");
    head.className = "muted";
    head.textContent = "ATM 实际成交（按时间；均价取原文，没写的用收入 ÷ 股数）";
    box2.appendChild(head);
    for (const e of sales) {
      const row = document.createElement("div");
      const t = document.createElement("span");
      t.className = "win";
      t.textContent = saleWindow(e);
      row.appendChild(t);
      const prog = saleProgram(e);
      row.appendChild(document.createTextNode(prog ? ` · ${prog} · ` : " · "));
      const w = document.createElement("b");
      w.textContent = saleWhat(e);
      row.appendChild(w);
      row.appendChild(document.createTextNode(" · "));
      const a = document.createElement("a");
      a.href = e.source_url;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = `${e.source_form} ${e.source_date}`;
      row.appendChild(a);
      box2.appendChild(row);
    }
    box.appendChild(box2);
  };
  const none = `近 ${d.lookback_years} 年${d.unread ? "读到的招股书里" : ""}没有定价增发`;
  if (!o && atm) {
    add(`${none}；${atm.fresh ? "开过 " : ""}`);
    addAtm("");
    add("ATM 按市价陆续卖出：申报日价格不是成交价，以定期报告为准", "span", "tag");
  } else if (!o) {
    add(`${none}，也没有开 ATM（发债、员工计划不计）`);
  } else {
    const price = Number(o.price).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
    add(d.unread ? `更新的 ${d.unread} 份招股书没读到，读到的最近一次定价增发 ` : "最近定价增发 ");
    add(`${o.date} · $${price}`, "b");
    const parts = [o.date_kind === "定价日" ? null : `（${o.date_kind}）`, o.who_label, fmtSharesCn(o.shares)];
    if (o.discount_pct != null)
      parts.push(`较前收 ${o.discount_pct > 0 ? "+" : "−"}${Math.abs(o.discount_pct).toFixed(1)}%`);
    if (o.block) parts.push("大宗（承销商买入价）");
    if (o.concurrent_buyback) parts.push("含公司同步回购");
    add(" · " + parts.filter(Boolean).join(" · ") + " · ");
    const a = add(o.form, "a");
    a.href = o.url;
    a.target = "_blank";
    a.rel = "noopener";
    if (atm) addAtm(atm.fresh ? " · 之后又开过 " : " · 之后");
    // 三档：≤30 个交易日（承销商稳定期）提示不托底；≤120 提示仍在跑输窗口；之后只说不是压力/支撑位
    const tag = add(o.stabilizing
      ? `发行后第 ${o.trading_days_since} 个交易日：发行价不托底（前 30 日跌破反而多约 6pp），120 日平均跑输约 9pp`
      : o.drift_window
        ? `发行价不是压力/支撑位；增发后 120 日平均跑输约 9pp（现为第 ${o.trading_days_since} 个交易日）`
        : "发行价不是压力/支撑位（2015–25 全样本 4,058 笔）", "span", "tag");
    tag.title = "2015–2025 美股包销/定向增发 4,058 笔，对照同一只股票次日涨跌幅相近的随机日：\n" +
      "· 前 30 个交易日收盘跌破发行价 77.6% vs 71.8%（+5.8pp，95% CI +4.0~+7.5）\n" +
      "· 120 日超额收益差 −8.7pp（95% CI −11.7~−5.5），250 日 −16.7pp\n" +
      "交易日按工作日计、不扣节假日；ATM 不在样本内";
  }
  if (d.warning) add("　⚠ " + d.warning);
  addSalesList();
  box.style.display = "";
}

// ---- 图 2c：客户与供应商集中度 ----
function concReset(msg) {
  if (state.charts.cConcTrend) { state.charts.cConcTrend.dispose(); delete state.charts.cConcTrend; }
  $("concBanner").style.display = "none";
  $("cConcTrend").style.display = "none";
  const tableEl = $("concTable");
  tableEl.textContent = "";
  if (msg) {
    const d = document.createElement("div");
    d.className = "conc-empty";
    d.textContent = msg;
    tableEl.appendChild(d);
  }
}

function renderConcentration(c) {
  const banner = $("concBanner"), trendEl = $("cConcTrend"), tableEl = $("concTable");
  concReset(null);
  if (!c || !c.latest || !c.latest.length) {
    concReset("该公司未在 XBRL 中披露集中度风险数据（通常意味着没有单一客户占营收 ≥10%）。");
    return;
  }
  // 风险横幅：只看「占营收」基准的客户集中度，别的基准不冒充营收风险；
  // 群体口径（前N大合计/某地区客户）用「合计」措辞，不冒充单一客户
  banner.style.display = "block";
  const agg = c.risk.aggregate ? "（合计口径）" : "";
  banner.className = "conc-banner " +
    (c.risk.level === "stale" ? "low" : c.risk.level);
  banner.textContent = c.risk.level === "stale"
    ? `最近一次集中度披露在 ${c.risk.last_end}，此后的申报未再披露（通常意味着不再有 ≥10% 的集中）；下表为历史披露。`
    : c.risk.level === "high"
      ? `高度集中风险：${c.risk.top_party}${agg} 占营收 ${c.risk.top_pct}%，失去该客户将构成重大事件。`
      : c.risk.level === "medium"
        ? `中度集中：${c.risk.top_party}${agg} 占营收 ${c.risk.top_pct}%。`
        : "未披露占营收 ≥10% 的单一客户；下表为应收款/供应商等其他基准的集中度披露。";
  // 趋势：营收基准的单一客户合计（年度），≥2 期才画；披露空窗年份
  // 补 null 点断线呈现，不把跨年空档压成相邻点
  if (c.trend.length >= 2) {
    const tr = [];
    for (let i = 0; i < c.trend.length; i++) {
      if (i > 0) {
        const prevY = +c.trend[i - 1].end.slice(0, 4);
        const curY = +c.trend[i].end.slice(0, 4);
        for (let y = prevY + 1; y < curY; y++)
          tr.push({ label: "'" + String(y).slice(2), sum: null, count: null });
      }
      tr.push(c.trend[i]);
    }
    trendEl.style.display = "block";
    const opt = baseOpt();
    opt.legend = { show: false };
    opt.grid = { left: 56, right: 20, top: 28, bottom: 28 };
    opt.tooltip.formatter = (ps) => {
      const p = ps[0]; const t = tr[p.dataIndex];
      if (t.sum == null) return `<b>${esc(t.label)}</b><br>该年度未披露单一客户集中度`;
      return `<b>${esc(t.label)}</b><br>${p.marker} 重大单一客户合计占营收: ${t.sum}%（${t.count} 家）`;
    };
    opt.xAxis = catAxis(tr.map(t => t.label));
    opt.yAxis = { type: "value",
      splitLine: { lineStyle: { color: C.border, opacity: .6 } },
      axisLabel: { color: C.muted, fontSize: 11, formatter: (v) => v + "%" } };
    opt.series = [{
      type: "line", data: tr.map(t => t.sum), connectNulls: false,
      lineStyle: { width: 2, color: C.s1 }, itemStyle: { color: C.s1 },
      symbol: "circle", symbolSize: 6,
      areaStyle: { color: C.s1, opacity: .12 },
      label: { show: true, position: "top", color: C.muted, fontSize: 11,
               formatter: (p) => tr[p.dataIndex].count != null ? `${tr[p.dataIndex].count} 家` : "" },
    }];
    mount("cConcTrend", opt);
  }
  // 明细表透视（textContent 构建，成员名来自申报文件）：
  // 同一对手方的多基准并成一行，客户/供应商优先，地域/资产折叠
  const PRIMARY = ["客户", "供应商", "信用", "贷款人", "再保险"];
  const groups = new Map();
  for (const r of c.latest) {
    const k = r.party + "|" + r.type;
    if (!groups.has(k)) groups.set(k, { party: r.party, type: r.type,
                                        aggregate: r.aggregate, cells: [] });
    groups.get(k).cells.push(r);
  }
  const revPct = (g) => Math.max(0, ...g.cells.filter(x => x.benchmark === "营收")
                                              .map(x => x.pct));
  const allPct = (g) => Math.max(...g.cells.map(x => x.pct));
  const rows = [...groups.values()].sort((a, b) => {
    const pa = PRIMARY.indexOf(a.type), pb = PRIMARY.indexOf(b.type);
    const oa = pa < 0 ? 99 : pa, ob = pb < 0 ? 99 : pb;
    if (oa !== ob) return oa - ob;
    return (revPct(b) - revPct(a)) || (allPct(b) - allPct(a));
  });
  const primary = rows.filter(g => PRIMARY.includes(g.type));
  const secondary = rows.filter(g => !PRIMARY.includes(g.type));

  function buildTable(list) {
    const tbl = document.createElement("table");
    tbl.className = "conc";
    const head = tbl.createTHead().insertRow();
    for (const h of ["交易对手", "类型", "占比（按基准）", "期间"]) {
      const th = document.createElement("th");
      th.textContent = h;
      head.appendChild(th);
    }
    const body = tbl.createTBody();
    for (const g of list) {
      const tr = body.insertRow();
      tr.insertCell().textContent = g.party + (g.aggregate ? "（合计）" : "");
      const tdType = tr.insertCell();
      const tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = g.type;
      tdType.appendChild(tag);
      const tdP = tr.insertCell();
      g.cells.sort((a, b) => (b.benchmark === "营收") - (a.benchmark === "营收")
                             || b.pct - a.pct);
      g.cells.forEach((r, i) => {
        if (i) tdP.appendChild(document.createTextNode("　"));
        const sp = document.createElement("span");
        sp.className = "pct";
        const range = r.pct_lo != null ? `${r.pct_lo}–${r.pct}` : `${r.pct}`;
        const latestEnd = g.cells.reduce((x, y) => x.end >= y.end ? x : y).end;
        sp.textContent = `占${r.benchmark} ${range}%`
          + (r.end !== latestEnd ? `（截至 ${r.end}）` : "");
        const risky = r.type === "客户" && r.benchmark === "营收";
        sp.style.color = risky && r.pct >= 30 ? css("--err")
          : risky && r.pct >= 10 ? "#e0a63f" : "";
        tdP.appendChild(sp);
      });
      const latestCell = g.cells.reduce((x, y) => x.end >= y.end ? x : y);
      const sp = latestCell.annual ? "年度" : latestCell.days <= 120 ? "单季" : "YTD";
      tr.insertCell().textContent = `截至 ${latestCell.end}（${sp}）`;
    }
    return tbl;
  }

  if (primary.length) tableEl.appendChild(buildTable(primary));
  if (secondary.length) {
    const det = document.createElement("details");
    det.className = "fold";
    const sum = document.createElement("summary");
    sum.textContent = `地域与其他分布（${secondary.length} 项）`;
    det.appendChild(sum);
    det.appendChild(buildTable(secondary));
    tableEl.appendChild(det);
  }
}

// IFRS 发行人整列没有对应科目的系列：图例直接写「缺」，否则 TSM 的现金与债务图只有现金柱、
// 图例里的「总债务」看着像零负债（它的债主要是公司债，现有规则不认）
const gapName = (d, name, label) =>
  (d.gaps || []).includes(label) ? `${name}（缺：IFRS 无对应科目）` : name;

// ---- 在手订单与预收款：上栏余额、下栏同比（同比由服务端按全部历史算，窗口第一年也有数）----
const fmtSignPct = (v) => `${v >= 0 ? "+" : ""}${(v * 100).toFixed(1)}%`;
// companyfacts 不收带维度的数（AMZN、ISRG 的在手订单、MA 的预收款），缺了就去各期申报里补。
// 和分部营收共用同一批申报，服务端按 ticker 加锁，不会重复下载
async function loadBacklog(d, labels, ticker, freq, years) {
  const card = $("backlogCard");
  if (!card || !d.backlog_incomplete) return;
  const mark = (msg) => {
    if (!d.backlog) return;        // 卡片本来就没显示，不为一句提示把它撑出来
    const el = $("backlogNote");
    el.textContent = [d.backlog.note, msg].filter(Boolean).join("。");
    el.style.display = "block";
  };
  mark("正在翻各期申报原文找缺的数…");
  try {
    const res = await fetch(`/api/backlog/${encodeURIComponent(ticker)}?freq=${freq}&years=${years}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const body = await res.json();
    if (state.data !== d) return;  // 已经切到别的票
    d.backlog = body.backlog;      // CSV 也读这里
    renderBacklog(d, labels);
    if (state.charts.cBacklog) { state.charts.cBacklog.group = "sync"; echarts.connect("sync"); }
  } catch (e) {
    if (state.data === d) mark("各期申报原文没读到，缺的数可能其实有披露");
  }
}
const deferredName = (b) => b.deferred_basis === "current" ? "预收款(仅一年内)" : "预收款";
function renderBacklog(d, labels) {
  const card = $("backlogCard");
  if (!card) return;               // 部署过渡期：旧缓存的 HTML 配新 JS
  const b = d.backlog;
  if (!b) {
    card.style.display = "none";
    if (state.charts.cBacklog) { state.charts.cBacklog.dispose(); delete state.charts.cBacklog; }
    return;
  }
  card.style.display = "block";
  const has = (a) => a.some((v) => v != null);
  const last = labels.length - 1;
  const box = $("backlogTiles");
  box.textContent = "";
  const tile = (k, v, n) => {
    const el = tEl("div", "", "tile");
    el.append(tEl("div", k, "k"), tEl("div", v, "v"));
    if (n) el.append(tEl("div", n, "n"));
    box.append(el);
  };
  const yoyNote = (v) => v == null ? "" : `同比 ${fmtSignPct(v)}`;
  if (b.rpo[last] != null) {
    tile(`在手订单 ${labels[last]}`, fmtUSD(b.rpo[last]), yoyNote(b.rpo_yoy[last]));
    if (b.rpo_to_revenue != null)
      tile("相当于近 12 个月营收", b.thin ? fmtPct(b.rpo_to_revenue) : `${b.rpo_to_revenue.toFixed(2)} 倍`, "在手订单 ÷ 营收");
  }
  if (b.deferred[last] != null)
    tile(`${deferredName(b)} ${labels[last]}`, fmtUSD(b.deferred[last]), yoyNote(b.deferred_yoy[last]));
  if (b.revenue_yoy[last] != null)
    tile(`营收同比 ${labels[last]}`, fmtSignPct(b.revenue_yoy[last]), "对照");
  // 「不能代表需求」用醒目的黄底；只是说明少画了什么的用灰底
  $("backlogNote").className = `conc-banner ${b.thin ? "medium" : "low"}`;
  $("backlogNote").textContent = b.note ? `${b.thin ? "⚠ " : ""}${b.note}` : "";
  $("backlogNote").style.display = b.note ? "block" : "none";

  const opt = baseOpt();
  opt.axisPointer = { link: [{ xAxisIndex: "all" }] };
  opt.tooltip.formatter = (ps) => {
    const i = ps[0].dataIndex;
    const row = (name, v, g) => v == null ? "" : `<br>${name}: ${fmtUSD(v)}${fmtYoY(g)}`;
    return `<b>${ps[0].axisValue}</b>`
      + (has(b.rpo) && b.rpo[i] == null ? "<br>在手订单: 没有数据" : row("在手订单", b.rpo[i], b.rpo_yoy[i]))
      + row(deferredName(b), b.deferred[i], b.deferred_yoy[i])
      + row("营收", d.income.revenue[i], b.revenue_yoy[i]);
  };
  opt.grid = [
    { left: 56, right: 20, top: 24, height: "44%" },
    { left: 56, right: 20, top: "60%", height: "24%" },
  ];
  opt.xAxis = [
    Object.assign(catAxis(labels), { gridIndex: 0, axisLabel: { show: false } }),
    Object.assign(catAxis(labels), { gridIndex: 1 }),
  ];
  opt.yAxis = [
    Object.assign(usdAxis(), { gridIndex: 0 }),
    { type: "value", gridIndex: 1, splitNumber: 3,
      splitLine: { lineStyle: { color: C.border, opacity: .6 } },
      axisLabel: { color: C.muted, fontSize: 11, formatter: (v) => (v * 100).toFixed(0) + "%" } },
  ];
  const line = (name, data, color, type = "solid") => ({
    name, type: "line", data, xAxisIndex: 1, yAxisIndex: 1, connectNulls: false,
    lineStyle: { width: 2, color, type }, itemStyle: { color }, symbol: "circle", symbolSize: 5 });
  opt.series = [
    bar("在手订单", b.rpo, C.s1),
    bar(deferredName(b), b.deferred, C.s3),
    // 有在手订单时下栏只比它和营收；没有才改比预收款，三条线挤在一起看不清
    has(b.rpo) ? line("在手订单同比", b.rpo_yoy, C.s1) : line("预收款同比", b.deferred_yoy, C.s3),
    line("营收同比", b.revenue_yoy, C.s2, "dashed"),
  ].filter((s) => has(s.data));
  mount("cBacklog", opt);
}

// ---- 图 3：现金与债务 ----
function renderBalance(d, labels) {
  const b = d.balance;
  const opt = baseOpt();
  opt.xAxis = catAxis(labels);
  opt.yAxis = usdAxis();
  opt.series = [
    bar("现金及等价物", b.cash, C.s1),
    bar(gapName(d, "有价证券", "有价证券"), b.securities, C.s2),
    bar(gapName(d, "总债务", "总债务"), b.total_debt, C.s3),
  ];
  mount("cBalance", opt);
}

// ---- 图 4：现金流·股东回报·股权激励（流出取负画到零轴下方）----
function renderCashflow(d, labels) {
  const cf = d.cashflow;
  // 银行格式服务端不出扣除线、页面也没有 TTM FCF 卡片：副标题里指向它们的半句跟着藏。
  // 判空：部署过渡期浏览器可能拿旧缓存的 HTML 配新 JS，没有这个元素也不能报错
  const flNote = $("cfFlNote");
  if (flNote) flNote.style.display = d.bank_format ? "none" : "";
  const OUT = ["资本开支", "回购", "分红"];
  const opt = baseOpt();
  opt.tooltip.formatter = (ps) => {
    let html = `<b>${ps[0].axisValue}</b>`;
    for (const p of ps) {
      const raw = OUT.includes(p.seriesName) && p.value != null ? -p.value : p.value;
      html += `<br>${p.marker} ${p.seriesName}: ${fmtUSD(raw)}`;
    }
    // 股东回报与 SBC 相对 FCF 的比例——回购是不是 FCF 付得起、激励有多重
    const i = ps[0].dataIndex;
    const fcf = cf.fcf[i], ret = (cf.buyback[i] || 0) + (cf.dividends[i] || 0);
    // FCF 为负时没有「占几成」可言，只说付不起
    const ofFcf = (v) => fcf > 0 ? ` = FCF 的 ${(v / fcf * 100).toFixed(0)}%` : "，FCF 为负";
    if (fcf && ret) html += `<br><span style="color:${C.muted}">股东回报(回购+分红) ${fmtUSD(ret)}${ofFcf(ret)}</span>`;
    if (fcf > 0 && cf.sbc[i]) html += `<br><span style="color:${C.muted}">SBC${ofFcf(cf.sbc[i])}</span>`;
    const flp = (cf.finance_lease_principal || [])[i];
    if ((cf.fcf_less_finance_lease || [])[i] != null && flp != null)
      html += `<br><span style="color:${C.muted}">融资租赁本金 ${fmtUSD(flp)}（筹资活动流出，不在资本开支里）</span>`;
    return html;
  };
  opt.xAxis = catAxis(labels);
  opt.yAxis = usdAxis();
  const negBar = (name, arr, color) =>
    bar(name, arr.map(v => v == null ? null : -v), color,
        { itemStyle: { color, borderRadius: [0, 0, 3, 3] } });
  opt.series = [
    bar("经营现金流", cf.ocf, C.s1),
    bar("自由现金流", cf.fcf, C.s2),
    negBar("资本开支", cf.capex, C.s3),
    negBar("回购", cf.buyback, C.s4),
    negBar("分红", cf.dividends, C.s5),
    { name: gapName(d, "SBC(股权激励)", "SBC"), type: "line", data: cf.sbc,
      lineStyle: { width: 2, type: "dashed", color: C.s6 },
      itemStyle: { color: C.s6 }, symbol: "circle", symbolSize: 5,
      connectNulls: false },
    // 与损益图「净利率(剔一次性)」同色同线型：红虚线=调整后口径。服务端不满足
    // 门槛时整列 null，被下面的过滤器拿掉、也不进图例
    { name: "FCF(扣融资租赁本金)", type: "line", data: cf.fcf_less_finance_lease || [],
      lineStyle: { width: 2, type: "dashed", color: C.s8 },
      itemStyle: { color: C.s8 }, symbol: "circle", symbolSize: 5,
      connectNulls: false },
  ].filter(s => s.data.some(v => v != null));
  mount("cCashflow", opt);
}

// ---- 图 5：内部人交易（SEC Form 4）----
// 图上只画四类；其余（扣税/行权/授予/赠与/员工购股/其他）只进表格
const INS_KIND = {
  buy:       { label: "公开市场买入", color: C.s3, symbol: "triangle", rotate: 0, hollow: false },
  private:   { label: "私募/认购", color: C.s7, symbol: "diamond", rotate: 0, hollow: true },
  sell:      { label: "自主卖出", color: C.s8, symbol: "triangle", rotate: 180, hollow: false },
  sell_plan: { label: "10b5-1 计划卖出", color: C.muted, symbol: "triangle", rotate: 180, hollow: true },
  espp:      { label: "员工购股计划", color: C.muted },
  tax:       { label: "扣税", color: C.muted },
  exercise:  { label: "行权/转换", color: C.muted },
  grant:     { label: "授予", color: C.muted },
  gift:      { label: "赠与", color: C.muted },
  other:     { label: "其他", color: C.muted },
};
const INS_MARKED = ["buy", "private", "sell", "sell_plan"];
// 明细表的筛选按钮（可多选）。私募/认购只在这只票真有时才出现；「其他」收扣税等
// 不画点的类别。默认只看买入——卖出（尤其计划卖出）笔数多，会把买入淹掉
const INS_FILTERS = [
  { key: "buy", label: "买入", mark: "▲", kinds: ["buy"] },
  { key: "private", label: "私募/认购", mark: "◇", kinds: ["private"], onlyIfAny: true },
  { key: "sell", label: "自主卖出", mark: "▼", kinds: ["sell"] },
  { key: "sell_plan", label: "计划卖出", mark: "▽", kinds: ["sell_plan"] },
  { key: "other", label: "其他", kinds: ["espp", "tax", "exercise", "grant", "gift", "other"],
    title: "扣税 / 行权 / 授予 / 赠与 / 员工购股计划" },
];
state.insOn = new Set(["buy"]);  // 默认只看公开市场买入；换票、切 1/2 年都保留用户的选择
const INS_TABLE_MAX = 300;

// 内部人交易金额跨度大（几千到几亿），不能用 fmtUSD 的 M 起步
function fmtMoney(v) {
  if (v == null) return "—";
  const a = Math.abs(v);
  if (a >= 1e9) return "$" + (v / 1e9).toFixed(2) + "B";
  if (a >= 1e6) return "$" + (v / 1e6).toFixed(1) + "M";
  if (a >= 1e3) return "$" + (v / 1e3).toFixed(0) + "K";
  return "$" + v.toFixed(0);
}
const fmtShares = (v) => v == null ? "—" : Math.round(v).toLocaleString("en-US");

function insEmpty(msg) {
  if (state.charts.cInsider) { state.charts.cInsider.dispose(); delete state.charts.cInsider; }
  $("insTiles").style.display = "none";
  $("insTiles").textContent = "";
  $("insWarn").textContent = "";
  $("insFilters").textContent = "";
  $("insTable").textContent = "";
  $("cInsider").innerHTML = '<div class="empty"></div>';
  $("cInsider").firstChild.textContent = msg;
}

async function loadInsider(ticker) {
  // 独立序号：主请求或分部卡片的新一轮不该作废仍然有效的内部人响应
  const seq = ++state.insSeq;
  state.insData = null;
  insEmpty("内部人数据加载中…（首次要逐份下载 Form 4，约 10-60 秒）");
  try {
    const res = await fetch(`/api/insider/${encodeURIComponent(ticker)}?years=${state.insYears}`);
    if (seq !== state.insSeq) return;
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.detail || `请求失败（HTTP ${res.status}）`);
    }
    const d = await res.json();
    if (seq !== state.insSeq) return;
    state.insData = d;
    renderInsider(d);
  } catch (e) {
    // 瞬态失败不能说成「没有内部人交易」——那是错误的否定信号
    if (seq !== state.insSeq) return;
    state.cardsFor = null;
    insEmpty("内部人数据加载失败：" + e.message);
  }
}

function insTile(k, v, n) {
  const t = document.createElement("div");
  t.className = "tile";
  for (const [cls, text] of [["k", k], ["v", v], ["n", n]]) {
    if (text == null) continue;
    const el = document.createElement("div");
    el.className = cls;
    el.textContent = text;   // 申报人姓名来自 EDGAR 第三方数据，只走 textContent
    t.appendChild(el);
  }
  return t;
}

function renderInsider(d) {
  const s = d.summary;
  const tiles = $("insTiles");
  tiles.textContent = "";
  const b = s.buy;
  tiles.appendChild(insTile("公开市场买入", b.n ? fmtMoney(b.value) : "无",
    b.n ? `${b.people} 人 ${b.n} 笔${b.cluster ? " · 30 天内多人买入" : ""}` : `近 ${d.years} 年`));
  if (b.last) tiles.appendChild(insTile("最近一次买入", b.last.date,
    `${b.last.owner}（${b.last.role}）${fmtMoney(b.last.value)}`));
  if (s.private.n) tiles.appendChild(insTile("私募/认购", fmtMoney(s.private.value),
    `${s.private.people} 人 ${s.private.n} 笔`));
  tiles.appendChild(insTile("自主卖出", s.sell.n ? fmtMoney(s.sell.value) : "无",
    s.sell.n ? `${s.sell.people} 人 ${s.sell.n} 笔` : null));
  tiles.appendChild(insTile("10b5-1 计划卖出", s.sell_plan.n ? fmtMoney(s.sell_plan.value) : "无",
    s.sell_plan.n ? `${s.sell_plan.people} 人 ${s.sell_plan.n} 笔` : null));
  tiles.appendChild(insTile("其他（不画点）", `${s.other_n} 笔`, "扣税/行权/授予/赠与/员工购股"));
  tiles.style.display = "grid";
  $("insWarn").textContent = d.warning ? "⚠ " + d.warning : "";
  renderInsiderChart(d);
  renderInsiderFilters(d);
  renderInsiderTable(d);
}

function renderInsiderChart(d) {
  if (!d.prices.length) {
    if (state.charts.cInsider) { state.charts.cInsider.dispose(); delete state.charts.cInsider; }
    $("cInsider").innerHTML = '<div class="empty">取不到股价，买卖点无法画出（明细见下表）</div>';
    return;
  }
  if (!state.charts.cInsider) $("cInsider").textContent = "";
  const maxV = Math.max(1, ...d.markers.map(m => m.value));
  // 面积 ∝ 金额：直径按开方缩放，最小的点也要点得中
  const size = (v) => 7 + 21 * Math.sqrt(Math.max(v, 0) / maxV);
  const opt = baseOpt();
  opt.tooltip = Object.assign({}, opt.tooltip, { trigger: "item", axisPointer: undefined });
  opt.tooltip.formatter = (p) => {
    if (p.seriesType === "line") return `<b>${esc(p.value[0])}</b><br>收盘 ${(+p.value[1]).toFixed(2)}`;
    const m = p.data.m;
    let html = `<b>${esc(m.date)}</b> · ${esc(INS_KIND[m.kind].label)} ${fmtMoney(m.value)}`
      + `<br><span style="color:${C.muted}">当日收盘 ${(+m.y).toFixed(2)}</span>`;
    for (const i of m.rows.slice(0, 8)) {
      const r = d.rows[i];
      html += `<br>${esc(r.owner)}（${esc(r.role)}）${fmtShares(r.shares)} 股`
        + (r.price ? ` @ ${(+r.price).toFixed(2)}` : "")
        + (nonAdrRow(r) ? ` <span style="color:${C.s7}">（${esc(r.security)}，不是 ADR 价）</span>` : "")
        + ` ≈ ${fmtMoney(r.value)}`
        + (r.indirect && r.nature ? ` <span style="color:${C.muted}">间接: ${esc(r.nature)}</span>` : "");
    }
    if (m.rows.length > 8) html += `<br><span style="color:${C.muted}">…另 ${m.rows.length - 8} 笔见下表</span>`;
    return html;
  };
  opt.xAxis = { type: "time", axisLine: { lineStyle: { color: C.border } },
                axisLabel: { color: C.muted, fontSize: 11 }, splitLine: { show: false } };
  opt.yAxis = { type: "value", scale: true,
                splitLine: { lineStyle: { color: C.border, opacity: .6 } },
                axisLabel: { color: C.muted, fontSize: 11 } };
  // 窄屏上图例折成两行，不多留底边会压住横轴的月份
  opt.grid = { left: 56, right: 20, top: 24,
               bottom: $("cInsider").clientWidth < 520 ? 80 : 56 };
  opt.series = [{ name: "收盘价", type: "line", data: d.prices, showSymbol: false,
                  lineStyle: { width: 1.5, color: C.s1 }, itemStyle: { color: C.s1 } }];
  for (const kind of INS_MARKED) {
    const k = INS_KIND[kind];
    const pts = d.markers.filter(m => m.kind === kind);
    if (!pts.length) continue;
    opt.series.push({
      name: k.label, type: "scatter", symbol: k.symbol, symbolRotate: k.rotate,
      data: pts.map(m => ({ value: [m.date, m.y], m, symbolSize: size(m.value) })),
      itemStyle: k.hollow ? { color: "transparent", borderColor: k.color, borderWidth: 1.5 }
                          : { color: k.color, opacity: .9 },
      z: 3,
    });
  }
  mount("cInsider", opt);
}

function renderInsiderFilters(d) {
  const box = $("insFilters");
  box.textContent = "";
  for (const f of INS_FILTERS) {
    const n = d.rows.filter(r => f.kinds.includes(r.kind)).length;
    if (f.onlyIfAny && !n) continue;
    const b = document.createElement("button");
    b.type = "button";
    b.dataset.f = f.key;
    b.className = state.insOn.has(f.key) ? "on" : "";
    if (!n) b.classList.add("zero");
    // 公开市场买入是这张卡最有信息量的信号：有就高亮，哪怕当前没选中它
    if (f.key === "buy" && n) {
      b.classList.add("hot");
      b.title = `近 ${d.years} 年有 ${n} 笔公开市场买入`;
    }
    if (f.title) b.title = f.title;
    if (f.mark) {
      const m = document.createElement("span");
      m.textContent = f.mark + " ";
      m.style.color = INS_KIND[f.kinds[0]].color;
      b.appendChild(m);
    }
    b.appendChild(document.createTextNode(f.label));
    const c = document.createElement("span");
    c.className = "n";
    c.textContent = n;
    b.appendChild(c);
    box.appendChild(b);
  }
}

function renderInsiderTable(d) {
  const el = $("insTable");
  el.textContent = "";
  // 只认当前真显示出来的按钮：私募按钮不在时，它残留的选中状态不算数
  const shown = INS_FILTERS.filter(f => !f.onlyIfAny || d.rows.some(r => f.kinds.includes(r.kind)));
  const on = shown.filter(f => state.insOn.has(f.key));
  const kinds = new Set(on.flatMap(f => f.kinds));
  const rows = d.rows.filter(r => kinds.has(r.kind));
  if (!rows.length) {
    const p = document.createElement("div");
    p.className = "conc-empty";
    p.textContent = !on.length ? "点上面的按钮选要看的类型（可多选）"
      : `近 ${d.years} 年没有${on.map(f => f.label).join("、")}——点上面的按钮看其他类型`;
    el.appendChild(p);
    return;
  }
  const t = document.createElement("table");
  t.className = "conc";
  const head = t.createTHead().insertRow();
  for (const [h, num] of [["交易日"], ["申报日"], ["申报人"], ["身份"], ["类型"],
                          ["股数", 1], ["价格", 1], ["金额", 1], ["交易后持有", 1], ["说明"], [""]]) {
    const th = document.createElement("th");
    th.textContent = h;
    if (num) th.className = "num";
    head.appendChild(th);
  }
  const body = t.createTBody();
  for (const r of rows.slice(0, INS_TABLE_MAX)) {
    const tr = body.insertRow();
    const cell = (text, cls) => {
      const td = tr.insertCell();
      td.textContent = text;
      if (cls) td.className = cls;
      return td;
    };
    cell(r.date, "nowrap");
    cell(r.filed, "nowrap");
    cell(r.owner);
    cell(r.role, "role");
    const k = INS_KIND[r.kind] || INS_KIND.other;
    const tag = document.createElement("span");
    tag.className = "tag";
    tag.style.color = k.color;
    tag.textContent = r.kind === "other" ? `其他（${r.code}）` : k.label;
    tr.insertCell().appendChild(tag);
    cell(fmtShares(r.shares), "num");
    cell(r.price ? (+r.price).toFixed(2) : "—", "num");
    cell(fmtMoney(r.value), "num");
    cell(fmtShares(r.after), "num");
    // 持有方式常是一整句英文（"The Reporting Person is a beneficiary and trustee of…"），
    // 截断显示、悬停看全文，别把整行撑成十行高
    const NATURE_MAX = 48;
    const nat = r.nature && r.nature.length > NATURE_MAX
      ? r.nature.slice(0, NATURE_MAX).trimEnd() + "…" : r.nature;
    const notes = [];
    if (nonAdrRow(r)) notes.push(`${r.security}：股数与价格是普通股口径，不是 ADR`);
    if (r.indirect) notes.push(nat ? `间接: ${nat}` : "间接持有");
    if (r.form === "4/A") notes.push("修正申报");
    if (r.late_days > 0) notes.push(`迟报 ${r.late_days} 个工作日`);
    const noteTd = cell(notes.join(" · "), "note");
    if (nat !== r.nature) noteTd.title = r.nature;
    const a = document.createElement("a");
    a.href = r.url;
    a.target = "_blank";
    a.rel = "noopener";
    a.textContent = "原文";
    tr.insertCell().appendChild(a);
  }
  el.appendChild(t);
  if (rows.length > INS_TABLE_MAX) {
    const p = document.createElement("div");
    p.className = "conc-empty";
    p.textContent = `共 ${rows.length} 条，只显示最近 ${INS_TABLE_MAX} 条（复制 CSV 拿全部）`;
    el.appendChild(p);
  }
}

$("insFilters").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b || !state.insData) return;
  const k = b.dataset.f;
  if (state.insOn.has(k)) state.insOn.delete(k); else state.insOn.add(k);
  b.classList.toggle("on", state.insOn.has(k));
  renderInsiderTable(state.insData);
});
$("insYears").addEventListener("click", (e) => {
  const y = e.target.dataset && e.target.dataset.y;
  if (!y || +y === state.insYears) return;
  state.insYears = +y;
  for (const btn of $("insYears").children) btn.classList.toggle("on", btn.dataset.y === y);
  if (state.data) loadInsider(state.data.ticker);
});

// ---- 加载与渲染 ----
// ticker：不看输入框、指定要哪只（自动切到年度重取时用，免得取到用户正打到一半的代码）；
// keepCards：同一只票只换了口径，内部人 / 增发 / 概况三张卡不重取
async function load({ ticker = $("ticker").value.trim().toUpperCase(), keepCards = false } = {}) {
  if (!ticker) return setStatus("err", "请输入股票代码");
  // 「自动切到年度」只为那一只票：换成别的票时还原成季度（自动切换只会从季度切出来）
  if (state.autoAnnual && state.autoAnnual.ticker !== ticker) {
    state.autoAnnual = null;
    setFreq("quarterly");
  }
  // 序号防竞态：慢票的旧响应回来时若已有新请求，直接丢弃
  const seq = ++state.seq;
  const freq = state.freq;
  const years = $("years").value;
  $("go").disabled = true;
  setStatus("", "从 SEC EDGAR 取数中…");
  try {
    const cmpT = $("compare").value.trim().toUpperCase();
    const url = `/api/financials/${encodeURIComponent(ticker)}?freq=${freq}&years=${years}`;
    // 对比票失败也留下原因（code/detail），季度视图叠不了外国发行人要说清楚
    const cmpP = (cmpT && cmpT !== ticker)
      ? fetch(`/api/financials/${encodeURIComponent(cmpT)}?freq=${freq}&years=${years}`)
          .then(async (r) => r.ok ? r.json()
            : { failed: true, ...(await r.json().catch(() => ({}))) })
          .catch(() => null)
      : Promise.resolve(null);
    const res = await fetch(url);
    if (seq !== state.seq) return;
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      if (seq !== state.seq) return;
      // 外国发行人（20-F/40-F）季报走 6-K、多数不带 XBRL：季度画不了就自动切到年度重取
      // （facts 按票缓存 6 小时，第二次请求几乎不耗时）。原因随状态行一起显示
      if (body.code === "annual_only" && freq === "quarterly") {
        state.autoAnnual = { ticker, why: body.detail || "SEC 只有年度数据" };
        setFreq("annual");
        await load({ ticker, keepCards });
        return;
      }
      throw new Error(body.detail || `请求失败（HTTP ${res.status}）`);
    }
    const d = await res.json();
    if (seq !== state.seq) return;
    state.data = d;
    state.cmp = null;  // 先按单票渲染，对比票回来后再叠线（不阻塞主图）
    history.replaceState(null, "",
      `?ticker=${d.ticker}&freq=${freq}&years=${years}${keepHash()}`);
    document.title = `${d.ticker} 财务图表 · EDGAR 财报下载器`;
    // 公司名来自 EDGAR 第三方数据，必须走 textContent 而不是 innerHTML
    const co = $("coname");
    co.textContent = "";
    const b = document.createElement("b");
    b.textContent = d.name;
    co.appendChild(b);
    co.appendChild(document.createTextNode(`（CIK ${d.cik}）`));
    $("welcome").style.display = "none";
    $("charts").style.display = "grid";

    const labels = d.periods.map(p => p.label);
    renderTtm(d);
    renderIncome(d, labels);
    renderEps(d, labels);
    renderBacklog(d, labels);
    renderBalance(d, labels);
    renderCashflow(d, labels);
    // 点损益柱直接驱动利润瀑布（下拉保留作回退）
    state.charts.cIncome.off("click");
    state.charts.cIncome.on("click", (p) => {
      if (p.dataIndex == null) return;
      $("wfPeriod").value = p.dataIndex;
      renderWaterfall(state.data, p.dataIndex);
    });
    // 同 labels 的五张卡十字线联动（分部/集中度期间轴不同，不入组）
    for (const id of ["cIncome", "cEps", "cBacklog", "cBalance", "cCashflow"])
      if (state.charts[id]) state.charts[id].group = "sync";
    echarts.connect("sync");
    loadSegments(d.ticker, freq, years);  // 独立异步，不阻塞主图状态
    loadBacklog(d, labels, d.ticker, freq, years);
    if (!keepCards || state.cardsFor !== d.ticker) {   // 这三张不随季度/年度与年数变
      state.cardsFor = d.ticker;
      loadInsider(d.ticker);              // 失败各自显示，不影响别的卡
      loadOffering(d.ticker);             // 一行增发信息
      loadTickerCard(d.ticker);           // 顶部概况卡，只读本机文件
    }
    // 瀑布图期数下拉：默认最新一期
    const sel = $("wfPeriod");
    sel.innerHTML = "";
    d.periods.forEach((p, i) => sel.add(new Option(p.label, i)));
    sel.value = d.periods.length - 1;
    sel.onchange = () => renderWaterfall(d, +sel.value);
    renderWaterfall(d, d.periods.length - 1);
    // 卡片刚显示时容器才有宽度，让 ECharts 重算一次
    requestAnimationFrame(() => {
      Object.values(state.charts).forEach(c => c.resize());
      if (scrollToInsider) {
        scrollToInsider = false;
        scrollToCard("insCard");
      }
    });
    // 营业利润推导期（发行人未申报 OperatingIncomeLoss）要说出来，不能冒充申报值
    const opDerived = (d.income.op_income_derived || []).some(Boolean)
      ? " · 营业利润为推导值（营收−成本−研发−销管）" : "";
    const auto = state.autoAnnual && state.autoAnnual.ticker === ticker && freq === "annual"
      ? ` · 已自动切到年度：${state.autoAnnual.why}` : "";
    const fx = fxNote(d);
    // SEC companyfacts 漏收最新年报时，后端从申报原文 XBRL 补上那一年（valuation/filing_xbrl.py）
    const sup = d.supplement;
    const supText = sup ? ` · ${sup.label} 年报取自 ${sup.form} 原文 XBRL（SEC 数据接口未收录）` : "";
    // 外国发行人的 EPS / 股本是每普通股（TSM 1 ADS = 5 股：$1.99 vs Yahoo 每 ADS ≈ $10）；
    // IFRS 发行人没有对应科目的系列整列为空，明说「缺」——总债务空着不说会被看成没负债
    const ifrs = d.taxonomy && d.taxonomy !== "us-gaap";
    const perText = d.adr_ratio && d.adr_ratio !== 1
      ? ` · EPS / 股本为每普通股（1 ADS = ${d.adr_ratio} 股）`
      : (ifrs && !d.adr_ratio ? " · EPS / 股本为每普通股" : "");
    const gapText = (d.gaps || []).length ? ` · IFRS 口径缺：${d.gaps.join("、")}` : "";
    // 窗口里有被换算到最新拆股口径的期（valuation/fetch_facts.py 的 detect_splits）：
    // 说出来——这些期画出来的数和当年申报上印的不一样（NVDA FY2022 印的是 3.85，这里是 0.39）
    const sp = d.splits;
    const splitText = sp ? " · EPS / 股本已换算到现股本口径（" + sp.events.map((e) =>
      `${e.filed.slice(0, 4)} 年 ` + (e.ratio >= 1 ? `1 拆 ${+e.ratio.toFixed(2)}`
        : `${+(1 / e.ratio).toFixed(2)} 合 1`)).join("、") + `，${sp.periods.length} 期）` : "";
    const fxText = (fx ? ` · ${fx.text}` : "") + supText + perText + gapText + splitText;
    const stTitle = [fx && fx.title, sup && `SEC 的 companyfacts 接口没有收录 ${sup.filed} 交的 ` +
      `${sup.form}（期末 ${sup.report_date}），这一年的数字直接取自该申报自带的 XBRL，` +
      "口径与 SEC 收录后一致"].filter(Boolean).join("\n");
    // 口径提醒放进 baseStatus：对比票的提示接在它后面，不能把它顶掉
    const baseStatus = `${d.periods.length} 期 · ${freq === "quarterly" ? "季度" : "年度"}` +
      `${d.warning ? ` · ⚠ ${d.warning}` : ""}${auto}${opDerived}${fxText}`;
    setStatus(d.warning ? "err" : "ok", baseStatus, stTitle);
    // 对比票异步落地：主图先出，虚线后叠；失败提示写进最终状态不被覆盖
    cmpP.then((cmpD) => {
      if (seq !== state.seq) return;
      if (cmpD && !cmpD.failed) {
        state.cmp = { ticker: cmpD.ticker, data: cmpD };
        history.replaceState(null, "",
          `?ticker=${d.ticker}&freq=${freq}&years=${years}&compare=${cmpD.ticker}${keepHash()}`);
        renderIncome(d, labels);
        const align = alignCompare(d.periods, cmpD.periods,
          cmpD.income.margins.net, d.freq === "annual" ? 183 : 45);
        if (!align.some(v => v != null))
          setStatus("err", `${baseStatus} · ⚠ 对比票 ${cmpD.ticker} 财年错位超出对齐窗口`, stTitle);
      } else if (cmpT && cmpT !== ticker) {
        const why = cmpD && cmpD.code === "annual_only"
          ? "只有年度数据（季报无 XBRL），季度视图叠不上——切到「年度」可对比"
          : "加载失败，已按单票渲染";
        setStatus("err", `${baseStatus} · ⚠ 对比票 ${cmpT} ${why}`, stTitle);
      }
    });
  } catch (e) {
    if (seq === state.seq) setStatus("err", e.message);
  } finally {
    if (seq === state.seq) $("go").disabled = false;
  }
}

// ---- CSV 复制：把当前数据拼成 期间×科目 表，直接进剪贴板 ----
function csvIncome(d) {
  const L = [["期间", "营收", "营业成本", "运营费用", "净利润", "毛利率",
              "营业利润率", "净利润率", "稀释EPS"]];
  d.periods.forEach((p, i) => L.push([p.label,
    d.income.revenue[i], d.income.cogs[i], d.income.opex[i],
    d.income.net_income[i], d.income.margins.gross[i],
    d.income.margins.operating[i], d.income.margins.net[i],
    d.income.eps_diluted[i] == null ? null
      : +d.income.eps_diluted[i].toFixed(2)]));
  return L;
}
function csvCashflow(d) {
  const L = [["期间", "经营现金流", "自由现金流", "资本开支", "回购", "分红", "SBC",
              "融资租赁本金", "FCF(扣融资租赁本金)"]];
  d.periods.forEach((p, i) => L.push([p.label,
    d.cashflow.ocf[i], d.cashflow.fcf[i], d.cashflow.capex[i],
    d.cashflow.buyback[i], d.cashflow.dividends[i], d.cashflow.sbc[i],
    (d.cashflow.finance_lease_principal || [])[i],
    (d.cashflow.fcf_less_finance_lease || [])[i]]));
  return L;
}
function csvBacklog(d) {
  const b = d.backlog;
  if (!b) return null;
  const L = [["期间", "在手订单", deferredName(b), "营收", "在手订单同比", "预收款同比", "营收同比"]];
  d.periods.forEach((p, i) => L.push([p.label, b.rpo[i], b.deferred[i], d.income.revenue[i],
    b.rpo_yoy[i], b.deferred_yoy[i], b.revenue_yoy[i]]));
  return L;
}
function csvConc() {
  const c = state.segData && state.segData.concentration;
  if (!c) return null;
  const L = [["交易对手", "类型", "基准", "占比%", "占比下限%", "合计口径", "期末"]];
  for (const r of c.latest)
    L.push([r.party, r.type, r.benchmark, r.pct, r.pct_lo, r.aggregate, r.end]);
  return L;
}
function csvInsider() {
  const d = state.insData;
  if (!d) return null;
  const L = [["交易日", "申报日", "申报人", "身份", "类型", "交易代码", "股数", "价格",
              "金额", "交易后持有", "间接持有", "修正申报", "迟报工作日", "证券", "原文"]];
  for (const r of d.rows)
    L.push([r.date, r.filed, r.owner, r.role, (INS_KIND[r.kind] || INS_KIND.other).label,
            r.code, r.shares, r.price, r.value, r.after, r.indirect ? (r.nature || "是") : "",
            r.form === "4/A" ? "是" : "", r.late_days || "",
            (r.security || "") + (nonAdrRow(r) ? "（股数与价格不是 ADR 口径）" : ""), r.url]);
  return L;
}
document.addEventListener("click", async (e) => {
  const kind = e.target.dataset && e.target.dataset.csv;
  if (!kind) return;
  const d = state.data;
  const table = kind === "income" ? (d && csvIncome(d))
    : kind === "cashflow" ? (d && csvCashflow(d))
    : kind === "backlog" ? (d && csvBacklog(d))
    : kind === "insider" ? csvInsider() : csvConc();
  if (!table) return;
  // RFC4180：含逗号/引号/换行的字段包引号并把引号加倍
  const cell = (v) => {
    if (v == null) return "";
    const t = String(v);
    return /[",\n]/.test(t) ? `"${t.replace(/"/g, '""')}"` : t;
  };
  const text = table.map(row => row.map(cell).join(",")).join("\n");
  const btn = e.target;
  if (!btn.dataset.label) btn.dataset.label = btn.textContent;
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    // http 非安全上下文没有 clipboard API：退回临时 textarea
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    ta.remove();
  }
  btn.textContent = ok ? "已复制 ✓" : "复制失败";
  setTimeout(() => { btn.textContent = btn.dataset.label; }, 1500);
});

if ($("ticker").value) load();
