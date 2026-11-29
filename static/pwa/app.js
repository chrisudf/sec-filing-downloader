// 手机页（/pwa/）：读 /api/feed/* 显示扫描器最近的报告和动态，管这台设备的推送订阅。
// 不依赖任何库。服务器来的文字一律先过 esc() 再进 innerHTML。
'use strict';

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const MODES = ['close', 'open', 'premarket'];
const state = { reports: [], mode: null, pushCfg: null, device: null };

// ---------------------------------------------------------------- 取数

class ApiError extends Error {
  constructor(status, msg) { super(msg); this.status = status; }
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: 'POST',
    // 自定义头：服务端靠它挡住别的网站借登录身份发来的表单请求
    headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'pwa' },
    body: JSON.stringify(body),
  };
  let r;
  try {
    r = await fetch(path, { credentials: 'same-origin', ...opts });
  } catch (e) {
    throw new ApiError(0, '连不上服务器');
  }
  if (body === undefined) $('offline').hidden = r.headers.get('X-From-Cache') !== '1';
  let data = null;
  try { data = await r.json(); } catch (e) { /* 不是 JSON（比如反代的错误页） */ }
  if (!r.ok) {
    if (r.status === 401) showLogin();
    throw new ApiError(r.status, (data && data.detail) || `请求失败（${r.status}）`);
  }
  return data;
}

function showError(e) {
  if (e && e.status === 401) return;    // 登录框已经弹了
  $('error').textContent = e && e.message ? e.message : String(e);
  $('error').hidden = false;
}

// ---------------------------------------------------------------- 时间

function etText(iso) {            // '2026-11-27T15:45:02-05:00' -> '11-27 15:45'（原样取美东钟面）
  const m = /^\d{4}-(\d{2}-\d{2})T(\d{2}:\d{2})/.exec(iso || '');
  return m ? `${m[1]} ${m[2]}` : '';
}

function localText(iso) {
  const d = new Date(iso);
  if (isNaN(d)) return '';
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function ageText(iso, now) {
  const mins = Math.round(((now || Date.now()) - new Date(iso).getTime()) / 60000);
  if (isNaN(mins)) return '';
  if (mins < 1) return '刚刚';
  if (mins < 60) return `${mins} 分钟前`;
  if (mins < 48 * 60) return `${Math.round(mins / 60)} 小时前`;
  return `${Math.round(mins / 1440)} 天前`;
}

// ---------------------------------------------------------------- markdown（扫描器报告用到的那一小部分）

const inline = (s) => esc(s).replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>');

function tableHtml(rows) {
  const cells = (line) => line.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
  const isRule = (line) => /^\|?[\s:|-]+\|?$/.test(line.trim());
  const body = rows.filter((r) => !isRule(r)).map(cells);
  if (!body.length) return '';
  const head = rows.length > 1 && isRule(rows[1]) ? body.shift() : null;
  const tr = (cs, tag) => `<tr>${cs.map((c) => `<${tag}>${inline(c)}</${tag}>`).join('')}</tr>`;
  return '<div class="scroll"><table>'
    + (head ? `<thead>${tr(head, 'th')}</thead>` : '')
    + `<tbody>${body.map((r) => tr(r, 'td')).join('')}</tbody></table></div>`;
}

function listHtml(items) {        // items: [{depth, text}]，只认两层
  let html = '<ul>';
  let open = false;
  let sub = false;
  for (const it of items) {
    if (it.depth > 0 && open) {
      if (!sub) { html += '<ul>'; sub = true; }
      html += `<li>${inline(it.text)}</li>`;
      continue;
    }
    if (sub) { html += '</ul>'; sub = false; }
    if (open) html += '</li>';
    html += `<li>${inline(it.text)}`;
    open = true;
  }
  if (sub) html += '</ul>';
  if (open) html += '</li>';
  return html + '</ul>';
}

// 把一段 markdown 行渲染成 HTML 块
function blocksHtml(lines) {
  let html = '';
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    if (/^\s*\|/.test(line)) {
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(lines[i++]);
      html += tableHtml(rows);
    } else if (/^\s*[-*] /.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*] /.test(lines[i])) {
        const m = /^(\s*)[-*] (.*)$/.exec(lines[i++]);
        items.push({ depth: m[1].length >= 2 ? 1 : 0, text: m[2] });
      }
      html += listHtml(items);
    } else if (/^#{3,6} /.test(line)) {
      html += `<h3>${inline(line.replace(/^#+ /, ''))}</h3>`; i++;
    } else if (/^> ?/.test(line)) {
      const quote = [];
      while (i < lines.length && /^> ?/.test(lines[i])) quote.push(lines[i++].replace(/^> ?/, ''));
      html += `<blockquote>${quote.map(inline).join('<br>')}</blockquote>`;
    } else if (/^-{3,}\s*$/.test(line)) {
      html += '<hr>'; i++;
    } else {
      html += `<p>${inline(line)}</p>`; i++;
    }
  }
  return html;
}

// 整份报告：每个「## 标题」折成一节，前 openCount 节默认展开
function reportHtml(md, openCount) {
  const sections = [];
  let cur = { title: null, lines: [] };
  for (const line of md.split('\n')) {
    if (/^# /.test(line)) continue;           // 大标题页头已经有了
    const m = /^## (.*)$/.exec(line);
    if (m) {
      sections.push(cur);
      cur = { title: m[1], lines: [] };
    } else {
      cur.lines.push(line);
    }
  }
  sections.push(cur);
  let n = 0;
  return sections.map((s) => {
    const body = blocksHtml(s.lines);
    if (s.title === null) return body ? `<div class="card md">${body}</div>` : '';
    return `<details class="sec"${n++ < openCount ? ' open' : ''}>`
      + `<summary>${inline(s.title)}</summary><div class="body md">${body}</div></details>`;
  }).join('');
}

// ---------------------------------------------------------------- 今日

// 扫描器的主题摘要：'新: 破下沿 NVDA · CSP QQQ | 延续 CSP×3' -> 分行的小标签
function summaryHtml(summary) {
  return summary.split(' | ').map((part) => {
    let cls = '';
    let lab = '';
    let rest = part;
    if (/^新[:：]\s*/.test(part)) { cls = 'new'; lab = '新'; rest = part.replace(/^新[:：]\s*/, ''); }
    else if (/^延续\s+/.test(part)) { cls = 'cont'; lab = '延续'; rest = part.replace(/^延续\s+/, ''); }
    const items = rest.split(' · ').filter(Boolean)
      .map((t) => `<span class="it">${esc(t)}</span>`).join('');
    return `<div class="sumline ${cls}">${lab ? `<span class="lab">${lab}</span>` : ''}${items}</div>`;
  }).join('');
}

function renderTabs() {
  const newest = state.reports[0];
  $('tabs').innerHTML = MODES.map((mode) => {
    const r = state.reports.find((x) => x.mode === mode);
    const label = { close: '尾盘', open: '开盘', premarket: '盘前' }[mode];
    const dot = r && r === newest ? '<span class="dot"></span>' : '';
    return `<button role="tab" data-mode="${mode}" aria-selected="${mode === state.mode}"`
      + `${r ? '' : ' disabled'}><b>${label}${dot}</b>`
      + `<span>${r ? esc(ageText(r.generated_et)) : '还没有'}</span></button>`;
  }).join('');
}

async function loadToday(mode) {
  $('error').hidden = true;
  const data = await api('/api/feed/reports');
  state.reports = data.reports;
  if (!state.reports.length) {
    state.mode = null;
    renderTabs();
    $('stage').hidden = true;
    $('today-body').innerHTML = `<div class="empty">${data.scanner_dir_found
      ? '扫描器目录里还没有报告。<br>等下一次定时扫描跑完就有了。'
      : '服务器上找不到扫描器的报告目录。<br>检查 docker-compose 里 watchlist-scanner 的挂载。'}</div>`;
    return;
  }
  const has = (m) => state.reports.some((r) => r.mode === m);
  state.mode = has(mode) ? mode : (has(state.mode) ? state.mode : state.reports[0].mode);
  renderTabs();
  const r = await api(`/api/feed/report/${state.mode}`);
  $('stage').textContent = r.stage || '';
  $('stage').hidden = !r.stage;

  let html = '<div class="card">'
    + `<div class="when"><b>${esc(r.label)}</b> · 美东 ${esc(etText(r.generated_et))}`
    + ` · 本地 ${esc(localText(r.generated_et))} · ${esc(ageText(r.generated_et))}</div>`;
  if (r.summary) html += summaryHtml(r.summary);
  if (r.quiet) html += '<div class="quiet-note">这一份没有新东西。</div>';
  html += '</div>';
  html += r.md
    ? reportHtml(r.md, 2)
    : '<div class="banner">这份报告的正文文件不在了，只剩上面的摘要。</div>';
  $('today-body').innerHTML = html;
}

// ---------------------------------------------------------------- 动态

async function loadEvents() {
  $('error').hidden = true;
  const { events } = await api('/api/feed/events?limit=80');
  if (!events.length) {
    $('events-list').innerHTML = '<div class="empty">还没有动态。<br>每出一份定时报告，这里记一条。</div>';
    return;
  }
  const icon = { scan: '◉', earnings: '$', risk: '◧' };
  $('events-list').innerHTML = events.map((ev) => (
    `<div class="ev${ev.quiet ? ' quiet' : ''}" data-url="${esc(ev.url || '')}">`
    + `<div class="ic">${icon[ev.kind] || '•'}</div><div class="tx">`
    + `<div class="tt"><span>${esc(ev.title)}</span>`
    + `<time>${esc(localText(ev.generated_et || ev.ts))}</time></div>`
    + `<div class="bd">${esc(ev.body)}</div></div></div>`)).join('');
}

// ---------------------------------------------------------------- 财报速报

const VERDICT = { beat: '超预期', miss: '不及预期', inline: '符合预期' };
const GUIDE_VERDICT = { beat: '高于预期', miss: '低于预期', inline: '符合预期' };
const CCY = { USD: '$', EUR: '€', GBP: '£', JPY: '¥', CNY: '¥', TWD: 'NT$' };
const REPORT_TYPE = { quarterly_results: '季度业绩', preliminary_results: '业绩预告',
  operating_update: '经营数据', other: '8-K' };
const FLASH_STATUS = {
  processing: '正在读新闻稿……',
  no_llm: '服务器没配 API key，实际数没抽。原文链接在右上角。',
  no_exhibit: '这份 8-K 里没找到新闻稿附件。',
  no_text: '新闻稿是图片，读不出文字。',
  too_long: '附件太长，不像新闻稿，没有送去抽取。',
};
const FIGURE_LABELS = {
  revenue: '营收', revenue_year_ago: '去年同期营收',
  eps_gaap: 'GAAP EPS', eps_gaap_year_ago: '去年同期 GAAP EPS',
  eps_non_gaap: 'non-GAAP EPS', eps_non_gaap_year_ago: '去年同期 non-GAAP EPS',
  gross_margin_gaap: 'GAAP 毛利率', gross_margin_non_gaap: 'non-GAAP 毛利率',
  operating_income_gaap: 'GAAP 营业利润', net_income_gaap: 'GAAP 净利润',
};

function fmtMoney(v, ccy) {
  if (v === null || v === undefined) return '—';
  const sym = CCY[(ccy || 'USD').toUpperCase()] || '';
  const sign = v < 0 ? '-' : '';
  const a = Math.abs(v);
  for (const [unit, div] of [['T', 1e12], ['B', 1e9], ['M', 1e6], ['K', 1e3]]) {
    if (a >= div) {
      const n = a / div;
      return `${sign}${sym}${n.toFixed(n >= 100 ? 1 : 2)}${unit}`;
    }
  }
  return `${sign}${sym}${a.toFixed(2)}`;
}

const fmtPct = (v) => (v === null || v === undefined ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(1)}%`);
const fmtEps = (v) => (v === null || v === undefined ? '—' : v.toFixed(2));
const pctCls = (v) => (v === null || v === undefined ? '' : (v >= 0 ? 'up' : 'down'));
const val = (fig) => (fig ? fig.value : null);

function verdictChip(label, verdict, pct, names, yoy) {
  if (!verdict) {
    // 没法和预期比的时候，至少把同比摆出来
    const alt = yoy === null || yoy === undefined ? '没有判定' : `同比 ${fmtPct(yoy)}`;
    return `<span class="vd none">${esc(label)} ${esc(alt)}</span>`;
  }
  return `<span class="vd ${verdict === 'inline' ? '' : verdict}">${esc(label)} `
    + `${(names || VERDICT)[verdict]} ${esc(fmtPct(pct))}</span>`;
}

// 一份完整速报的正文：判定 → 数字表 → 指引 → 要点 → 说明 → 摘要 → 出处
function flashBody(rec) {
  const x = rec.extraction;
  const j = rec.judged;
  const ccy = x.currency;
  const quarterly = x.report_type === 'quarterly_results';
  let html = '';

  if (quarterly) {
    const guide = j.guidance.find((g) => g.verdict);
    html += '<div class="vds">'
      + verdictChip('营收', j.revenue.verdict, j.revenue.surprise_pct, null, j.revenue.yoy_pct)
      + verdictChip(`EPS${j.eps.basis ? (j.eps.basis === 'non_gaap' ? '（non-GAAP）' : '（GAAP）') : ''}`,
        j.eps.verdict, j.eps.surprise_pct, null, j.eps.yoy_pct)
      + (guide ? verdictChip('下季营收指引', guide.verdict, guide.surprise_pct, GUIDE_VERDICT) : '')
      + '</div>';

    const row = (label, actual, expected, surprise, yearAgo, yoy, fmt) => (
      `<tr><td>${esc(label)}</td><td>${esc(fmt(actual))}</td><td>${esc(fmt(expected))}</td>`
      + `<td class="${pctCls(surprise)}">${esc(fmtPct(surprise))}</td>`
      + `<td>${esc(fmt(yearAgo))}</td><td class="${pctCls(yoy)}">${esc(fmtPct(yoy))}</td></tr>`);
    const money = (v) => fmtMoney(v, ccy);
    const yoy = (a, b) => (a !== null && b ? ((a - b) / Math.abs(b)) * 100 : null);
    let rows = row('营收', j.revenue.actual, j.revenue.expected, j.revenue.surprise_pct,
      j.revenue.year_ago, j.revenue.yoy_pct, money);
    for (const [basis, name] of [['non_gaap', 'EPS non-GAAP'], ['gaap', 'EPS GAAP']]) {
      const a = val(x[`eps_${basis}`]);
      if (a === null) continue;
      const ya = val(x[`eps_${basis}_year_ago`]);
      const mine = j.eps.basis === basis;     // 只有口径对上的那一行才和预期比
      rows += row(name, a, mine ? j.eps.expected : null, mine ? j.eps.surprise_pct : null,
        ya, yoy(a, ya), fmtEps);
    }
    for (const [key, name] of [['operating_income_gaap', '营业利润 GAAP'], ['net_income_gaap', '净利润 GAAP']]) {
      if (x[key]) rows += row(name, val(x[key]), null, null, null, null, money);
    }
    html += '<div class="scroll"><table class="nums"><thead><tr><th></th><th>实际</th><th>预期</th>'
      + `<th>差</th><th>去年同期</th><th>同比</th></tr></thead><tbody>${rows}</tbody></table></div>`;
    const gm = [['gross_margin_gaap', 'GAAP'], ['gross_margin_non_gaap', 'non-GAAP']]
      .filter(([k]) => x[k]).map(([k, n]) => `${n} ${x[k].raw}%`);
    if (gm.length) html += `<div class="kv"><span>毛利率</span><span>${esc(gm.join(' · '))}</span></div>`;
  }

  if (j.guidance.length) {
    html += '<h4>公司给的指引</h4>';
    for (const g of j.guidance) {
      const f = (v) => (g.metric === 'revenue' || (v !== null && Math.abs(v) >= 1e5) ? fmtMoney(v, ccy)
        : (v === null ? '—' : `${+v.toFixed(2)}${/margin|率/.test(g.metric + g.label) ? '%' : ''}`));
      const range = g.low !== null && g.high !== null ? `${f(g.low)} – ${f(g.high)}` : f(g.mid);
      const cmp = g.verdict
        ? `<br><small class="${pctCls(g.surprise_pct)}">预期 ${esc(f(g.expected))}，`
          + `${GUIDE_VERDICT[g.verdict]} ${esc(fmtPct(g.surprise_pct))}</small>` : '';
      html += `<div class="kv"><span>${esc(g.label)}<small> ${esc(g.period)}</small></span>`
        + `<span>${esc(range)}${cmp}</span></div>`;
    }
  }

  if (x.highlights.length) {
    html += '<h4>要点</h4>' + x.highlights.map((h) => (
      `<div class="kv"><span>${esc(h.label)}</span><span>${esc(h.raw)}${esc(h.unit)}</span></div>`)).join('');
  }

  const notes = [...j.notes];
  if (quarterly && !j.eps.verdict && j.eps.basis_note) notes.push(`EPS：${j.eps.basis_note}`);
  for (const d of rec.dropped || []) notes.push(`「${d.field}」没通过核对（${d.reason}），已丢掉`);
  html += notes.map((n) => `<div class="note">${esc(n)}</div>`).join('');

  if (x.summary) html += `<h4>模型写的摘要（没有逐字核对）</h4><div class="ai">${esc(x.summary)}</div>`;

  const quotes = Object.keys(FIGURE_LABELS).filter((k) => x[k])
    .map((k) => `${esc(FIGURE_LABELS[k])}：${esc(x[k].raw)}<q>${esc(x[k].quote)}</q>`);
  if (quotes.length) {
    const when = j.consensus_at ? `预期存于 ${esc(localText(j.consensus_at))}（本地时间）。` : '';
    html += `<details><summary>数字出处（${quotes.length} 项，都在新闻稿原文里逐字找到）</summary>`
      + `${when}${quotes.join('')}</details>`;
  }
  return html;
}

function flashCard(rec) {
  const x = rec.extraction;
  const done = rec.status === 'complete';
  const period = done ? [x.fiscal_period, REPORT_TYPE[x.report_type]].filter(Boolean).join(' · ') : '业绩 8-K';
  const links = (rec.urls.exhibit ? `<a href="${esc(rec.urls.exhibit)}" target="_blank" rel="noopener">新闻稿 ↗</a>` : '')
    + `<a href="${esc(rec.urls.index)}" target="_blank" rel="noopener">8-K ↗</a>`;
  let html = `<div class="card fl" id="fl-${esc(rec.accession)}">`
    + `<div class="fl-head"><span class="tk">${esc(rec.ticker)}</span>`
    + `<span class="pd">${esc(period)}</span><span class="lk">${links}</span></div>`
    + `<div class="when">到 EDGAR：美东 ${esc(etText(new Date(rec.accepted_at).toLocaleString('sv-SE', { timeZone: 'America/New_York' }).replace(' ', 'T')))}`
    + ` · 本地 ${esc(localText(rec.accepted_at))} · ${esc(ageText(rec.accepted_at))}</div>`;
  if (done) {
    html += flashBody(rec);
  } else {
    const failed = rec.status === 'failed';
    html += `<div class="st${failed ? ' msg err' : ''}">${esc(failed ? `抽取失败：${rec.error}` : (FLASH_STATUS[rec.status] || rec.status))}</div>`;
    if (rec.body) html += `<div class="st">${esc(rec.body)}</div>`;
    if (failed || rec.status === 'no_llm') {
      html += `<div style="margin-top:10px"><button class="btn ghost" data-retry="${esc(rec.accession)}">重新抽取</button></div>`;
    }
  }
  return html + '</div>';
}

let flashTimer = null;

async function loadFlash(focus) {
  $('error').hidden = true;
  clearTimeout(flashTimer);
  const { items, status } = await api('/api/feed/flash?limit=40');
  const today = new Date().toISOString().slice(0, 10);
  const upcoming = Object.entries(status.calendar || {}).filter(([, d]) => d >= today)
    .sort((a, b) => a[1].localeCompare(b[1])).slice(0, 6)
    .map(([t, d]) => `${esc(t)} ${esc(d.slice(5))}`);
  $('flash-status').innerHTML = [
    status.error ? `<span class="msg err">${esc(status.error)}</span>`
      : (status.watching ? `盯着 <b>${(status.tickers || []).length}</b> 家` : '后台轮询还没开始'),
    (status.hot || []).length ? `今天前后出财报：<b>${esc(status.hot.join('、'))}</b>` : '',
    upcoming.length ? `接下来：${upcoming.join(' · ')}` : '',
    status.llm ? `抽取用 ${esc(status.model)}${status.fallback_model ? `（失败换 ${esc(status.fallback_model)}）` : ''}`
      : '<b>没配 API key</b>，只推「8-K 到了」不抽数字',
    // 服务器挂了这个页面自己也打不开，所以没配带外心跳时在这里提醒一句
    !status.heartbeat || !status.heartbeat.configured ? '<b>没配心跳告警</b>，服务器挂了不会有人通知你'
      : (status.heartbeat.error ? `<span class="msg err">心跳没报上去：${esc(status.heartbeat.error)}</span>` : ''),
  ].filter(Boolean).join(' · ');
  $('flash-list').innerHTML = items.length ? items.map(flashCard).join('')
    : '<div class="empty">还没有速报。<br>watchlist 里的公司交了业绩 8-K，这里就会出现一张卡片。</div>';
  if (focus) {
    const el = document.getElementById(`fl-${focus}`);
    if (el) el.scrollIntoView({ block: 'start' });
  }
  // 有正在处理的：过几秒自己再看一眼，不用手动刷新
  if (items.some((r) => r.status === 'processing')) {
    flashTimer = setTimeout(() => { if (!$('view-flash').hidden) loadFlash().catch(showError); }, 5000);
  }
}

$('flash-list').addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-retry]');
  if (!btn) return;
  btn.disabled = true;
  btn.textContent = '正在重新抽取……';
  try {
    await api(`/api/feed/flash/${btn.dataset.retry}/retry`, {});
  } catch (err) {
    showError(err);
  }
  loadFlash().catch(showError);
});

// ---------------------------------------------------------------- 持仓风险

const KIND_LABEL = { pm: '组合保证金', margin: 'Reg-T 保证金', cash: '现金户' };
const LEVEL_LABEL = { red: '有红线', amber: '有黄线', ok: '线内' };

function portfolioCard(acct, newKeys, many) {
  const items = acct.items.map((it) => {
    const isNew = newKeys.has(`${acct.id}|${it.key}`);
    return `<div class="pf-item ${it.tone}${isNew ? ' new' : ''}"><i></i>`
      + `<span>${isNew ? '<b class="tag">新</b>' : ''}${esc(it.text)}</span></div>`;
  }).join('');
  const name = acct.label ? `${esc(acct.label)} <small>${esc(acct.id)}</small>` : esc(acct.id);
  return '<div class="card pf">'
    + `<div class="fl-head"><span class="tk">${many || acct.label ? name : '持仓'}</span>`
    + `<span class="pd">${esc(KIND_LABEL[acct.kind] || '未设账户类型')}</span>`
    + `<span class="lk"><span class="vd ${acct.level === 'red' ? 'miss' : (acct.level === 'ok' ? 'beat' : 'warn')}">`
    + `${LEVEL_LABEL[acct.level]}</span></span></div>`
    + `<div class="st">${esc(acct.brief)}</div>`
    + (items || '<div class="quiet-note">没有超线的条目。</div>') + '</div>';
}

async function loadPortfolio() {
  $('error').hidden = true;
  const data = await api('/api/feed/portfolio');
  const st = data.state;
  if (!data.configured) {
    $('portfolio-status').textContent = '';
    $('portfolio-list').innerHTML = '<div class="empty">还没接上持仓面板。<br>'
      + '在服务器的 deploy/.env 里配 PORTFOLIO_ALERTS_URL 后重启。</div>';
    return;
  }
  const parts = [];
  if (st && st.as_of) parts.push(`数据截至 <b>${esc(st.as_of.slice(5).replace('-', '/'))}</b> 收盘`);
  if (st && st.changed_at) parts.push(`${esc(ageText(st.changed_at))}有变化`);
  if (data.error) parts.push(`<span class="msg err">现在读不到面板：${esc(data.error)}</span>`);
  parts.push('这是上一份报表的收盘数，不是实时价');
  $('portfolio-status').innerHTML = parts.join(' · ');
  if (!st || !st.accounts.length) {
    $('portfolio-list').innerHTML = `<div class="empty">${data.error ? '还没读到过持仓面板的结论。'
      : '持仓面板里还没有账户。'}</div>`;
    return;
  }
  const newKeys = new Set(st.new || []);
  $('portfolio-list').innerHTML = st.accounts
    .map((a) => portfolioCard(a, newKeys, st.accounts.length > 1)).join('')
    + (st.notes || []).map((n) => `<div class="banner">${esc(n)}</div>`).join('')
    + ((st.gone || []).length ? `<div class="quiet-note" style="padding:0 4px">比上一次少了 ${st.gone.length} 条。</div>` : '');
}

// ---------------------------------------------------------------- 推送

const pushSupported = () => 'serviceWorker' in navigator && 'PushManager' in window
  && 'Notification' in window;
const standalone = () => window.matchMedia('(display-mode: standalone)').matches
  || navigator.standalone === true;
const isIos = () => /iPhone|iPad|iPod/.test(navigator.userAgent)
  || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);

function b64ToBytes(b64) {
  const s = atob(b64.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (b64.length % 4)) % 4));
  return Uint8Array.from(s, (c) => c.charCodeAt(0));
}

function deviceLabel() {
  const ua = navigator.userAgent;
  if (/iPhone/.test(ua)) return 'iPhone';
  if (isIos()) return 'iPad';
  if (/Android/.test(ua)) return 'Android';
  if (/Mac/.test(ua)) return 'Mac';
  if (/Windows/.test(ua)) return 'Windows';
  return '浏览器';
}

async function currentSub() {
  if (!pushSupported()) return null;
  const reg = await navigator.serviceWorker.getRegistration();
  return reg ? reg.pushManager.getSubscription() : null;
}

function pushMsg(text, cls) {
  $('push-msg').textContent = text || '';
  $('push-msg').className = `msg ${cls || ''}`;
  $('push-msg').hidden = !text;
}

function checkedTopics() {
  return [...document.querySelectorAll('#push-topics input:checked')].map((el) => el.value);
}

async function loadSettings() {
  $('error').hidden = true;
  $('install-hint').hidden = !(isIos() && !standalone());
  const btn = $('push-toggle');
  btn.disabled = true;
  const cfg = state.pushCfg = await api('/api/push/config');
  const sub = await currentSub();
  state.device = sub ? await api('/api/push/device', { endpoint: sub.endpoint }) : null;
  const on = !!(sub && state.device && state.device.subscribed);

  let why = '';
  if (!cfg.enabled) why = cfg.reason || '服务器没开推送';
  else if (!pushSupported()) {
    why = isIos() && !standalone() ? '先把这个页面添加到主屏幕（见下面）' : '这个浏览器不支持网页推送';
  } else if (Notification.permission === 'denied') why = '系统设置里把这个网站的通知关掉了，要先去打开';

  $('push-title').textContent = on ? '通知已开启' : '通知未开启';
  $('push-sub').textContent = why || (on ? `共 ${cfg.devices} 台设备订阅` : '有新动作的报告出来时提醒这台设备');
  btn.textContent = on ? '关闭' : '开启';
  btn.className = on ? 'btn ghost' : 'btn';
  btn.disabled = !on && !!why;
  btn.dataset.on = on ? '1' : '';
  $('push-test-row').hidden = !on;

  const mine = on ? state.device.topics : cfg.topics.filter((t) => t.default).map((t) => t.id);
  $('push-topics').innerHTML = cfg.topics.map((t) => (
    `<label class="row"><div class="grow">${esc(t.label)}</div>`
    + `<input type="checkbox" value="${esc(t.id)}"${mine.includes(t.id) ? ' checked' : ''}></label>`
  )).join('');
  if (on && state.device.last_error) pushMsg(`上次推送失败：${state.device.last_error}`, 'err');
}

async function enablePush() {
  const perm = await Notification.requestPermission();
  if (perm !== 'granted') throw new Error('没有拿到通知权限');
  const reg = await navigator.serviceWorker.ready;
  const options = { userVisibleOnly: true, applicationServerKey: b64ToBytes(state.pushCfg.public_key) };
  let sub;
  try {
    sub = await reg.pushManager.subscribe(options);
  } catch (e) {
    // 服务器换过密钥：旧订阅绑的是旧公钥，要先退掉再订
    const old = await reg.pushManager.getSubscription();
    if (!old) throw e;
    await old.unsubscribe();
    sub = await reg.pushManager.subscribe(options);
  }
  await api('/api/push/subscribe',
    { subscription: sub.toJSON(), topics: checkedTopics(), label: deviceLabel() });
}

async function disablePush() {
  const sub = await currentSub();
  if (!sub) return;
  await api('/api/push/unsubscribe', { endpoint: sub.endpoint });
  await sub.unsubscribe();
}

$('push-toggle').addEventListener('click', async () => {
  const btn = $('push-toggle');
  const turningOn = !btn.dataset.on;
  btn.disabled = true;
  pushMsg('');
  try {
    await (turningOn ? enablePush() : disablePush());
    await loadSettings();
    if (turningOn) pushMsg('已开启。点「发送」试一条。', 'ok');
  } catch (e) {
    pushMsg(e.message || String(e), 'err');
    btn.disabled = false;
  }
});

$('push-topics').addEventListener('change', async () => {
  const sub = await currentSub();
  if (!sub || !$('push-toggle').dataset.on) return;    // 没订阅时只是预选，开启时一起提交
  try {
    await api('/api/push/subscribe',
      { subscription: sub.toJSON(), topics: checkedTopics(), label: deviceLabel() });
    pushMsg('已保存。', 'ok');
  } catch (e) {
    pushMsg(e.message, 'err');
  }
});

$('push-test').addEventListener('click', async () => {
  const sub = await currentSub();
  if (!sub) return;
  $('push-test').disabled = true;
  try {
    await api('/api/push/test', { endpoint: sub.endpoint });
    pushMsg('已发出。没弹出来的话，看看系统的通知设置和专注模式。', 'ok');
  } catch (e) {
    pushMsg(e.message, 'err');
  } finally {
    $('push-test').disabled = false;
  }
});

$('reset').addEventListener('click', async () => {
  if ('caches' in window) {
    for (const k of await caches.keys()) if (k.startsWith('pwa-')) await caches.delete(k);
  }
  location.reload();
});

// ---------------------------------------------------------------- 登录（服务器配了 FEED_TOKEN 才会出现）

function showLogin() {
  $('login').hidden = false;
  $('login-token').focus();
}

$('login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('login-msg').hidden = true;
  try {
    await api('/api/feed/login', { token: $('login-token').value });
    $('login-token').value = '';
    $('login').hidden = true;
    route();
  } catch (err) {
    $('login-msg').textContent = err.message;
    $('login-msg').hidden = false;
  }
});

// ---------------------------------------------------------------- 路由

const TITLES = { today: '今日', flash: '财报', portfolio: '持仓', events: '动态', settings: '设置' };

async function route() {
  const hash = location.hash.replace(/^#/, '');
  const flash = /^flash(?:\/([\d-]+))?$/.exec(hash);
  const view = flash ? 'flash'
    : (['events', 'settings', 'portfolio'].includes(hash) ? hash : 'today');
  for (const v of Object.keys(TITLES)) $(`view-${v}`).hidden = v !== view;
  document.querySelectorAll('.bottom a').forEach((a) => {
    if (a.dataset.view === view) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });
  $('title').textContent = TITLES[view];
  if (view !== 'today') $('stage').hidden = true;
  $('refresh').classList.add('spin');
  try {
    if (view === 'today') await loadToday(MODES.includes(hash) ? hash : null);
    else if (view === 'flash') await loadFlash(flash[1]);
    else if (view === 'portfolio') await loadPortfolio();
    else if (view === 'events') await loadEvents();
    else await loadSettings();
  } catch (e) {
    showError(e);
  } finally {
    $('refresh').classList.remove('spin');
  }
}

$('tabs').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-mode]');
  if (btn && !btn.disabled) location.hash = btn.dataset.mode;
});

$('events-list').addEventListener('click', (e) => {
  const row = e.target.closest('.ev');
  const hash = row && /#([\w/-]+)$/.exec(row.dataset.url || '');
  if (hash) location.hash = hash[1];
});

$('refresh').addEventListener('click', route);
window.addEventListener('hashchange', route);
// 从后台切回来（早上点开通知）时拿最新的，不用手动刷新
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && $('login').hidden) route();
});

if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('sw.js').catch(() => { /* 没有 SW 页面照常能用，只是不能离线和推送 */ });
  // 点通知时如果页面已经开着，SW 让它跳到对应的报告
  navigator.serviceWorker.addEventListener('message', (e) => {
    if (e.data && e.data.type === 'open' && typeof e.data.hash === 'string') {
      if (location.hash === e.data.hash) route(); else location.hash = e.data.hash;
    }
  });
}

route();
