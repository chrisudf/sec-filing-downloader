# -*- coding: utf-8 -*-
"""手机页的静态文件（static/pwa/）：能不能被装成主屏幕应用，取决于这几个文件互相对得上。

浏览器对 manifest / service worker 的毛病一律不报错，只是悄悄不给「添加到主屏幕」和推送——
所以这里把能在本机查的都查了：manifest 字段、图标尺寸、引用的文件都在、JS 语法、
以及页面的 markdown 渲染（node 里直接跑 app.js 的函数）。
"""
import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

PWA = Path(__file__).resolve().parent.parent / "static" / "pwa"
NODE = shutil.which("node")


def _png_size(path: Path) -> tuple[int, int]:
    head = path.read_bytes()[:26]
    assert head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR", path.name
    return struct.unpack(">II", head[16:24])


def test_manifest_fields_and_icons():
    m = json.loads((PWA / "manifest.json").read_text(encoding="utf-8"))
    assert m["display"] == "standalone"         # iOS 只给 standalone 的主屏幕应用开推送
    assert m["start_url"] == m["scope"] == m["id"] == "/pwa/"
    sizes = set()
    for icon in m["icons"]:
        w, h = _png_size(PWA / icon["src"])
        assert f"{w}x{h}" == icon["sizes"], icon
        sizes.add(icon["sizes"])
    assert {"192x192", "512x512"} <= sizes      # Chrome 的可安装条件
    assert any(i.get("purpose") == "maskable" for i in m["icons"])
    assert _png_size(PWA / "icons" / "apple-touch-icon.png") == (180, 180)


def test_index_references_exist():
    html = (PWA / "index.html").read_text(encoding="utf-8")
    for ref in ("manifest.json", "icons/apple-touch-icon.png", "icons/icon-192.png", "app.js"):
        assert f'"{ref}"' in html and (PWA / ref).is_file(), ref
    # 站点在 basic auth 后面时，不带这个属性浏览器取 manifest 会拿到 401
    assert 'rel="manifest" href="manifest.json" crossorigin="use-credentials"' in html
    assert "viewport-fit=cover" in html


def test_service_worker_shell_files_exist():
    sw = (PWA / "sw.js").read_text(encoding="utf-8")
    shell = sw.split("const SHELL = [", 1)[1].split("]", 1)[0]
    for ref in [s.strip().strip("'") for s in shell.split(",")]:
        target = PWA / ("index.html" if ref == "./" else ref)
        assert target.is_file(), ref
    for needed in ("addEventListener('push'", "showNotification(",
                   "addEventListener('notificationclick'"):
        assert needed in sw, needed


def test_served_under_pwa_path():
    c = TestClient(app)
    r = c.get("/pwa/")
    assert r.status_code == 200 and "今日" in r.text
    assert c.get("/pwa/manifest.json").headers["content-type"].startswith("application/json")
    r = c.get("/pwa/sw.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]
    assert c.get("/pwa/icons/icon-192.png").headers["content-type"] == "image/png"


@pytest.mark.skipif(NODE is None, reason="没有 node，跳过前端检查")
@pytest.mark.parametrize("js", ["app.js", "sw.js"])
def test_pwa_js_parses(js):
    r = subprocess.run([NODE, "--check", str(PWA / js)], capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, r.stderr


# app.js 是浏览器脚本，顶层会碰 document。给它一个最小的假 DOM，把渲染函数拿出来单测。
HARNESS = r"""
const fs = require('fs');
const el = () => ({ addEventListener() {}, classList: { add() {}, remove() {} }, dataset: {},
  setAttribute() {}, removeAttribute() {}, focus() {}, hidden: false, textContent: '', innerHTML: '' });
const sandbox = {
  document: { getElementById: el, querySelectorAll: () => [], addEventListener() {}, visibilityState: 'visible' },
  window: { addEventListener() {}, matchMedia: () => ({ matches: false }) },
  navigator: { userAgent: 'node', platform: 'x', maxTouchPoints: 0 },
  location: { hash: '' }, fetch: async () => { throw new Error('offline'); },
  console, Date, setTimeout, clearTimeout,
};
sandbox.window.window = sandbox.window;
const vm = require('vm');
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8')
  + '\n;globalThis.__t = { reportHtml, summaryHtml, etText, ageText, esc, flashCard, fmtMoney };', sandbox);
const t = sandbox.__t;
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = {};
for (const [name, c] of Object.entries(cases)) out[name] = t[c.fn](...c.args);
process.stdout.write(JSON.stringify(out));
"""

REPORT = """# 左右侧 watchlist 扫描 — 2026-11-27 尾盘 (15:45 ET)

## 今日动作

- 🔵 **QQQ** CSP: SELL 2026-12-18 579.78P @ ~3.67
  - ⚠️ 价差 11% mid — 挂 mid 磨
  - 第二条 <script>alert(1)</script>
- 其余今日无动作: MSTR, COIN

## 概览

| 标的 | 价值区 | 收盘 |
|---|---|---|
| QQQ | 635-685 (区内) | 650.99 |
| NVDA | 185-205 | **150.49** |

## 信号与建议

### NVDA — 价值区内(左侧)
- 位置: 收盘 150.49

> 盘前价仅供参考

---
普通一段话
"""


@pytest.mark.skipif(NODE is None, reason="没有 node，跳过前端检查")
def test_report_rendering_in_node(tmp_path):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    cases = {
        "report": {"fn": "reportHtml", "args": [REPORT, 2]},
        "sum": {"fn": "summaryHtml", "args": ["新: 阶段 A→B · 破下沿 NVDA | 延续 CSP×3"]},
        "sum_plain": {"fn": "summaryHtml", "args": ["无动作"]},
        "sum_xss": {"fn": "summaryHtml", "args": ["<img src=x onerror=alert(1)>"]},
        "et": {"fn": "etText", "args": ["2026-11-27T15:45:02.123-05:00"]},
        "age_min": {"fn": "ageText", "args": ["2026-11-27T20:00:00Z", 1795809600000 + 5 * 60000]},
        "age_hr": {"fn": "ageText", "args": ["2026-11-27T20:00:00Z", 1795809600000 + 9 * 3600000]},
        "age_day": {"fn": "ageText", "args": ["2026-11-27T20:00:00Z", 1795809600000 + 72 * 3600000]},
    }
    r = subprocess.run([NODE, str(harness), str(PWA / "app.js")], input=json.dumps(cases),
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)

    html = out["report"]
    assert "左右侧 watchlist 扫描" not in html                    # 大标题不重复显示
    assert html.count("<details") == 3 and html.count("<details class=\"sec\" open>") == 2
    assert "<summary>今日动作</summary>" in html
    # 两层列表：子项挂在上一条下面
    assert ("<li>🔵 <b>QQQ</b> CSP: SELL 2026-12-18 579.78P @ ~3.67"
            "<ul><li>⚠️ 价差 11% mid — 挂 mid 磨</li>") in html
    # 报告里的文字不当 HTML 执行
    assert "<script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    # 表格：表头一行、分隔行丢掉、单元格里的粗体保留
    assert "<thead><tr><th>标的</th><th>价值区</th><th>收盘</th></tr></thead>" in html
    assert "<td>NVDA</td><td>185-205</td><td><b>150.49</b></td>" in html
    assert "---" not in html.replace("<hr>", "")
    assert "<h3>NVDA — 价值区内(左侧)</h3>" in html
    assert "<blockquote>盘前价仅供参考</blockquote>" in html
    assert "<hr><p>普通一段话</p>" in html

    assert out["sum"] == (
        '<div class="sumline new"><span class="lab">新</span>'
        '<span class="it">阶段 A→B</span><span class="it">破下沿 NVDA</span></div>'
        '<div class="sumline cont"><span class="lab">延续</span><span class="it">CSP×3</span></div>')
    assert out["sum_plain"] == '<div class="sumline "><span class="it">无动作</span></div>'
    assert "<img" not in out["sum_xss"]
    assert out["et"] == "11-27 15:45"
    assert (out["age_min"], out["age_hr"], out["age_day"]) == ("5 分钟前", "9 小时前", "3 天前")


FIG = {"raw": "57,006", "scale": "millions", "quote": "Revenue | $57,006 | <b>x</b>", "value": 57006e6}
FLASH_DONE = {
    "accession": "0001045810-26-000088", "ticker": "NVDA", "status": "complete", "error": None,
    "accepted_at": "2026-11-17T21:20:51+00:00",
    "urls": {"index": "https://www.sec.gov/idx", "exhibit": "https://www.sec.gov/pr.htm"},
    "dropped": [{"field": "本期 GAAP 毛利率", "reason": "原文片段里没有 74.8"}],
    "extraction": {
        "report_type": "quarterly_results", "fiscal_period": "Q3 FY2027", "currency": "USD",
        "revenue": FIG, "revenue_year_ago": None,
        "eps_gaap": {"raw": "2.70", "scale": "units", "quote": "q", "value": 2.70},
        "eps_gaap_year_ago": {"raw": "1.30", "scale": "units", "quote": "q", "value": 1.30},
        "eps_non_gaap": {"raw": "2.68", "scale": "units", "quote": "q", "value": 2.68},
        "eps_non_gaap_year_ago": None, "gross_margin_gaap": None,
        "gross_margin_non_gaap": {"raw": "74.9", "scale": "percent", "quote": "q", "value": 74.9},
        "operating_income_gaap": None, "net_income_gaap": None,
        "guidance": [], "highlights": [{"label": "数据中心营收", "raw": "107.6", "unit": "B",
                                        "quote": "q"}],
        "summary": "摘要 <script>alert(1)</script>"},
    "judged": {
        "consensus_at": "2026-11-17T17:00:00+00:00", "notes": ["一条说明"],
        "revenue": {"actual": 57006e6, "year_ago": 47505e6, "expected": 55e9, "surprise_pct": 3.647,
                    "verdict": "beat", "yoy_pct": 20.0},
        "eps": {"basis": "non_gaap", "basis_note": "x", "actual": 2.68, "year_ago": 1.27,
                "expected": 2.525, "surprise_pct": 6.139, "verdict": "beat", "yoy_pct": 111.0},
        "guidance": [{"metric": "revenue", "label": "营收", "horizon": "next_quarter",
                      "period": "Q4 FY2027", "low": None, "high": None, "mid": 65e9,
                      "expected": 66e9, "surprise_pct": -1.515, "verdict": "miss"},
                     {"metric": "gross_margin", "label": "non-GAAP 毛利率", "horizon": "next_quarter",
                      "period": "Q4 FY2027", "low": 71.0, "high": 72.0, "mid": 71.5,
                      "expected": None, "surprise_pct": None, "verdict": None}]},
}


@pytest.mark.skipif(NODE is None, reason="没有 node，跳过前端检查")
def test_flash_card_rendering_in_node(tmp_path):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    failed = {"accession": "0001035267-26-000067", "ticker": "ISRG", "status": "failed",
              "error": "API 报错 529 <img src=x onerror=1>", "accepted_at": "2026-10-20T20:05:16+00:00",
              "urls": {"index": "https://www.sec.gov/idx", "exhibit": None},
              "body": "预期 EPS 2.64 · 抽取失败"}
    cases = {
        "done": {"fn": "flashCard", "args": [FLASH_DONE]},
        "failed": {"fn": "flashCard", "args": [failed]},
        "nokey": {"fn": "flashCard", "args": [{**failed, "status": "no_llm", "error": None}]},
        "busy": {"fn": "flashCard", "args": [{**failed, "status": "processing", "error": None,
                                              "body": None}]},
        "money": {"fn": "fmtMoney", "args": [-9.066e9, "USD"]},
        "money_eur": {"fn": "fmtMoney", "args": [1.385e9, "EUR"]},
    }
    r = subprocess.run([NODE, str(harness), str(PWA / "app.js")], input=json.dumps(cases),
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)

    card = out["done"]
    assert 'id="fl-0001045810-26-000088"' in card and ">NVDA<" in card
    assert "Q3 FY2027 · 季度业绩" in card
    assert "美东 11-17 16:20" in card                              # UTC 21:20 换成美东钟面
    assert '<span class="vd beat">营收 超预期 +3.6%</span>' in card
    assert '<span class="vd beat">EPS（non-GAAP） 超预期 +6.1%</span>' in card
    assert '<span class="vd miss">下季营收指引 低于预期 -1.5%</span>' in card
    # 只有口径对上的那一行才和预期比；另一种口径只列实际数
    assert "<td>EPS non-GAAP</td><td>2.68</td><td>2.52</td>" in card or \
           "<td>EPS non-GAAP</td><td>2.68</td><td>2.53</td>" in card
    assert "<td>EPS GAAP</td><td>2.70</td><td>—</td>" in card
    assert "<td>营收</td><td>$57.01B</td><td>$55.00B</td>" in card
    assert "non-GAAP 74.9%" in card and "71% – 72%" in card and "$65.00B" in card
    assert "数据中心营收" in card and "107.6B" in card
    assert "一条说明" in card and "「本期 GAAP 毛利率」没通过核对" in card
    assert "模型写的摘要（没有逐字核对）" in card
    assert "<script>" not in card and "<b>x</b>" not in card         # 模型和新闻稿的文字都不当 HTML
    assert "数字出处（5 项" in card

    assert "抽取失败：API 报错 529" in out["failed"] and "<img" not in out["failed"]
    assert 'data-retry="0001035267-26-000067"' in out["failed"] and "新闻稿 ↗" not in out["failed"]
    assert "没配 API key" in out["nokey"] and "data-retry" in out["nokey"]
    assert "正在读新闻稿" in out["busy"] and "data-retry" not in out["busy"]
    # 和服务端 fx.fmt_money 同一套写法（通知和页面上的数字要长得一样）
    assert out["money"] == "-$9.07B" and out["money_eur"] == "€1.39B"
