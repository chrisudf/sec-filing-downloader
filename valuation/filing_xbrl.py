# -*- coding: utf-8 -*-
"""companyfacts 落后于最新年报时，直接读那份申报自带的 XBRL 实例补齐。

为什么：2026-11 实测 SEC companyfacts 从 2026-04-09 起不收录 IFRS 20-F 的财务数据（23 只
抽查：4/1 前申报的全在、4/9 起的全缺；US GAAP 的 20-F 照常进，例外是 HDB 07-29 那份）。
申报本身带完整 Inline XBRL：TSM FY2025 20-F（0001628280-26-025362，4/16 交）的
tsm-20251231_htm.xml 有 2,774 条 ifrs-full 事实，companyfacts 到 11/30 仍停在 FY2024——
图表、估值、Watchlist PE 全都把 FY2024 当最新年报，而且不报错。

做法（supplement）：
1. companyfacts 里 us-gaap / ifrs-full 最新的年度期末 E 距今 ≤ LAG_DAYS → 不查
   （按时收录的票零额外请求）
2. 否则查 submissions，找报告期晚于 E 的 10-K / 20-F / 40-F（带 XBRL）；没有 → 不补
3. 它的 accession 已在 companyfacts 里（收录了，E 旧是别的原因，比如换了标签）→ 不补
4. 下载 EDGAR 从 iXBRL 抽出的实例（{主文档}_htm.xml，取不到再查 index.json），只取无维度
   的 us-gaap / ifrs-full / dei / srt 数值事实（companyfacts 也只收这些），按它的行格式
   （start/end/val/accn/fy/fp/form/filed）并入。下游 pick 照旧「同期取 filed 最新」，所以这份
   年报里重述过的比较期也会盖过旧值——与 SEC 将来收录后的结果一致
任何一步失败都原样返回 companyfacts，原因记在 resp["_supplement"]，不阻断取数。
SEC_NO_FILING_XBRL=1 关闭（对拍改前改后用）。
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from datetime import date

import httpx

try:
    from valuation import sec_rate
except ImportError:      # 直接跑脚本时没有包路径
    import sec_rate

# 最新年度期末距今超过这么多天才去查有没有更新的年报：年报最早在财年结束一个多月后交
# （MSFT 约 30 天），365 + 35 之内查了也找不到，白花一次 submissions 请求
LAG_DAYS = 400
ANNUAL_FORMS = ("10-K", "20-F", "40-F")
FINANCIAL = ("us-gaap", "ifrs-full")
# 命名空间 -> companyfacts 的 taxonomy 键；公司自定义扩展（tsm:…）companyfacts 不收，这里也不收
TAXONOMIES = (("us-gaap", "fasb.org/us-gaap/"), ("ifrs-full", "/ifrs-full"),
              ("dei", "xbrl.sec.gov/dei/"), ("srt", "fasb.org/srt/"))
XBRLI = "{http://www.xbrl.org/2003/instance}"
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
_INT = re.compile(r"[+-]?\d+")


def _annual(start, end) -> bool:
    return bool(start and end) and \
        350 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 380


def _rows(resp: dict, taxonomies=FINANCIAL):
    for tax in taxonomies:
        for concept in ((resp.get("facts") or {}).get(tax) or {}).values():
            for rows in (concept.get("units") or {}).values():
                yield from rows


def newest_annual_end(resp: dict) -> str:
    """companyfacts 里 us-gaap / ifrs-full 年度期间（350–380 天）的最新期末，没有给 ""。
    看全部科目而不只看营收：换了营收标签的票不该被当成「年报没收录」。纯函数。"""
    best = ""
    for f in _rows(resp):
        e = f.get("end") or ""
        if e > best and _annual(f.get("start"), e):
            best = e
    return best


def ingested_accessions(resp: dict) -> set:
    """companyfacts 已收录的申报（us-gaap / ifrs-full 行的 accn）。纯函数。"""
    return {f.get("accn") for f in _rows(resp)}


def newer_annual_filing(sub: dict, after: str, min_gap: int = 30) -> dict | None:
    """submissions 里报告期比 after 晚 min_gap 天以上、带 XBRL 的最新一份 10-K / 20-F / 40-F。
    修正版（/A）不算：多是补附件，财务数据不全。纯函数。"""
    rec = (sub.get("filings") or {}).get("recent") or {}
    keys = ("form", "reportDate", "filingDate", "accessionNumber", "primaryDocument", "isXBRL")
    if not after or not all(k in rec for k in keys):
        return None
    floor = date.fromisoformat(after)
    best = None
    for form, rd, fd, acc, doc, isx in zip(*(rec[k] for k in keys)):
        if form not in ANNUAL_FORMS or not isx or not rd or not doc:
            continue
        if (date.fromisoformat(rd) - floor).days <= min_gap:
            continue
        if best is None or (rd, fd) > (best["report_date"], best["filed"]):
            best = {"form": form, "report_date": rd, "filed": fd, "accession": acc,
                    "primary_doc": doc}
    return best


def _local(m) -> str | None:
    return m.text.strip().split(":")[-1] if m is not None and m.text else None


def _unit_name(u) -> str | None:
    """xbrli:unit -> companyfacts 的单位串：iso4217:TWD -> TWD；divide -> TWD/shares。"""
    div = u.find(XBRLI + "divide")
    if div is not None:
        num = div.find(XBRLI + "unitNumerator")
        den = div.find(XBRLI + "unitDenominator")
        if num is None or den is None:
            return None
        n, d = num.findall(XBRLI + "measure"), den.findall(XBRLI + "measure")
        return f"{_local(n[0])}/{_local(d[0])}" if len(n) == 1 and len(d) == 1 else None
    ms = u.findall(XBRLI + "measure")
    return _local(ms[0]) if len(ms) == 1 else None


def _taxonomy(ns: str) -> str | None:
    return next((tax for tax, marker in TAXONOMIES if marker in ns), None)


def _num(text: str):
    t = text.strip()
    return int(t) if _INT.fullmatch(t) else float(t)


def parse_instance(xml: bytes, meta: dict) -> dict:
    """XBRL 实例 -> {taxonomy: {概念: {"units": {单位: [行]}}}}，行格式同 companyfacts。

    只取无维度（context 的 segment / scenario 里没有成员）的数值事实——companyfacts 只收
    合并口径；同概念、同单位、同期间只留第一条（iXBRL 同一个数常在正文和附注各标一次）。
    fy / fp 与 companyfacts 一样取自申报的 dei（整份申报同一值，比较期也一样）。纯函数。"""
    root = ET.fromstring(xml)
    ctx = {}
    for c in root.iter(XBRLI + "context"):
        seg = c.find(f"{XBRLI}entity/{XBRLI}segment")
        scen = c.find(XBRLI + "scenario")
        if (seg is not None and len(seg)) or (scen is not None and len(scen)):
            continue
        per = c.find(XBRLI + "period")
        if per is None:
            continue
        inst = per.find(XBRLI + "instant")
        if inst is not None and inst.text:
            ctx[c.get("id")] = (None, inst.text.strip())
            continue
        s, e = per.find(XBRLI + "startDate"), per.find(XBRLI + "endDate")
        if s is not None and e is not None and s.text and e.text:
            ctx[c.get("id")] = (s.text.strip(), e.text.strip())
    units = {u.get("id"): _unit_name(u) for u in root.iter(XBRLI + "unit")}

    dei = {}
    for el in root:
        if isinstance(el.tag, str) and "xbrl.sec.gov/dei/" in el.tag and el.text:
            dei.setdefault(el.tag.rsplit("}", 1)[-1], el.text.strip())
    fy = dei.get("DocumentFiscalYearFocus")
    fy = int(fy) if fy and fy.isdigit() else None
    fp = dei.get("DocumentFiscalPeriodFocus")

    out: dict = {}
    seen = set()
    for el in root:
        tag = el.tag
        if not isinstance(tag, str) or not tag.startswith("{"):
            continue
        ref, uref = el.get("contextRef"), el.get("unitRef")
        if ref is None or uref is None or el.get(XSI_NIL) == "true" or not el.text:
            continue
        ns, name = tag[1:].split("}", 1)
        tax, per, unit = _taxonomy(ns), ctx.get(ref), units.get(uref)
        if tax is None or per is None or unit is None:
            continue
        try:
            val = _num(el.text)
        except ValueError:
            continue
        key = (tax, name, unit, per)
        if key in seen:
            continue
        seen.add(key)
        row = {"end": per[1], "val": val, "accn": meta["accession"], "fy": fy, "fp": fp,
               "form": meta["form"], "filed": meta["filed"]}
        if per[0]:
            row = {"start": per[0], **row}
        (out.setdefault(tax, {}).setdefault(name, {"units": {}})["units"]
         .setdefault(unit, []).append(row))
    return out


def merge(resp: dict, extra: dict) -> int:
    """parse_instance 的结果并入 companyfacts（原地），返回并入的行数。

    财务 taxonomy 只并进 companyfacts 里已有的那套：凭空多出一节 us-gaap（哪怕只有几条）
    会让 pe_band 的「us-gaap 优先」选错整套数据。dei / srt 不参与选择，照并。"""
    facts = resp.setdefault("facts", {})
    n = 0
    for tax, concepts in extra.items():
        if tax in FINANCIAL and tax not in facts:
            continue
        dst_tax = facts.setdefault(tax, {})
        for name, item in concepts.items():
            dst = dst_tax.setdefault(name, {"units": {}}).setdefault("units", {})
            for unit, rows in item["units"].items():
                dst.setdefault(unit, []).extend(rows)
                n += len(rows)
    return n


def _get_instance(cik: int, filing: dict, get, headers):
    """EDGAR 从 iXBRL 抽出的实例叫 {主文档}_htm.xml（先按名字猜，一次请求）；404 再查
    index.json 里的 *_htm.xml。"""
    base = (f"https://www.sec.gov/Archives/edgar/data/{cik}/"
            f"{filing['accession'].replace('-', '')}/")
    r = get(base + filing["primary_doc"].rsplit(".", 1)[0] + "_htm.xml",
            headers=headers, timeout=120)
    if r.status_code != 404:
        return r
    idx = get(base + "index.json", headers=headers, timeout=60)
    idx.raise_for_status()
    names = [i.get("name", "") for i in (idx.json().get("directory") or {}).get("item") or []]
    hit = [n for n in names if n.endswith("_htm.xml")]
    return get(base + hit[0], headers=headers, timeout=120) if hit else r


def _paced_get(url, **kw):
    sec_rate.wait()
    return httpx.get(url, **kw)


def supplement(resp: dict, cik: int, headers: dict, today: date | None = None,
               get=None) -> dict:
    """companyfacts 落后于最新年报时并入那份年报的 XBRL（原地并返回 resp）。

    resp["_supplement"]：补了 -> {form, report_date, filed, accession, primary_doc,
    companyfacts_latest, rows}；出错 -> {"error": …}；没必要补 -> 不写。"""
    if os.environ.get("SEC_NO_FILING_XBRL") == "1":
        return resp
    get = get or _paced_get
    try:
        latest = newest_annual_end(resp)
        if not latest or ((today or date.today())
                          - date.fromisoformat(latest)).days <= LAG_DAYS:
            return resp
        r = get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
                headers=headers, timeout=60)
        r.raise_for_status()
        filing = newer_annual_filing(r.json(), latest)
        if not filing or filing["accession"] in ingested_accessions(resp):
            return resp
        r = _get_instance(cik, filing, get, headers)
        r.raise_for_status()
        n = merge(resp, parse_instance(r.content, filing))
        resp["_supplement"] = {**filing, "companyfacts_latest": latest, "rows": n}
    except Exception as e:  # noqa: BLE001 —— 补数是锦上添花，任何失败都不能拖垮取数
        resp["_supplement"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    return resp
