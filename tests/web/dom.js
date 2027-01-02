// 网页脚本测试用的假浏览器：只有这些页面用到的那点 DOM，图表库换成记录参数的替身。
// 用法见 tests/test_web_pages.py。
const fs = require("fs"), path = require("path"), vm = require("vm");
const STATIC = path.join(__dirname, "../../static");

class Node_ {
  constructor(tag) {
    Object.assign(this, { tag, children: [], style: {}, dataset: {}, listeners: {}, title: "", value: "",
      checked: false, hidden: false, disabled: false, offsetHeight: 60, clientWidth: 1000 });
    const cls = this._cls = new Set();
    this.classList = {
      add: (...c) => c.forEach((x) => cls.add(x)), remove: (...c) => c.forEach((x) => cls.delete(x)),
      contains: (c) => cls.has(c),
      toggle: (c, on = !cls.has(c)) => { on ? cls.add(c) : cls.delete(c); return on; },
    };
  }
  get className() { return [...this._cls].join(" "); }
  set className(v) { this._cls.clear(); String(v).split(/\s+/).filter(Boolean).forEach((c) => this._cls.add(c)); }
  get textContent() { return this.children.map((c) => c.text ?? c.textContent).join(""); }
  set textContent(v) { this.children = v === "" || v == null ? [] : [{ text: String(v) }]; }
  get innerHTML() { return this._html ?? ""; }
  set innerHTML(v) { this._html = v; this.children = v ? [new Node_("div")] : []; }
  get firstChild() { return this.children[0]; }
  get options() { return this.children; }
  appendChild(c) { this.children.push(c); return c; }
  append(...cs) { cs.forEach((c) => this.children.push(typeof c === "object" ? c : { text: String(c) })); }
  replaceChildren(...cs) { this.children = []; this.append(...cs); }
  add(option) { this.children.push(option); if (!this.value) this.value = String(option.value); }
  addEventListener(type, f) { (this.listeners[type] ||= []).push(f); }
  async fire(type, e = {}) { for (const f of this.listeners[type] || []) await f({ target: this, preventDefault() {}, ...e }); }
  querySelectorAll() { return this.children.filter((c) => c.tag); }
  getBoundingClientRect() { return { top: 0 }; }
  closest() { return this; }
  setAttribute() {} remove() {} select() {} focus() {} showModal() {} close() {}
  child(tag) { return this.appendChild(new Node_(tag)); }
  createTHead() { return this.child("thead"); }
  createTBody() { return this.child("tbody"); }
  insertRow() { return this.child("tr"); }
  insertCell() { return this.child("td"); }
}

// 打开一个页面脚本：file 是 static/ 下的 .js，或者带内嵌脚本的 .html
function open(file, fetch, extra = {}) {
  let code = fs.readFileSync(path.join(STATIC, file), "utf8");
  if (file.endsWith(".html")) code = code.match(/<script>([\s\S]*)<\/script>/)[1];
  const ids = {}, charts = {}, clip = [], docListeners = {};
  const get = (id) => (ids[id] ||= Object.assign(new Node_("div"), { id }));
  get("years").value = "3";
  const cards = [["typeQ", "quarterly"], ["typeA", "annual"]].map(([id, type]) => {
    const c = get(id); c.dataset.type = type; c.classList.add("selected"); return c;
  });
  const document = {
    getElementById: get, documentElement: {}, body: new Node_("body"), title: "",
    createElement: (t) => new Node_(t), createTextNode: (t) => ({ text: String(t) }),
    querySelector: () => new Node_("div"), execCommand: () => true,
    querySelectorAll: (q) => q.startsWith(".type-card")
      ? cards.filter((c) => !q.includes("selected") || c.classList.contains("selected")) : [],
    addEventListener: (type, f) => { docListeners[type] = f; },
  };
  const ctx = {
    document, fetch, console, setTimeout, clearTimeout, URLSearchParams, Intl, Date,
    window: { addEventListener() {}, scrollTo() {}, scrollY: 0 }, confirm: () => true,
    location: { search: "", hash: "" }, history: { replaceState() {} },
    getComputedStyle: () => ({ getPropertyValue: (n) => n }), requestAnimationFrame: (f) => f(),
    navigator: { clipboard: { writeText: async (t) => { clip.push(t); } } },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    Option: function (text, value) { return Object.assign(new Node_("option"), { text, value }); },
    echarts: { connect() {}, init: (el) => {
      const c = { setOption(o) { c.opt = o; charts[el.id] = c; }, resize() {}, dispose() { delete charts[el.id]; }, off() {}, on() {} };
      return c;
    } }, ...extra,
  };
  vm.createContext(ctx);
  vm.runInContext(code, ctx, { filename: file });
  return { ctx, get, charts, clip, click: (target) => docListeners.click({ target }),
           run: (code_) => vm.runInContext(code_, ctx) };
}

// 图表第 i 期的悬停文字（去掉标签）
function tip(chart, i) {
  const x = [].concat(chart.opt.xAxis)[0].data[i];
  const ps = chart.opt.series.map((s, k) => {
    const v = s.data[i];
    return { marker: "", seriesName: s.name, seriesIndex: k, dataIndex: i, axisIndex: s.xAxisIndex || 0, axisValue: x,
             value: v && typeof v === "object" ? v.value : v };
  });
  return chart.opt.tooltip.formatter(ps).replace(/<br>/g, "\n").replace(/<[^>]+>|&nbsp;/g, "");
}

const reply = (body, status = 200) => ({ ok: status < 300, status, headers: { get: () => null },
  json: async () => { if (typeof body === "string") throw new SyntaxError("not json"); return body; } });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const never = () => new Promise(() => {});

module.exports = { open, tip, reply, sleep, never };
