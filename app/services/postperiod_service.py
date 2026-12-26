# -*- coding: utf-8 -*-
"""报告期后的 8-K / 招股书正文摘录，喂给估值判断层。

此前判断层只看得到这些文件的日期和类型（_postperiod_filing_index）。MSFT 2026-12-25 实测：
两个模型都看出「可能发了债」，却只能把 $25B 的发行写成 0。
只读主文档，不读附件；取不到只留一行说明，不连累估值任务。
"""
from __future__ import annotations

import asyncio
import re

import httpx

from app.core import edgar
from app.services.offering_cover import html_to_text
from app.services.offering_service import FORMS as PROSPECTUS_FORMS
from app.services.offering_service import _fetch_text

# 只含这些条目的 8-K 不下载：业绩（新闻稿另有通道）、人事、股东投票、章程、Reg FD、附件清单
NOISE_ITEMS = frozenset({"2.02", "5.02", "5.03", "5.05", "5.07", "5.08", "7.01", "9.01"})
MAX_8K, MAX_PROSPECTUS = 6, 3
NOTE_HEAVY = 10         # 一个季度里 424B2/424B3 超过这个数 = 天天发结构化票据的银行，不读
ITEM_MIN = 1_200        # 一份 8-K 有好几个条目时，每个条目至少给这么多
EIGHTK_CHARS, COVER_CHARS, PROCEEDS_CHARS, TOTAL_CHARS = 3_000, 2_500, 600, 14_000
DOC_BYTES = 1_500_000

# 条目标题后面跟着大写开头的名称；「set forth in Item 7.01 of this report」是引用，不能当分段
_ITEM = re.compile(r"\b(?i:Item)\s*(\d\.\d\d)\b(?=[\s.:|–—-]*[A-Z(])")
_ITEM_ANY = re.compile(r"\bItem\s*(\d\.\d\d)\b", re.I)     # 标题用小写的公司，退回只认编号
_SIGNATURE = re.compile(r"\bSIGNATURES?\b\s+Pursuant to the requirements")
_FEE_TABLE = re.compile(r"Calculation of Filing Fee Tables", re.I)
_PRELIM = re.compile(r"subject\s+to\s+completion", re.I)
_PROCEEDS = re.compile(r"\buse\s+of\s+proceeds\s+(?=(?:We|The|Our|Unless|If|Assuming|Based)\b)", re.I)


def _items(row: dict) -> set[str]:
    return set(re.findall(r"\d\.\d\d", str(row.get("items") or "")))


def select(rows: list[dict], periodic_end: str) -> tuple[list[dict], list[str]]:
    """报告期后值得读正文的文件（新→旧）+ 没读的说明。纯函数。"""
    post = sorted((r for r in rows or [] if (r.get("filingDate") or "") > periodic_end),
                  key=lambda r: (r["filingDate"], r.get("accessionNumber") or ""), reverse=True)
    eightk = [r for r in post if r.get("form") in ("8-K", "8-K/A") and _items(r) - NOISE_ITEMS]
    pros = [r for r in post if r.get("form") in PROSPECTUS_FORMS]
    notes = []
    heavy = [r for r in pros if r["form"] in ("424B2", "424B3")]
    if len(heavy) > NOTE_HEAVY:
        pros = [r for r in pros if r not in heavy]
        notes.append(f"{len(heavy)} 份 424B2/424B3 未读（数量过多，多为票据定价补充）")
    for name, picked, cap in (("8-K", eightk, MAX_8K), ("招股书", pros, MAX_PROSPECTUS)):
        if len(picked) > cap:
            notes.append(f"{name} 共 {len(picked)} 份，只读了最近 {cap} 份")
    return eightk[:MAX_8K] + pros[:MAX_PROSPECTUS], notes


def _cut(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[:cap] + "…[已截断]"


def eightk_excerpt(text: str) -> str:
    """8-K 正文里有内容的条目（去掉封面、签名、人事、附件清单）。"""
    end = _SIGNATURE.search(text)
    text = text[:end.start()] if end else text
    marks = list(_ITEM.finditer(text)) or list(_ITEM_ANY.finditer(text))
    parts = [text[m.start():n.start() if n else len(text)].strip()
             for m, n in zip(marks, marks[1:] + [None]) if m.group(1) not in NOISE_ITEMS]
    # 各条目平分篇幅：并购交割的 8-K 第一条常是上千字的协议背景，金额写在后面几条里
    # （RKLB 2026-12-17 收购 Iridium 实测）
    each = max(ITEM_MIN, EIGHTK_CHARS // max(1, len(parts)))
    return "\n".join(_cut(p, each) for p in parts)


def prospectus_excerpt(text: str) -> str:
    """招股书封面 + 资金用途那一段。"""
    out = _cut(text, COVER_CHARS)
    hit = _PROCEEDS.search(text, COVER_CHARS)
    if hit:
        out += " … " + _cut(text[hit.start():], PROCEEDS_CHARS)
    return out


async def _prospectus_text(client: httpx.AsyncClient, cik: int, row: dict) -> str:
    acc = row["accessionNumber"].replace("-", "")
    text = ""
    if row.get("primaryDocument"):
        text = await _fetch_text(client, edgar.DOC_URL.format(
            cik=cik, acc=acc, doc=row["primaryDocument"]), DOC_BYTES)
    # EDGAR 的 primaryDocument 有时是缴费表附件（MSFT 2026-11-02 定稿 424B2 实测），
    # 正文要从索引页按 Type 列找
    if not text or _FEE_TABLE.search(text[:600]):
        idx = await client.get(edgar.INDEX_HTML_URL.format(
            cik=cik, acc=acc, acc_dashed=row["accessionNumber"]))
        idx.raise_for_status()
        docs = edgar._index_exhibits(idx.text, row["form"])
        docs = [d for d in docs if d != row.get("primaryDocument")]
        if not docs:
            raise ValueError("索引页里找不到招股书正文")
        text = await _fetch_text(client, edgar.DOC_URL.format(cik=cik, acc=acc, doc=docs[0]),
                                 DOC_BYTES)
    return text


async def fetch(rows: list[dict], cik: int, periodic_end: str, email: str) -> list[dict]:
    """-> [{form, date, items, text, full}]；读不到的 text 写原因，没有 full。"""
    picked, notes = select(rows, periodic_end)
    out, final_seen = [], ""
    async with edgar._client(email) as client:
        for r in picked:
            doc = {"form": r["form"], "date": r["filingDate"], "items": str(r.get("items") or "")}
            event = r.get("reportDate") or ""
            if r["form"].startswith("8-K") and event:
                doc["event"] = event
                doc["in_period"] = event <= periodic_end
            try:
                if r["form"].startswith("8-K"):
                    acc = r["accessionNumber"].replace("-", "")
                    full = await _fetch_text(client, edgar.DOC_URL.format(
                        cik=cik, acc=acc, doc=r["primaryDocument"]), DOC_BYTES)
                    text = eightk_excerpt(full)
                else:
                    full = await _prospectus_text(client, cik, r)
                    prelim = bool(_PRELIM.search(full[:3_000]))
                    if prelim and final_seen:
                        # 多半是同一笔的初稿（金额利率都空着），也可能是另一笔还没定稿的发行：
                        # 程序分不出来，不放正文但要点名
                        notes.append(f"{r['filingDate']} {r['form']} 初稿未列正文，按 {final_seen} "
                                     "那份定稿的同一笔处理；若是另一笔发行，在 notes 里写明没有核实到")
                        continue
                    final_seen = final_seen or ("" if prelim else r["filingDate"])
                    text = ("[初稿，条款未定] " if prelim else "") + prospectus_excerpt(full)
                doc.update(text=text or "（正文里没有可用条目）", full=full)
            except (httpx.HTTPError, edgar.EdgarError, ValueError, KeyError) as e:
                doc["text"] = f"（正文取不到：{type(e).__name__}）"
            out.append(doc)
    if notes:
        out.append({"form": "说明", "date": "", "items": "", "text": "；".join(notes)})
    return out


def section(docs: list[dict]) -> str:
    """-> 注入 prompt 的一节；没有可列的就返回空串。总长封顶，超出的文件点名。"""
    lines, used, dropped = [], 0, []
    for d in docs:
        name = " ".join(x for x in (d["date"], d["form"],
                                    f"items={d['items']}" if d["items"] else "",
                                    f"事件日={d['event']}" if d.get("event") else "",
                                    "⚠ 事件日在报告期内：可能已计入资产负债表，确认没计入才能调 net_cash"
                                    if d.get("in_period") else "") if x)
        if used + len(d["text"]) > TOTAL_CHARS:
            dropped.append(name)
            continue
        used += len(d["text"])
        lines.append(f"## {name}\n{d['text']}")
    if dropped:
        lines.append("## 说明\n篇幅所限未列正文：" + "；".join(dropped))
    if not lines:
        return ""
    return ("# 报告期后文件正文摘录（服务器下载的 SEC 原文，不含附件）\n"
            + "\n\n".join(lines)
            + "\n  ← post_period_capital_events 的金额以这里的原文为准；只有这里也没写金额时"
              "才写 0 并在 note 说明。初稿的金额不能当成已完成\n\n")
