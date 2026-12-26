# -*- coding: utf-8 -*-
"""10-K 以引用方式并入年报（EX-13）时自动带上附件。

动机：IBM 的 10-K 主文档只有封面/风险因素/交叉引用，财务报表、附注、关键会计
估计全在同一提交的 EX-13 里。只下主文档时判断层估了一个本该从税务附注里读出来
的数（2025Q4 约 $2B 税收利得），还声明"已核对 10-K 关键会计估计段"。
"""
import asyncio
import csv
import io
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import edgar
from app.main import app

ACC = "0000051143-26-000010"
ACC_ND = ACC.replace("-", "")

IBM_10K = (b"<html><body><p>Documents incorporated by reference: Portions of IBM&#8217;s "
           b"Annual Report to Stockholders for the year ended December 31, 2025 are "
           b"incorporated by reference into Parts I, II and IV of this Form 10-K.</p>"
           b"</body></html>")
PLAIN_10K = (b"<html><body><p>Exhibit 3.1 is incorporated herein by reference to the "
             b"Form 8-K.</p><h2>Notes to Consolidated Financial Statements</h2></body></html>")

# 真实 -index.htm 的文档表形态（节选）：EX-13 文件名毫无规律，只能看 Type 列
INDEX_HTML = f"""
<table class="tableFile" summary="Document Format Files">
<tr><th>Seq</th><th>Description</th><th>Document</th><th>Type</th><th>Size</th></tr>
<tr><td>1</td><td>10-K</td><td><a href="/ix?doc=/Archives/edgar/data/51143/{ACC_ND}/ibm-20251231.htm">ibm-20251231.htm</a> iXBRL</td><td>10-K</td><td>1077083</td></tr>
<tr class="evenRow"><td>5</td><td>EX-13</td><td><a href="/ix?doc=/Archives/edgar/data/51143/{ACC_ND}/ibm-20251231_d2.htm">ibm-20251231_d2.htm</a> &nbsp;&nbsp;iXBRL</td><td>EX-13</td><td>4525399</td></tr>
<tr><td>6</td><td>EX-21</td><td><a href="/Archives/edgar/data/51143/{ACC_ND}/ibm-20251231x10kex21.htm">ibm-20251231x10kex21.htm</a></td><td>EX-21</td><td>91492</td></tr>
<tr><td>19</td><td>GRAPHIC</td><td><a href="/Archives/edgar/data/51143/{ACC_ND}/ibm-20251231_g1.jpg">ibm-20251231_g1.jpg</a></td><td>GRAPHIC</td><td>30416</td></tr>
</table>
"""


def test_incorporates_annual_report_ibm_shape():
    assert edgar._incorporates_annual_report(IBM_10K)


def test_plain_10k_not_flagged():
    # 普通 10-K 里 "incorporated by reference" 引用附件/委托书很常见，单凭它不触发
    assert not edgar._incorporates_annual_report(PLAIN_10K)


def test_phrase_split_by_tags_and_nbsp():
    doc = (b"<p>IBM&#8217;s 2025 <span>Annual&nbsp;Report</span> to "
           b"Stockholders</p><p>incorporated\nherein by reference</p>")
    assert edgar._incorporates_annual_report(doc)


def test_index_exhibits_by_type_column():
    assert edgar._index_exhibits(INDEX_HTML, "EX-13") == ["ibm-20251231_d2.htm"]
    assert edgar._index_exhibits(INDEX_HTML, "EX-21") == ["ibm-20251231x10kex21.htm"]
    assert edgar._index_exhibits(INDEX_HTML, "EX-99") == []


def test_index_exhibits_subnumbered_type():
    html = INDEX_HTML.replace("<td>EX-13</td><td>4525399", "<td>EX-13.1</td><td>4525399")
    assert edgar._index_exhibits(html, "EX-13") == ["ibm-20251231_d2.htm"]
    # EX-130 这类不是 EX-13
    html = INDEX_HTML.replace("<td>EX-13</td><td>4525399", "<td>EX-130</td><td>4525399")
    assert edgar._index_exhibits(html, "EX-13") == []


def _run_pack(primary_body, monkeypatch):
    monkeypatch.setattr(edgar, "REQUEST_GAP", 0)
    seen = []

    def handler(req: httpx.Request):
        url = str(req.url)
        seen.append(url)
        if url.endswith(f"{ACC}-index.htm"):
            return httpx.Response(200, text=INDEX_HTML)
        if url.endswith("ibm-20251231_d2.htm"):
            return httpx.Response(200, content=b"<html>Notes to Consolidated Financial "
                                               b"Statements ... income taxes</html>")
        if url.endswith("ibm-20251231.htm"):
            return httpx.Response(200, content=primary_body)
        return httpx.Response(404)

    row = {"accessionNumber": ACC, "form": "10-K", "primaryDocument": "ibm-20251231.htm",
           "reportDate": "2025-12-31", "filingDate": "2026-02-24"}

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await edgar._pack(c, 51143, "IBM", [row])

    data, _ = asyncio.run(go())
    zf = zipfile.ZipFile(io.BytesIO(data))
    manifest = list(csv.DictReader(io.StringIO(zf.read("manifest.csv").decode("utf-8"))))
    return zf.namelist(), manifest, seen


def test_pack_brings_ex13_when_incorporated(monkeypatch):
    names, manifest, _ = _run_pack(IBM_10K, monkeypatch)
    assert "IBM_10-K_2025-12-31.htm" in names
    assert "IBM_10-K_2025-12-31_ex13_ibm-20251231_d2.htm" in names
    ex = [r for r in manifest if "ex13" in r["file"]][0]
    assert ex["form"].startswith("10-K (exhibit 13")
    assert ex["reportDate"] == "2025-12-31"          # 与主文档同报告期，时效块不受影响
    assert ex["sourceUrl"].endswith(f"/{ACC_ND}/ibm-20251231_d2.htm")


def test_pack_plain_10k_makes_no_extra_request(monkeypatch):
    names, manifest, seen = _run_pack(PLAIN_10K, monkeypatch)
    assert names == ["IBM_10-K_2025-12-31.htm", "manifest.csv"]
    assert not any("index" in u for u in seen)       # 判据不成立：零额外请求


# ---------- 下载：份数、附件、分页 ----------

def _subs(rows, files=()):
    keys = ("accessionNumber", "form", "filingDate", "reportDate", "primaryDocument", "size")
    return {"name": "X", "filings": {"recent": {k: [r[i] for r in rows] for i, k in enumerate(keys)},
                                     "files": list(files)}}


def _serve(monkeypatch, subs, pages=None, docs=None, items=(), gone=(), status=200):
    """按网址回清单、分页、附件目录和文件；gone 里的文件回 404。返回收到的网址列表。"""
    monkeypatch.setattr(edgar, "REQUEST_GAP", 0)
    monkeypatch.setattr(edgar, "RETRY_WAITS", (0.0,))
    monkeypatch.setattr(edgar, "_ticker_cache", {"map": {"ABC": {"cik_str": 1, "ticker": "ABC"}}, "ts": 9e12})
    seen = []

    def handler(req):
        url = str(req.url)
        seen.append(url)
        name = url.rsplit("/", 1)[-1]
        if name == "CIK0000000001.json":
            return httpx.Response(200, json=subs)
        if name in (pages or {}):
            return httpx.Response(200, json=pages[name])
        if name == "index.json":
            return httpx.Response(status, json={"directory": {"item": [
                {"name": n, "size": str(s)} for n, s in items]}})
        if name.endswith("-index.htm"):
            return httpx.Response(status, text=INDEX_HTML)
        return httpx.Response(404 if name in gone else 200, content=(docs or {}).get(name, b"<html>x</html>"))
    monkeypatch.setattr(edgar, "_client", lambda email: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return seen


def _latest(groups, count=1):
    data, counts = asyncio.run(edgar.build_zip_latest("ABC", "", groups, count))
    return zipfile.ZipFile(io.BytesIO(data)).namelist(), counts


def _row(form, end, filed, n=1, size=1_000_000):
    return (f"0000000001-26-{n:06d}", form, filed, end, f"d{n}.htm", size)


def test_file_count_includes_attachments_and_says_what_is_missing(monkeypatch):
    items = [("d1.htm", 9), ("ex99-1.htm", 9), ("ex99-2.htm", 9), ("R1.htm", 9), ("R12.htm", 9)]
    _serve(monkeypatch, _subs([_row("6-K", "2026-09-30", "2026-11-13")]), items=items, gone=("ex99-2.htm",))
    names, counts = _latest([edgar.QUARTER_FORMS])
    assert names == ["ABC_6-K_2026-09-30.htm", "ABC_6-K_2026-09-30_ex_ex99-1.htm", "manifest.csv"]
    assert counts == {"filings": 1, "files": 2, "skipped": 1, "found": [1]}


def test_canadian_annual_report_comes_with_its_statements(monkeypatch):
    """道明银行 2026-12-03 的 40-F：报表和管理层讨论在附件里，另有几 KB 的同意书和 211 个 R 页面。"""
    items = [("d1.htm", 3_142_042), ("ex97.htm", 95_098), ("ex991.htm", 719_445), ("ex992.htm", 3_535_550),
             ("ex993.htm", 6_159_897), ("ex994.htm", 11_479), ("R2.htm", 900_000)]
    _serve(monkeypatch, _subs([_row("40-F", "2026-10-31", "2026-12-03")]), items=items)
    names, counts = _latest([edgar.ANNUAL_FORMS])
    assert names[1:-1] == [f"ABC_40-F_2026-10-31_ex_{n}.htm" for n in ("ex993", "ex992", "ex991")]
    assert counts["files"] == 4 and asyncio.run(edgar.company_info("ABC", ""))["latest"]["40-F"]


def test_annual_report_in_an_exhibit_that_cannot_be_fetched_is_an_error(monkeypatch):
    _serve(monkeypatch, _subs([_row("10-K", "2025-12-31", "2026-02-24")]), docs={"d1.htm": IBM_10K}, status=503)
    with pytest.raises(edgar.EdgarError, match="稍后重试"):
        _latest([edgar.ANNUAL_FORMS])


@pytest.mark.parametrize("form", ["10-K405", "10-KT"])
def test_older_annual_forms_are_annual_reports(monkeypatch, form):
    _serve(monkeypatch, _subs([_row(form, "1998-08-30", "1998-11-25")]))
    assert _latest([edgar.ANNUAL_FORMS])[0][0] == f"ABC_{form}_1998-08-30.htm"


def test_older_pages_are_read_only_until_there_are_enough(monkeypatch):
    """摩根大通：最近的清单只装一年，第二份年报在后面的分页里。"""
    def page(i):
        return {"name": f"p{i}.json", "filingFrom": "", "filingTo": f"2025-{12 - i:02d}-01", "filingCount": 1}
    old = _subs([_row("10-K", "2024-12-31", "2025-02-14", 2)])["filings"]["recent"]
    none = _subs([_row("424B2", "", "2025-08-01", 3)])["filings"]["recent"]
    pages = {"p1.json": none, "p2.json": old, "p3.json": none}
    subs = _subs([_row("10-K", "2025-12-31", "2026-02-13")], [page(3), page(1), page(2)])
    seen = _serve(monkeypatch, subs, pages)
    assert _latest([edgar.ANNUAL_FORMS], 1)[1]["found"] == [1]
    assert not any(u.endswith(("p1.json", "p2.json")) for u in seen)
    assert _latest([edgar.ANNUAL_FORMS], 2)[1]["found"] == [2]
    assert not any(u.endswith("p3.json") for u in seen)


def test_paging_for_the_annual_report_leaves_the_6k_choice_alone(monkeypatch):
    """改交 20-F / 6-K 的公司：为第二份年报翻出来的旧 10-Q，不能让季报改成按日期挑公告。"""
    recent = [_row("6-K", "2026-12-10", "2026-12-10", 1, 20_000), _row("6-K", "2026-11-12", "2026-11-12", 2, 3_000_000),
              _row("6-K", "2026-09-20", "2026-09-20", 3, 20_000), _row("6-K", "2026-08-12", "2026-08-12", 4, 3_000_000),
              _row("20-F", "2025-12-31", "2026-03-20", 5)]
    old = [_row("10-Q", "2024-09-30", "2024-11-08", 6), _row("10-K", "2024-12-31", "2025-02-20", 7)]
    page = {"name": "p1.json", "filingFrom": "", "filingTo": "2025-06-30", "filingCount": 2}
    _serve(monkeypatch, _subs(recent, [page]), {"p1.json": _subs(old)["filings"]["recent"]})
    names, counts = _latest([edgar.QUARTER_FORMS, edgar.ANNUAL_FORMS], 2)
    assert counts["found"] == [2, 2]
    assert sorted(names[:-1]) == ["ABC_10-K_2024-12-31.htm", "ABC_20-F_2025-12-31.htm",
                                  "ABC_6-K_2026-08-12.htm", "ABC_6-K_2026-11-12.htm"]
    # 只要季报、又不够时：旧 10-Q 和挑出来的业绩一起排，公告不算
    _serve(monkeypatch, _subs(recent[:3], [page]), {"p1.json": _subs(old)["filings"]["recent"]})
    names, _ = _latest([edgar.QUARTER_FORMS], 2)
    assert sorted(names[:-1]) == ["ABC_10-Q_2024-09-30.htm", "ABC_6-K_2026-11-12.htm"]


def test_notices_do_not_count_as_quarterly_reports_when_paging(monkeypatch):
    """票据发得多的外国银行：最近清单只装一个季度，里面几份 6-K 都是这一季的。"""
    recent = [_row("6-K", f"2026-11-{d}", f"2026-11-{d}", d, 3_000_000 if d == 12 else 20_000) for d in (20, 12, 10)]
    page = {"name": "p1.json", "filingFrom": "", "filingTo": "2026-10-31", "filingCount": 1}
    old = _subs([_row("6-K", "2026-08-12", "2026-08-12", 4, 3_000_000)])["filings"]["recent"]
    _serve(monkeypatch, _subs(recent, [page]), {"p1.json": old})
    names, counts = _latest([edgar.QUARTER_FORMS], 2)
    assert counts["found"] == [2] and names[:2] == ["ABC_6-K_2026-08-12.htm", "ABC_6-K_2026-11-12.htm"]


def test_an_old_transition_report_is_not_the_latest(monkeypatch):
    rows = [_row("10-K", "2025-12-31", "2026-02-13"), _row("10-KT", "2016-12-31", "2017-02-20", 2)]
    _serve(monkeypatch, _subs(rows))
    assert list(asyncio.run(edgar.company_info("ABC", ""))["latest"]) == ["10-K"]
    _serve(monkeypatch, _subs([_row("10-KT", "2026-06-30", "2026-08-20", 3)] + rows))
    assert set(asyncio.run(edgar.company_info("ABC", ""))["latest"]) == {"10-K", "10-KT"}


def test_download_tells_the_page_when_there_are_fewer_than_asked(monkeypatch):
    monkeypatch.setattr(edgar, "contact_email", lambda: "t@example.com")
    _serve(monkeypatch, _subs([_row("10-K", "2025-12-31", "2026-02-13"), _row("10-Q", "2026-03-31", "2026-05-01", 2),
                               _row("10-Q", "2026-06-30", "2026-08-01", 3)]))
    r = TestClient(app).post("/api/download", json={"ticker": "ABC", "report_types": ["quarterly", "annual"],
                                                    "mode": "latest", "latest_count": 2})
    assert r.status_code == 200 and r.headers["x-short"] == "annual=1"
    assert (r.headers["x-filing-count"], r.headers["x-file-count"], r.headers["x-skipped-count"]) == ("3", "3", "0")
