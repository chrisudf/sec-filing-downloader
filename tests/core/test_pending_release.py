# -*- coding: utf-8 -*-
"""业绩已公布、10-Q 还没交：Item 2.02 的 8-K 要看过正文才算业绩（app/core/edgar.py）。不联网。

特斯拉、Rivian、Lucid 每季初的交付量公告同样是 2.02。当成业绩的话，估值会强制要求一个新季度的
营收基准，而那个数还没公布。下面的句子取自真实公告。"""
import asyncio
import csv
import io
import json
import zipfile

import httpx
import pytest

from app.core import edgar

DELIVERIES = ("Tesla Third Quarter 2026 Production, Deliveries &amp; Deployments. In the third quarter, we produced over "
              "464,000 vehicles, delivered over 486,000 vehicles and deployed 13.7 GWh. Tesla will post its financial "
              "results on Wednesday, October 21, 2026. *** Our net income and cash flow results will be announced along "
              "with the rest of our financial performance when we announce Q3 earnings. Deliveries should not be relied "
              "on as an indicator of quarterly financial results, which depend on a variety of factors, including "
              "average selling price, cost of sales, foreign exchange movements and others as to be disclosed in the "
              "10-Q for the quarter ended on September 30, 2026.")
RESULTS = "<div><span>GAAP net income</span></div><div>1,373</div><div>840</div>"


@pytest.mark.parametrize("text", [
    RESULTS,
    "<td>EPS attributable to common stockholders, diluted (GAAP)</td><td>0.39</td>",
    "<td>NET INCOME</td><td>$</td><td>2,514</td>",
    "<td>Net loss</td><td>(830,859</td><td>)</td>",
    "<td>Net (loss) income</td><td>$</td><td>(3</td>",
    "Net&nbsp;loss attributable to common stockholders for the third quarter was $(9) million",
    "Net earnings attributable to common stockholders 816 763 2,857",
    "Earnings per share - diluted | $ | 5.57",
    "GAAP earnings per diluted share were $2.10",
    "<td>Profit per share</td><td>$</td><td>5.35</td>",
    "Net income per common unit - basic 0.32",
])
def test_results_are_recognised(text):
    assert edgar._is_results_release(f"<html><body>{text}</body></html>".encode())


@pytest.mark.parametrize("text", [
    DELIVERIES,
    "Net income for the quarter ended September 30, 2026 will be announced on October 21, 2026",
    "Held NMS Stocks and Options Order Routing Public Report, 4th Quarter, 2025. 1,234 orders",
    "",
])
def test_notices_without_a_profit_figure_are_not_results(text):
    assert not edgar._is_results_release(f"<html><body>{text}</body></html>".encode())


def _row(form, filed, acc, items="", report=None):
    return {"form": form, "filingDate": filed, "reportDate": report or filed, "items": items,
            "accessionNumber": acc, "primaryDocument": f"{acc}.htm", "size": 9}


Q2 = _row("10-Q", "2026-07-23", "0000000001-26-000001", report="2026-06-30")
DELIV = _row("8-K", "2026-10-02", "0000000001-26-000002", "2.02,9.01")
EARN = _row("8-K", "2026-10-21", "0000000001-26-000003", "2.02,9.01")
OLD = _row("8-K", "2026-07-22", "0000000001-26-000000", "2.02,9.01")
Q3 = _row("10-Q", "2026-10-22", "0000000001-26-000004", report="2026-09-30")


def _pack(monkeypatch, rows, bodies):
    """走真的 build_zip_latest，只把网络换掉。bodies: accession -> 新闻稿正文（没有 = 404）。
    返回 manifest 里的 (表单, 提交日) 和发过的请求。"""
    monkeypatch.setattr(edgar, "REQUEST_GAP", 0)
    monkeypatch.setattr(edgar, "RETRY_WAITS", (0, 0))
    monkeypatch.delenv("VALUATION_NO_8K", raising=False)
    seen = []

    def handler(req):
        url = str(req.url)
        seen.append(url)
        if url.endswith("-index.htm"):              # 索引页取不到：按文件名认附件
            return httpx.Response(503)
        if url.endswith("index.json"):
            return httpx.Response(200, text=json.dumps({"directory": {"item": [
                {"name": "release.htm", "size": "99"}, {"name": "exhibit991.htm", "size": "9"}]}}))
        if url.endswith("release.htm"):
            return httpx.Response(200, text=bodies.get("release.htm", "cover page"))
        if url.endswith("exhibit991.htm"):
            body = next((b for a, b in bodies.items() if a.replace("-", "") in url), None)
            if isinstance(body, int):
                return httpx.Response(body)
            return httpx.Response(404) if body is None else httpx.Response(200, text=body)
        return httpx.Response(200, text="<html>10-Q</html>")

    async def subs(client, ticker):
        return 1, {"filings": {"recent": {k: [r[k] for r in rows] for k in rows[0]}}}
    monkeypatch.setattr(edgar, "_submissions", subs)
    monkeypatch.setattr(edgar, "_client",
                        lambda email: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    data, _ = asyncio.run(edgar.build_zip_latest("TSLA", "", [edgar.QUARTER_FORMS], 1,
                                                 include_pending_8k=True))
    zf = zipfile.ZipFile(io.BytesIO(data))
    manifest = list(csv.DictReader(io.StringIO(zf.read("manifest.csv").decode("utf-8"))))
    assert {r["file"] for r in manifest} == set(zf.namelist()) - {"manifest.csv"}
    return [(r["form"][:4], r["filingDate"]) for r in manifest], seen


def test_delivery_notice_is_not_packed(monkeypatch):
    got, _ = _pack(monkeypatch, [DELIV, Q2, OLD], {DELIV["accessionNumber"]: DELIVERIES,
                                                   OLD["accessionNumber"]: RESULTS})
    assert got == [("10-Q", "2026-07-23")]


def test_results_are_packed_once_with_one_download(monkeypatch):
    got, seen = _pack(monkeypatch, [EARN, DELIV, Q2], {EARN["accessionNumber"]: RESULTS,
                                                       DELIV["accessionNumber"]: DELIVERIES})
    assert got == [("10-Q", "2026-07-23"), ("8-K ", "2026-10-21")]
    assert sum(u.endswith("exhibit991.htm") for u in seen) == 1


def test_results_are_found_behind_a_later_notice(monkeypatch):
    """公布业绩之后、10-Q 之前又发了一份没有利润数的 2.02：业绩那份不能丢。"""
    later = _row("8-K", "2026-10-28", "0000000001-26-000009", "2.02,9.01")
    got, _ = _pack(monkeypatch, [later, EARN, Q2], {later["accessionNumber"]: DELIVERIES,
                                                    EARN["accessionNumber"]: RESULTS})
    assert ("8-K ", "2026-10-21") in got and ("8-K ", "2026-10-28") not in got


def test_once_the_10q_is_in_no_8k_is_even_looked_at(monkeypatch):
    got, seen = _pack(monkeypatch, [Q3, EARN, DELIV, Q2], {EARN["accessionNumber"]: RESULTS})
    assert got == [("10-Q", "2026-10-22")]
    assert not any("index.json" in u for u in seen)


CIK, ACCESSION, ACC = 1, "0000000001-26-000003", "000000000126000003"


def _exhibits(monkeypatch, handler, call=None):
    monkeypatch.setattr(edgar, "RETRY_WAITS", (0, 0))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await (call or edgar._8k_exhibits)(client, CIK, ACCESSION, "cover.htm")
    return asyncio.run(go())


def _index_page(*docs):
    rows = "".join(f'<tr><td>{i}</td><td>d</td><td><a href="/Archives/edgar/data/1/{ACC}/{n}">{n}</a></td>'
                   f"<td>{t}</td><td>9</td></tr>" for i, (t, n) in enumerate(docs, 1))
    return f"<table><tr><th>Seq</th></tr>{rows}</table>"


def _names(sizes):
    return json.dumps({"directory": {"item": [{"name": n, "size": str(s)} for n, s in sizes.items()]}})


@pytest.mark.parametrize("docs, want", [
    # 补充材料比新闻稿大也不影响：看的是 Type
    ([("8-K", "cover.htm"), ("EX-99.2", "a3q26erfexhibit992supplement.htm"),
      ("EX-99.1", "a3q26erfexhibit991narrative.htm")],
     ["a3q26erfexhibit991narrative.htm", "a3q26erfexhibit992supplement.htm"]),
    # 文件名里没有 99
    ([("8-K", "cover.htm"), ("EX-10.1", "contract.htm"), ("EX-99.1", "q3fy27pr.htm"),
      ("EX-101.SCH", "x.htm"), ("EX-99.1", "logo.jpg")], ["q3fy27pr.htm"]),
    ([("8-K", "cover.htm"), ("EX-99.10", "ten.htm"), ("EX-99", "only.htm")], ["only.htm", "ten.htm"]),
    ([("8-K", "cover.htm"), ("EX-99.01", "pr.htm")], ["pr.htm"]),
    ([("8-K", "cover.htm"), ("GRAPHIC", "logo.jpg")], []),                 # 看到了清单，确实没有附件
])
def test_exhibits_follow_the_type_column(monkeypatch, docs, want):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(200, text=_index_page(*docs))
    assert _exhibits(monkeypatch, handler) == want
    assert len(seen) == 1 and seen[0].endswith(f"/{ACC}/{ACCESSION}-index.htm")


@pytest.mark.parametrize("sizes, want", [
    ({"exhibit991.htm": 9, "slides.htm": 900}, ["exhibit991.htm", "slides.htm"]),     # 99.1 优先于大小
    ({"a99-1.htm": 9, "b99-1.htm": 90}, ["b99-1.htm", "a99-1.htm"]),                  # 同类取大的
    ({"small.htm": 9, "pr.htm": 90}, ["pr.htm", "small.htm"]),                        # 名字看不出来：取大的
    ({"cover.htm": 9, "x-index.htm": 9, "logo.jpg": 9}, []),
    ({"a3q26erfexhibit991narrative.htm": 300, "a3q26erfexhibit992supplement.htm": 2500},
     ["a3q26erfexhibit991narrative.htm", "a3q26erfexhibit992supplement.htm"]),
    ({"tm1_ex99-1.htm": 300, "tm1_ex99-2.htm": 900}, ["tm1_ex99-1.htm", "tm1_ex99-2.htm"]),
    ({"d1dex991.htm": 3, "d1dex992.htm": 9}, ["d1dex991.htm", "d1dex992.htm"]),
])
def test_exhibit_names_are_the_fallback(monkeypatch, sizes, want):
    def handler(req):
        if str(req.url).endswith("-index.htm"):
            return httpx.Response(200, text="<html>maintenance</html>")
        return httpx.Response(200, text=_names(sizes))
    assert _exhibits(monkeypatch, handler) == want


def test_one_hiccup_is_retried(monkeypatch):
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if len(calls) == 1:
            return httpx.Response(503)
        if len(calls) == 2:
            raise httpx.ReadTimeout("slow", request=req)
        return httpx.Response(200, text=_index_page(("EX-99.1", "pr.htm")))
    assert _exhibits(monkeypatch, handler) == ["pr.htm"] and len(calls) == 3


@pytest.mark.parametrize("status", [429, 503])
def test_an_unreadable_list_is_not_an_empty_list(monkeypatch, status):
    """取不到清单要报错。返回空的话：速看会说「没找到新闻稿附件」，估值会悄悄用上一季。"""
    for call in (edgar._8k_exhibits, edgar._6k_exhibits):
        with pytest.raises(edgar.EdgarError, match="暂时取不到"):
            _exhibits(monkeypatch, lambda req: httpx.Response(status), call)


def test_a_403_stops_at_once(monkeypatch):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(403)
    with pytest.raises(edgar.EdgarBlocked):
        _exhibits(monkeypatch, handler)
    assert len(calls) == 1


def test_valuation_download_fails_loudly_when_sec_is_down(monkeypatch):
    """业绩 8-K 就在那儿、只是取不到：不能当成没有，照旧按上一季跑完。"""
    with pytest.raises(edgar.EdgarError, match="暂时取不到"):
        _pack(monkeypatch, [EARN, Q2], {EARN["accessionNumber"]: 503})


def test_results_in_the_second_exhibit(monkeypatch):
    """阿波罗：EX-99.1 是一封没有利润数的短信，数字在另一个附件里。"""
    got, _ = _pack(monkeypatch, [EARN, Q2], {EARN["accessionNumber"]: "Apollo reported results for the quarter",
                                             "release.htm": RESULTS})
    assert got == [("10-Q", "2026-07-23"), ("8-K ", "2026-10-21")]


def test_listed_but_missing_exhibit_is_an_error(monkeypatch):
    """清单里列着、文件一直 404：不是「没有附件」，不能照旧按上一季跑完。"""
    with pytest.raises(edgar.EdgarError, match="还取不到"):
        _pack(monkeypatch, [EARN, Q2], {})


def test_8k_without_attachments_is_skipped(monkeypatch):
    async def none(*a, **k):
        return []
    monkeypatch.setattr(edgar, "_8k_exhibits", none)
    got, _ = _pack(monkeypatch, [EARN, Q2], {})
    assert got == [("10-Q", "2026-07-23")]
