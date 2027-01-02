# -*- coding: utf-8 -*-
"""网页脚本的行为：用 node 把 static/ 里的页面脚本真跑一遍，网络换成写死的回应。

语法检查（test_static_js.py）只能发现整份脚本跑不起来；切换、竞态、提示被顶掉这类问题得跑起来才看得见。
假浏览器在 tests/web/dom.js。本机没有 node 时跳过。
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
DOM = Path(__file__).resolve().parent / "web" / "dom.js"
pytestmark = pytest.mark.skipif(NODE is None, reason="没有 node")


def run(body: str, **data) -> dict:
    """跑一段脚本，返回它 out({...}) 出来的东西。data 里的名字在脚本里可以直接用。"""
    script = (f"const {{ open, tip, reply, sleep, never }} = require({json.dumps(str(DOM))});\n"
              + "".join(f"const {k} = {json.dumps(v)};\n" for k, v in data.items())
              + "const out = (o) => { console.log(JSON.stringify(o)); process.exit(0); };\n"
              + f"(async () => {{\n{body}\n}})().catch((e) => {{ console.error(e); process.exit(1); }});")
    r = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, encoding="utf-8",
                       timeout=30)
    assert r.returncode == 0 and r.stdout, r.stderr
    return json.loads(r.stdout.splitlines()[-1])


QUARTERS = ["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30"]


def fin(ticker="ABC", ends=QUARTERS, freq="quarterly", warning=None, fcf=None):
    """一份最小的 /api/financials 回应：营收从 100M 起每期加 10M。"""
    n = len(ends)
    rev = [100e6 + 10e6 * i for i in range(n)]
    none = [None] * n
    return {
        "ticker": ticker, "name": ticker, "cik": 1, "freq": freq, "warning": warning, "taxonomy": "us-gaap",
        "periods": [{"end": e, "label": e[:7]} for e in ends],
        "income": {"revenue": rev, "cogs": none, "opex": none, "rnd": none, "sga": none, "op_income": none,
                   "pretax_income": none, "income_tax": none, "net_income": [v / 10 for v in rev],
                   "eps_diluted": [1.0 + i for i in range(n)], "shares_diluted": [1e9] * n,
                   "op_income_derived": none, "margins": {"gross": none, "operating": none, "net": [0.1] * n}},
        "cashflow": {"ocf": none, "fcf": fcf or none, "capex": none, "buyback": [5e6] * n, "dividends": none,
                     "sbc": [2e6] * n},
        "balance": {"cash": [1e9] * n, "securities": none, "total_debt": none}, "oneoff": {}, "ttm": {}}


# ---------------------------------------------------------------- 图表页

def test_yoy_looks_up_the_period_a_year_earlier():
    """缺一季时往前数四格会数到五个季度前：2026-06-30 该和 2025-06-30 比，不是 2025-03-31。"""
    ends = [e for e in QUARTERS if e != "2025-12-31"]
    r = run("""
      const h = open("dashboard.js", async (u) => u.includes("/financials/") ? reply(d) : never());
      h.get("ticker").value = "ABC"; await h.run("load()");
      const yoy = h.charts.cIncome.opt.series.find((s) => s.name === "营收 YoY%").data;
      out({ yoy, tip: tip(h.charts.cEps, 4) });""", d=fin(ends=ends))
    # 营收依次是 100 110 120 130 140（缺的那季不占位）
    assert [v and round(v, 4) for v in r["yoy"]] == [None, None, None, 0.3, round(140 / 110 - 1, 4)]
    assert "YoY +150.0%" in r["tip"]            # EPS 5.0 对 2.0


def test_compare_failure_does_not_hide_the_warning():
    r = run("""
      const h = open("dashboard.js", async (u) => u.includes("/financials/ABC") ? reply(d)
        : u.includes("/financials/") ? reply({ detail: "x" }, 404) : never());
      h.get("ticker").value = "ABC"; h.get("compare").value = "ZZZZ";
      await h.run("load()"); await sleep(5);
      out({ text: h.get("status").textContent, cls: h.get("status").className });""",
            d=fin(warning="季度申报存在断档"))
    assert "季度申报存在断档" in r["text"] and "对比票 ZZZZ 加载失败" in r["text"]


def test_switching_to_annual_keeps_the_ticker_that_was_asked_for():
    """外国发行人只有年报，页面自动改取年度；等待时输入框已经打了别的代码的一半。"""
    r = run("""
      const urls = []; let release; const gate = new Promise((r) => { release = r; });
      const h = open("dashboard.js", async (u) => {
        urls.push(u);
        if (!u.includes("/financials/")) return never();
        if (u.includes("quarterly")) { await gate; return reply({ detail: "只有年报", code: "annual_only" }, 404); }
        return reply(d);
      });
      h.get("ticker").value = "ASML"; const p = h.run("load()");
      h.get("ticker").value = "NV"; release(); await p;
      out({ urls: urls.filter((u) => u.includes("/financials/")), coname: h.get("coname").textContent });""",
            d=fin("ASML", ends=["2024-12-31", "2025-12-31"], freq="annual"))
    assert [u.split("?")[0] for u in r["urls"]] == ["/api/financials/ASML"] * 2
    assert "ASML" in r["coname"]


def test_changing_years_does_not_refetch_the_other_cards():
    r = run("""
      const urls = [];
      const h = open("dashboard.js", async (u) => { urls.push(u.split("?")[0]);
        return u.includes("/financials/") ? reply({ ...d, ticker: u.split("/")[3].split("?")[0] }) : never(); });
      const others = () => urls.splice(0).filter((u) => /insider|offering|ticker_card/.test(u)).length;
      const seen = [];
      h.get("ticker").value = "ABC"; await h.run("load()"); seen.push(others());
      await h.get("years").fire("change"); await sleep(5); seen.push(others());
      await h.get("go").fire("click"); await sleep(5); seen.push(others());         // 手动点加载：重取
      h.get("ticker").value = "XYZ"; await h.get("years").fire("change"); await sleep(5); seen.push(others());
      out(seen);""", d=fin())
    assert r == [3, 0, 3, 3]


def test_negative_free_cash_flow_has_no_percentage():
    r = run("""
      const h = open("dashboard.js", async (u) => u.includes("/financials/") ? reply(d) : never());
      h.get("ticker").value = "ABC"; await h.run("load()");
      out([tip(h.charts.cCashflow, 0), tip(h.charts.cCashflow, 1)]);""",
            d=fin(fcf=[20e6, -20e6, 1e6, 1e6, 1e6, 1e6]))
    assert "= FCF 的 25%" in r[0] and "SBC = FCF 的 10%" in r[0]
    assert "FCF 为负" in r[1] and "%" not in r[1].split("股东回报")[1]


ATM = {"date": "2026-06-01", "form": "424B5", "usd": 1e9, "shares": None, "amendment": False, "rollover": False,
       "close": 10, "close_date": "2026-06-01", "close_src": "行情", "url": "https://www.sec.gov/a"}
SALE = {"shares": 5e6, "avg_price": 10, "kind": "sale", "proceeds_kind": "gross", "window_start": "2026-06-01",
        "window_end": "2026-08-01", "program_date": "2026-06-01", "program_usd": 1e9, "program_rollover": True,
        "source_form": "10-Q", "source_date": "2026-08-05", "source_url": "https://www.sec.gov/q"}
PRICED = {"date": "2025-02-03", "date_kind": "定价日", "price": 5.0, "who_label": "一级发行", "shares": 1e6,
          "form": "424B5", "url": "https://www.sec.gov/p", "trading_days_since": 300}


def offer_line(**kw):
    d = {"lookback_years": 3, "offering": None, "atm_programs": [], "atm_sales": None, "unread": 0,
         "warning": None, **kw}
    return run("""const h = open("dashboard.js", never); h.ctx.D = d; h.run("renderOffering(D)");
                  out(h.get("offerLine").textContent);""", d=d)


def test_rollover_only_is_not_called_no_atm():
    text = offer_line(atm_programs=[{**ATM, "rollover": True}, {**ATM, "date": "2026-05-01", "amendment": True}],
                      atm_sales={"report": None, "entries": [SALE]})
    assert "没有开 ATM" not in text
    assert "没有新开 ATM 额度，有 1 次旧额度续展、1 次修订，最近一次 2026-06-01" in text and "卖出 500 万股" in text
    assert "也没有开 ATM" in offer_line()
    assert "；开过 1 次 ATM 额度" in offer_line(atm_programs=[ATM])


def test_net_proceeds_are_labelled():
    net = offer_line(atm_programs=[ATM], atm_sales={"report": None, "entries": [{**SALE, "proceeds_kind": "net"}]})
    assert "均价 $10.00（净收入口径，已扣佣金）" in net
    assert "净收入口径" not in offer_line(atm_programs=[ATM], atm_sales={"report": None, "entries": [SALE]})


def test_unread_prospectuses_change_the_headline():
    assert offer_line(offering=PRICED).startswith("最近定价增发 2025-02-03")
    assert offer_line(offering=PRICED, unread=1).startswith("更新的 1 份招股书没读到，读到的最近一次定价增发 2025-02-03")
    assert "读到的招股书里没有定价增发" in offer_line(unread=2)


def test_insider_csv_names_the_security():
    row = {"date": "2026-01-02", "filed": "2026-01-03", "owner": "A", "role": "dir", "kind": "buy", "code": "P",
           "shares": 1000, "price": 60.57, "value": 60570, "after": None, "indirect": False, "nature": None,
           "security": "Common Shares (2330.TW)", "form": "4", "late_days": 0, "url": "u"}
    r = run("""const h = open("dashboard.js", never);
               h.ctx.R = { rows: [row] }; h.run("state.insData = R; state.data = { ticker: 'TSM', adr_ratio: 5 }");
               const b = h.get("btn"); b.dataset.csv = "insider"; h.click(b); await sleep(5);
               out(h.clip[0].split("\\n"));""", row=row)
    assert r[0].endswith("证券,原文") and r[1].endswith("Common Shares (2330.TW)（股数与价格不是 ADR 口径）,u")


def test_segment_note_follows_the_axis():
    axis = {"key": "segment", "label": "经营分部", "periods": [{"end": "2026-06-30", "label": "Jun"}],
            "members": [{"key": "a", "label": "Cloud"}], "series": [[100.0]], "other": None, "total": [100.0],
            "reconciled": [True], "derived": [False], "note": None}
    part = {**axis, "key": "product", "label": "业务线", "series": [[75.0]], "reconciled": [False],
            "note": "对不上的说明"}
    r = run("""
      const h = open("dashboard.js", async (u) => u.includes("/financials/") ? reply(d)
        : u.includes("/segments/") ? reply({ axes, concentration: null, warning: null }) : never());
      h.get("ticker").value = "ABC"; await h.run("load()"); await sleep(5);
      const first = [h.get("segWarn").textContent, tip(h.charts.cSegments, 0)];
      h.get("segAxis").children[1].onclick();
      out([...first, h.get("segWarn").textContent, h.get("segWarn").style.display]);""",
            d=fin(), axes=[part, axis])
    assert r[0] == "⚠ 对不上的说明" and "各项合计是总营收的 75%" in r[1]
    assert r[2] == "" and r[3] == "none"


# ---------------------------------------------------------------- PE 表、首页

def test_refresh_interrupted_by_a_restart_says_so():
    r = run("""
      const seq = [{ status: "running", done: 4, total: 20, current: "GOOG" }, { status: "idle" }]; let k = 0;
      const h = open("watchlist.js", async (u) => u === "/api/pe_rank" ? reply({}, 404) : reply(seq[Math.min(k++, 1)]),
                     { setTimeout: (f) => setTimeout(f, 2) });
      await h.run("poll()"); await sleep(30);
      out({ text: h.get("status").textContent, off: h.get("refresh").disabled });""")
    assert "刷新被中断" in r["text"] and r["off"] is False


LIST_PAGE = """
      const box = { ...(typeof stored === "undefined" ? {} : stored) }, urls = [];
      const localStorage = { getItem: (k) => box[k] ?? null, setItem: (k, v) => { box[k] = v; }, removeItem: (k) => { delete box[k]; } };
      let bad = typeof refuse !== "undefined";
      const h = open("watchlist.js", async (u) => {
        urls.push(decodeURIComponent(u));
        if (u.startsWith("/api/pe_rank/watchlist")) {
          if (u.includes("?") && bad) { bad = false; return reply({ detail: "股票代码格式不对" }, 400); }
          return reply({ default: ["NVDA", "MSTR", "COIN"], tickers: [] });
        }
        return u.startsWith("/api/pe_rank/status") ? reply({ status: "idle" }) : reply({}, 404);
      }, { localStorage });
      const chips = () => h.get("chips").children.map((c) => c.children[0].text);
      const chip = (t) => h.get("chips").children.find((c) => c.textContent.startsWith(t));
      h.get("editor").style.display = "none";
      await h.get("edit").fire("click");
"""


def test_editing_the_watchlist_stays_in_this_browser():
    r = run(LIST_PAGE + """
      await chip("MSTR").children.at(-1).fire("click");
      await chip("COIN").children.at(-1).fire("click");
      const pending = h.get("editStatus").textContent;
      h.get("addInput").value = "pltr, brk.b nvda";              // 没点「添加」直接保存
      await h.get("saveEdit").fire("click");
      const failed = [h.get("editor").style.display, h.get("editStatus").textContent, box["wl.list"] ?? null];
      await h.get("saveEdit").fire("click");
      out({ pending, failed, closed: h.get("editor").style.display, kept: JSON.parse(box["wl.list"]), last: urls.at(-1) });""",
            refuse=True)
    assert r["pending"] == "删掉 MSTR、COIN（还没保存）"
    assert r["failed"] == ["", "没保存：股票代码格式不对", None]        # 没存上：编辑框留着，改的不丢
    assert r["closed"] == "none" and r["kept"] == {"add": ["PLTR", "BRK-B"], "remove": ["MSTR", "COIN"]}
    assert r["last"] == "/api/pe_rank?add=PLTR,BRK-B&remove=MSTR,COIN"


def test_going_back_to_the_default_list():
    r = run(LIST_PAGE + """
      const before = chips(), off = h.get("resetEdit").disabled;
      await h.get("resetEdit").fire("click");
      const after = chips(), offNow = h.get("resetEdit").disabled;
      await h.get("saveEdit").fire("click");
      out({ first: urls[0], before, off, after, offNow, left: Object.keys(box), said: h.get("status").textContent, last: urls.at(-1) });""",
            stored={"wl.list": '{"add":["PLTR","<x>"],"remove":["COIN"]}'})
    assert r["first"] == "/api/pe_rank?add=PLTR&remove=COIN"             # 存坏的那个不发
    assert r["before"] == ["NVDA", "MSTR", "PLTR"] and r["off"] is False
    assert r["after"] == ["NVDA", "MSTR", "COIN"] and r["offNow"] is True
    assert r["said"] == "现在是默认名单"
    assert r["left"] == [] and r["last"] == "/api/pe_rank"


@pytest.mark.parametrize("junk", ["{", "null", "[]", '{"add":"X"}'])
def test_a_broken_saved_list_falls_back_to_the_default(junk):
    r = run(LIST_PAGE + "out({ first: urls[0], list: chips() });", stored={"wl.list": junk})
    assert r == {"first": "/api/pe_rank", "list": ["NVDA", "MSTR", "COIN"]}


def test_new_tickers_show_up_by_themselves():
    r = run("""
      const table = { rows: [], notes: [], generated_at: "2026-12-26T08:00:00+10:00" };
      const seq = [{ ...table, computing: ["PLTR"], missing: ["ZZZ"] }, { ...table, computing: [], missing: [] }];
      let k = 0;
      const h = open("watchlist.js", async (u) => u === "/api/pe_rank" ? reply(seq[Math.min(k++, 1)]) : reply({ status: "idle" }),
                     { setTimeout: (f) => setTimeout(f, 20) });
      await sleep(5); const first = h.get("pending").textContent;
      await sleep(80); out({ first, then: h.get("pending").textContent, k });""")
    assert "正在算：PLTR" in r["first"] and "还没算出来：ZZZ" in r["first"]
    assert r["then"] == "" and r["k"] == 2                        # 算好就不再重读


def test_an_older_table_never_replaces_the_one_after_saving():
    r = run("""
      const table = (t) => ({ rows: [], notes: [], computing: [], missing: [t], generated_at: "2026-12-26T08:00:00+10:00" });
      let k = 0;
      const h = open("watchlist.js", async (u) => {
        if (u !== "/api/pe_rank") return reply({ status: "idle" });
        if (k++ === 0) { await sleep(40); return reply(table("OLD")); }
        return reply(table("NEW"));
      });
      await h.run("load()"); await sleep(80); out(h.get("pending").textContent);""")
    assert "NEW" in r and "OLD" not in r


def test_lookup_ignores_answers_to_an_older_ticker():
    r = run("""
      const info = (t) => ({ ticker: t, name: t + " Inc", cik: 1, exchanges: [], latest: {} });
      const h = open("index.html", async (u) => {
        if (u.endsWith("/META")) { await sleep(40); return reply(info("META")); }
        if (u.endsWith("/BAD")) { await sleep(40); return reply({ detail: "未找到" }, 404); }
        return u.endsWith("/MSFT") ? reply(info("MSFT")) : reply({}, 404);
      });
      const names = [];
      for (const slow of ["META", "BAD"]) {
        h.get("ticker").value = slow; const p = h.run("lookup()");
        h.get("ticker").value = "MSFT"; await h.run("lookup()"); await p;
        names.push(h.get("coName").textContent, h.get("dashLink").href);
      }
      h.get("ticker").value = "META"; const p = h.run("lookup()");
      h.get("ticker").value = ""; await h.run("lookup()"); await p;
      out([...names, h.get("companyInfo").style.display]);""")
    assert r == ["MSFT Inc（CIK 1）", "/dashboard.html?ticker=MSFT"] * 2 + ["none"]


def test_lookup_failure_is_not_called_not_found():
    r = run("""
      const h = open("index.html", async (u) => u.includes("/company/") ? reply("Internal Server Error", 500) : reply({}, 404));
      h.get("ticker").value = "AAPL"; await h.run("lookup()"); out(h.get("coName").textContent);""")
    assert r == "查询失败（HTTP 500）"


def test_an_earlier_report_offers_a_fresh_run():
    r = run("""
      const sent = [];
      const h = open("index.html", async (u, o) => {
        if (u === "/api/valuation") { sent.push(JSON.parse(o.body)); return reply(sent.length > 1 ? { detail: "停" } : { job_id: "j", earlier: "09:05" }, sent.length > 1 ? 429 : 200); }
        if (u.endsWith("/result")) return { ...reply({}), blob: async () => ({}) };
        return u.endsWith("/j") ? reply({ status: "done", summary: { base: { blend: 5, upside: 0.1 } } }) : reply({}, 404);
      }, { URL: { createObjectURL: () => "", revokeObjectURL() {} } });
      h.ctx.document.createElement("a").constructor.prototype.click = () => {};
      h.get("ticker").value = "MSFT"; await h.get("valBtn").fire("click");
      for (let i = 0; i < 100 && h.get("valBtn").disabled; i++) await sleep(5);
      const text = h.get("valStatus").textContent, btn = h.get("valStatus").children.at(-1);
      await btn.fire("click"); await sleep(20);
      out([text, sent]);""")
    assert "今天 09:05 跑好的那一份" in r[0] and "重新跑" in r[0]
    assert r[1] == [{"ticker": "MSFT"}, {"ticker": "MSFT", "again": True}]


def test_every_model_source_can_be_picked_on_the_page():
    """服务端加了一家，弹窗的下拉框和名字也要跟上。"""
    from app.services import judge_settings as js
    page = (Path(__file__).parents[1] / "static" / "index.html").read_text(encoding="utf-8")
    names = page.split("const PROVIDER_NAME = {")[1].split("}")[0]
    for p in js.MODELS:
        assert f'<option value="{p}">' in page and f"{p}: " in names, p


def test_online_visitors_bring_their_own_key():
    """线上：没填 key 先弹设置；填了只存在浏览器里、跑估值时带上；默认不长期保存；本机不带这些字段。"""
    r = run("""
      const store = () => { const m = {}; return { m, getItem: (k) => m[k] ?? null, setItem: (k, v) => { m[k] = v; }, removeItem: (k) => { delete m[k]; } }; };
      const tab = store(), device = store(), sent = [], calls = [];
      const h = open("index.html", async (u, o = {}) => {
        if (u === "/api/valuation") { sent.push(JSON.parse(o.body)); return reply({ detail: "停" }, 429); }
        if (u.includes("/settings")) calls.push((o.method || "GET") + u.split("/settings")[1]);
        return u.endsWith("/settings") ? reply({ online: true, locked: false, models: { anthropic: ["m1"], openai: ["o1"] } }) : reply({}, 404);
      }, { sessionStorage: tab, localStorage: device });
      await sleep(5);
      const label = () => h.get("judgeNow").textContent, out_ = [label()];
      h.get("ticker").value = "MSFT"; await h.get("valBtn").fire("click");
      out_.push(sent.length, h.get("valStatus").textContent);
      const save = async (key) => { h.get("judgeKey").value = key; await h.get("judgeForm").fire("submit"); await sleep(5); };
      await save("bad key"); out_.push(h.get("judgeStatus").textContent);
      await save(key); out_.push(label(), Object.keys(tab.m).length, Object.keys(device.m).length);
      await h.get("valBtn").fire("click"); await sleep(5);
      h.get("judgeRemember").checked = true; await save("");
      out_.push(sent, Object.keys(tab.m).length, Object.keys(device.m).length, calls);
      out(out_);""", key="k" * 30)
    assert r[0] == "Claude API · m1（要填你自己的 key）"
    assert r[1] == 0 and "先填你自己的 API key" in r[2] and "格式不对" in r[3]
    assert r[4:7] == ["Claude API · m1", 1, 0]
    assert r[7] == [{"ticker": "MSFT", "provider": "anthropic", "model": "m1", "api_key": "k" * 30}]
    assert r[8:10] == [0, 1] and r[10] == ["GET"]           # 保存不经过服务器


@pytest.mark.parametrize("cap,back", [(10, 1), (60, 3)])
def test_default_range_fits_the_download_limit(cap, back):
    """线上一次最多 10 份：默认从三年前起，COST 有 16 份，点了必定失败。"""
    r = run("""
      const h = open("index.html", async (u) => reply({ valuation: true, max_files: cap }));
      await sleep(5); await h.get("modeRange").fire("click");
      out([new Date().getFullYear() - h.get("startY").value, h.get("summary").textContent]);""", cap=cap)
    assert r[0] == back and f"一次最多 {cap} 份" in r[1]
