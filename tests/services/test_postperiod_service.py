# -*- coding: utf-8 -*-
"""期后 8-K / 招股书正文：选哪些、截哪段、取不到怎么办（不联网）。"""
import asyncio

import httpx
import pytest

from app.core import edgar
from app.services import postperiod_service as pp

END = "2026-09-30"


def _row(form, day, items="", acc=None, doc="main.htm"):
    return {"form": form, "filingDate": day, "items": items, "primaryDocument": doc,
            "accessionNumber": acc or f"0000000000-26-{day[5:7]}{day[8:]}{len(form):02d}"}


def test_select_skips_noise_and_in_period_filings():
    rows = [_row("8-K", "2026-11-05", "5.02"), _row("8-K", "2026-11-04", "8.01,9.01"),
            _row("8-K", "2026-10-28", "2.02,9.01"), _row("8-K", "2026-09-02", "8.01"),
            _row("424B2", "2026-11-02"), _row("10-Q", "2026-10-28")]
    picked, notes = pp.select(rows, END)
    assert [(r["form"], r["filingDate"]) for r in picked] == [("8-K", "2026-11-04"), ("424B2", "2026-11-02")]
    assert notes == []


def test_select_says_what_it_left_out():
    rows = [_row("424B2", "2026-11-02", acc=f"0-26-{i}") for i in range(11)]
    rows += [_row("8-K", "2026-11-03", "8.01", acc=f"1-26-{i}") for i in range(8)]
    picked, notes = pp.select(rows, END)
    assert len(picked) == pp.MAX_8K and len(notes) == 2 and "11 份" in notes[0]


def test_eightk_keeps_every_material_item():
    text = ("cover Item 1.01 Entry into an Agreement. " + "background " * 600
            + "Item 2.01 Completion of Acquisition. We paid $ 3.2 billion, as set forth in Item 7.01 of this "
              "report, in cash at closing. Item 5.02 Departure of Directors. Someone left. "
              "Item 9.01 Financial Statements and Exhibits. SIGNATURE Pursuant to the requirements of the Act")
    got = pp.eightk_excerpt(text)
    assert "已截断" in got and "$ 3.2 billion" in got and "in cash at closing" in got
    assert "Someone left" not in got and "cover" not in got and "Exhibits" not in got


def _fetch(monkeypatch, rows, pages):
    def handler(req):
        body = pages.get(req.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, text=body) if body else httpx.Response(404)
    monkeypatch.setattr(edgar, "REQUEST_GAP", 0)
    monkeypatch.setattr(edgar, "_client", lambda email: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return asyncio.run(pp.fetch(rows, 1, END, "a@b.c"))


INDEX = ('<table><tr><td>1</td><td>FEES</td><td><a href="/x/fees.htm">f</a></td><td>EX-FILING FEES</td></tr>'
         '<tr><td>2</td><td>424B2</td><td><a href="/x/final.htm">f</a></td><td>424B2</td></tr></table>')


def test_prospectus_behind_a_fee_table_is_found_and_its_draft_dropped(monkeypatch):
    rows = [_row("424B2", "2026-11-02", acc="0-26-2", doc="fees.htm"),
            _row("424B2", "2026-10-29", acc="0-26-1", doc="draft.htm")]
    docs = _fetch(monkeypatch, rows, {
        "fees.htm": "<p>Calculation of Filing Fee Tables S-3</p>", "0-26-2-index.htm": INDEX,
        "final.htm": "<p>$25,000,000,000 Notes</p>" + "<p>terms</p>" * 900
                     + "<p>USE OF PROCEEDS The net proceeds will be used for capital expenditures.</p>",
        "draft.htm": "<p>SUBJECT TO COMPLETION $ Notes due 20</p>"})
    assert [d["form"] for d in docs] == ["424B2", "说明"]
    assert "$25,000,000,000" in docs[0]["text"] and "capital expenditures" in docs[0]["text"]
    # 初稿也可能是另一笔还没定稿的发行：不放正文，但要点名
    assert "2026-10-29 424B2 初稿" in docs[1]["text"] and "2026-11-02" in docs[1]["text"]


def test_draft_without_a_final_is_labelled(monkeypatch):
    docs = _fetch(monkeypatch, [_row("424B5", "2026-11-02", doc="draft.htm")],
                  {"draft.htm": "<p>Subject to Completion. Shares</p>"})
    assert docs[0]["text"].startswith("[初稿")


def test_one_missing_document_does_not_lose_the_others(monkeypatch):
    rows = [_row("8-K", "2026-11-04", "8.01", doc="gone.htm"), _row("8-K", "2026-11-03", "8.01", doc="ok.htm")]
    docs = _fetch(monkeypatch, rows, {"ok.htm": "<p>Item 8.01 Other Events. Issued $ 25 billion of notes in total.</p>"})
    assert "正文取不到" in docs[0]["text"] and "full" not in docs[0]
    assert "$ 25 billion" in pp.section(docs)


@pytest.mark.parametrize("docs,want", [([], ""), ([{"form": "8-K", "date": "2026-11-04", "items": "", "text": "x"}], "## 2026-11-04 8-K")])
def test_section(docs, want):
    assert want in pp.section(docs) and bool(pp.section(docs)) == bool(docs)


def test_section_is_capped_and_names_what_it_dropped():
    d = [{"form": "8-K", "date": f"2026-11-0{i}", "items": "", "text": "x" * 6_000} for i in range(1, 5)]
    s = pp.section(d)
    assert len(s) < pp.TOTAL_CHARS + 600 and "2026-11-04 8-K" in s.split("篇幅所限")[1]


def test_eightk_with_lowercase_titles_still_yields_text():
    assert "$5 billion" in pp.eightk_excerpt("Item 8.01 other events. Issued $5 billion of notes in the aggregate.")


def test_event_inside_the_period_is_flagged(monkeypatch):
    rows = [dict(_row("8-K", d, "8.01", doc="ok.htm"), reportDate=e)
            for d, e in (("2026-10-02", "2026-09-29"), ("2026-11-04", "2026-10-29"))]
    docs = _fetch(monkeypatch, rows, {"ok.htm": "<p>Item 8.01 Other Events. Repurchased $ 2 billion of stock in total.</p>"})
    heads = [ln for ln in pp.section(docs).splitlines() if ln.startswith("## ")]
    assert "事件日=2026-10-29" in heads[0] and "报告期内" not in heads[0]
    assert "事件日=2026-09-29" in heads[1] and "报告期内" in heads[1]
