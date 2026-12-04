// Watchlist PE 分位页：读 /api/pe_rank（valuation/pe_rank.py 的最近一份 JSON），
// 刷新走 /api/pe_rank/refresh + /api/pe_rank/status 轮询。口径说明见 pe_rank.py 文件头。
const $ = (id) => document.getElementById(id);
const STALE_DAYS = 4;          // 每日盘后定时，周末隔 3 天 + 1 天余量；超过说明定时任务没跑
const POLL_MS = 3000;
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

function setStatus(msg, kind = "") {
  $("status").textContent = msg;
  $("status").className = "status" + (kind ? " " + kind : "");
}

// ---- 表格 ----
const GROUPS = [
  ["TTM · GAAP P/E", 5, "Trailing P/E：收盘 ÷ 过去四个季度已公告的 GAAP 稀释 EPS"],
  ["营业利润 · P/NOPAT", 5, "P/NOPAT（price-to-NOPAT）：市值 ÷ 税后营业利润（营业利润 × (1−21%)）。"
    + "营业线以下的一次性项目（投资重估、利息）影响不到它。绝对值不能和 GAAP P/E 直接比，"
    + "看它在自己历史里的分位"],
  ["前瞻 · 一致预期", 5, "收盘 ÷ yfinance 分析师一致预期 EPS（通常是调整后口径，与 GAAP 不同）"],
  ["Yahoo", 1, "Yahoo 自己的 trailingPE（GAAP TTM，一次性项全在里面），供和左边 TTM 原值对账"],
];
const winTitle = (n) => `当前 PE 在近 ${n} 年有效交易日里的分位。P7 = 约 7% 的日子 PE 比现在低`;
const P3_TITLE = "近 3 年的 PE 分布：10% 的交易日低于第一个数，一半低于中间数（中位数），"
               + "90% 低于第三个数";
const BAND_SUBS = [["PE"], ["10y", winTitle(10)], ["5y", winTitle(5)], ["3y", winTitle(3)],
                   ["近3年 P10/50/90", P3_TITLE]];
const SUBS = [...BAND_SUBS, ...BAND_SUBS,
              ["本财年", "收盘 ÷ 本财年一致预期 EPS"],
              ["下财年", "收盘 ÷ 下财年一致预期 EPS——Yahoo 的 forwardPE 就是这个，不是未来 12 个月"],
              ["下财年区间", "收盘 ÷ 最高预期 … 收盘 ÷ 最低预期"],
              ["下财年修正 30天", "近 30 天上调 / 下调下财年 EPS 预期的分析师家数 · 一致预期较 30 天前"
                + "（亏损股报绝对值）。只做展示，未经回测"],
              ["下财年止"],
              ["tPE", "Yahoo 的 trailingPE = 现价 ÷ Yahoo 的 GAAP TTM EPS。和左边 TTM 原值（悬停 ⚠ 可见）"
                + "差很多，说明 TTM 里有一次性项，比如 GOOG 17.5 含 2026 上半年的持股重估收益"]];
const GSTART = new Set([0, 5, 10, 15]);     // 每组第一列画左边线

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

function bandCells(m) {
  if (m.err) {
    return [el("td", { text: "n/a", cls: "na", title: m.err }),
            ...[0, 1, 2, 3].map(() => el("td", { text: "—", cls: "na" }))];
  }
  // 疑含一次性项：整组换成还原口径——当前值与历史逐窗用同一公式扣除一次性项后再排分位
  // （pe_rank.clean_band）。斜纹 = 估算口径；原值在 PE 格 ⚠ 的悬停里
  const ot = m.onetime;
  const est = ot ? (ot.clean || {}) : null;
  const pe = el("td", { text: ot ? (ot.pe == null ? "亏损" : `≈${fmtPE(ot.pe)}`) : fmtPE(m.pe) });
  // 外国发行人（20-F 无季度 XBRL）：分子换成 Yahoo 季度 EPS、经 20-F 年度数核对（foreign_band.py）
  if (m.src === "yahoo") pe.append(mark("ʸ", m.src_note || "TTM 分子 = Yahoo 季度 EPS，经 20-F 年度数核对"));
  if (ot) pe.append(mark("⚠", onetimeText(ot, m)));
  else if (!m.fresh) {
    pe.append(mark("†", `当前 TTM 窗口被剔（一次性畸变/亏损/近零），显示的是 ${m.date} 的末个有效点`));
  }
  const why = m.etf ? "ETF：成分股合成，没有历史 EPS，不给分位"
    : ot ? "还原口径有效样本不足 250 天"
    : m.thin ? `有效样本仅 ${m.days10} 天，不给分位` : "该窗口有效样本不足 250 天";
  // 斜纹叠在 background-image 上，底色只能写 background-color（background 简写会把斜纹清掉）
  const pct = (v, n) => v == null
    ? el("td", { text: "—", cls: "na", title: why })
    : el("td", { text: `P${Math.round(v)}`, cls: ot ? "pct est" : "pct",
                 title: (ot ? "还原口径：" : "")
                        + `近 ${n} 年里约 ${Math.round(v)}% 的有效交易日 PE 比现在低`,
                 attrs: { style: `background-color:${shade(v)}` } });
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

function fwdCells(fw, labels, rv) {
  fw = fw || {};
  const eps = (k) => fw[`${k}_eps`] == null ? null
    : fw.synthetic
      ? `${fw[`${k}_n`]} 只成分股的一致预期按股数合成（按日历年折算），每股 EPS ${fw[`${k}_eps`].toFixed(2)}`
      : `${fw[`${k}_n`]} 位分析师，一致预期 EPS ${fw[`${k}_eps`].toFixed(2)}`;
  const fy1 = el("td", { text: fmtPE(fw.fy1_pe), title: eps("fy1") });
  if (fw.fy1_suspect) {
    const f = fw.fy1_suspect;
    fy1.append(mark("⚠", `本财年一致预期 90 天内 ${pctPct(f.j0)}、下财年仅 ${pctPct(f.j1)}——`
                          + "疑似一次性收益进了预期，本财年 PE 偏低不可信，看下财年"));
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
  return [fy1, fy2,
          el("td", { text: rng, title: "收盘 ÷ 最高预期 … 收盘 ÷ 最低预期" }),
          rev, el("td", { text: (labels && labels[1]) || "—" })];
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
  const yh = r.yh || {};
  // 分组左边线按组画、不按列序号：一次性项那组会把三格合并成一格，序号就错位了
  const groups = [bandCells(r.gaap), bandCells(r.op), fwdCells(r.fwd, r.fy_labels, r.rev),
                  [el("td", { text: fmtNum(yh.tpe) })]];
  groups.forEach((g) => g[0].classList.add("gstart"));
  return el("tr", {}, tk, el("td", { text: r.close == null ? "—" : r.close.toFixed(2) }),
            ...groups.flat());
}

// 排序档位：有值(0) < 缺值(1)，同档再按数值——不能用 Infinity 当哨兵，
// Infinity − Infinity = NaN 会让 sort 的比较结果不自洽
function sortKey(r, path) {
  const [grp, k] = path.split(".");
  // 疑含一次性项的 GAAP 分位按还原口径排（与表格显示的一致）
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

// ---- 数据 ----
async function load() {
  const r = await fetch("/api/pe_rank");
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
  data = await r.json();
  $("empty").style.display = "none";
  $("main").style.display = "";
  render();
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
    setStatus("已刷新", "ok");
    await load().catch((e) => setStatus(e.message, "err"));
  } else if (st.status === "failed") {
    setStatus("刷新失败：" + (st.error || "未知错误"), "err");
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
