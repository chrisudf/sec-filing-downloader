# -*- coding: utf-8 -*-
"""13F 大佬动向：截止日、解析信息表、修订合并、CUSIP 映射、按代码汇总、拆股修正、接口。全部不联网。"""
import asyncio
import json
from datetime import date

import pytest

from app.mobile import f13
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

NS = "http://www.sec.gov/edgar/document/thirteenf/informationtable"


def _row(cusip, sh, val, kind="SH", put_call=None):
    pc = f"<ns1:putCall>{put_call}</ns1:putCall>" if put_call else ""
    return (f"<ns1:infoTable><ns1:nameOfIssuer>X</ns1:nameOfIssuer><ns1:cusip>{cusip}</ns1:cusip>"
            f"<ns1:value>{val}</ns1:value><ns1:shrsOrPrnAmt><ns1:sshPrnamt>{sh}</ns1:sshPrnamt>"
            f"<ns1:sshPrnamtType>{kind}</ns1:sshPrnamtType></ns1:shrsOrPrnAmt>{pc}</ns1:infoTable>")


def _table(*rows):
    return (f'<?xml version="1.0"?><ns1:informationTable xmlns:ns1="{NS}">'
            + "".join(rows) + "</ns1:informationTable>").encode()


@pytest.fixture(autouse=True)
def _clean():
    f13.reset()
    yield
    f13.reset()


# --------------------------------------------------------------------------
# 季度和截止日
# --------------------------------------------------------------------------

def test_deadlines_match_edgar():
    assert f13.deadline(date(2026, 6, 30)) == date(2026, 8, 14)
    # 2/14 周六、2/16 总统日 -> 2/17
    assert f13.deadline(date(2025, 12, 31)) == date(2026, 2, 17)
    assert f13.deadline(date(2026, 9, 30)) == date(2026, 11, 16)
    assert f13.deadline(date(2026, 12, 31)) == date(2027, 2, 16)


@pytest.mark.parametrize("today,cur,prev", [
    ("2026-12-06", "2026-09-30", "2026-06-30"),
    ("2026-11-16", "2026-06-30", "2026-03-31"),     # 截止日当天还不换季
    ("2026-11-17", "2026-09-30", "2026-06-30"),
    ("2027-01-10", "2026-09-30", "2026-06-30"),     # Q4 还没到截止日
    ("2027-02-17", "2026-12-31", "2026-09-30"),
])
def test_periods(today, cur, prev):
    c, p = f13.periods(date.fromisoformat(today))
    assert (c.isoformat(), p.isoformat()) == (cur, prev)


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------

def test_parse_infotable_sums_rows_and_drops_options_and_bonds():
    out = f13.parse_infotable(_table(
        _row("02079k107", 100, 10_000), _row("02079K107", 50, 5_000),
        _row("02079K107", 999, 1, put_call="Call"),
        _row("12345A109", 1_000, 900, kind="PRN"),
        _row("BAD", 1, 1)))
    assert out == {"02079K107": [150.0, 15_000.0]}


def test_parse_rejects_entities():
    evil = (b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
            b'<informationTable><infoTable><cusip>&e;</cusip></infoTable></informationTable>')
    try:
        out = f13.parse_infotable(evil)
    except Exception:
        return
    assert out == {}


def test_amendment_type():
    doc = (b'<edgarSubmission xmlns="http://www.sec.gov/edgar/thirteenffiler"><formData><coverPage>'
           b'<amendmentInfo><amendmentType>NEW HOLDINGS</amendmentType></amendmentInfo>'
           b'</coverPage></formData></edgarSubmission>')
    assert f13.amendment_type(doc) == "NEW HOLDINGS"
    assert f13.amendment_type(b"<edgarSubmission/>") is None


def test_combine_amendments():
    orig = {"kind": None, "rows": {"A": [10, 100], "B": [5, 50]}}
    add = {"kind": "NEW HOLDINGS", "rows": {"B": [1, 10], "C": [2, 20]}}
    cover_only = {"kind": "RESTATEMENT", "rows": None}
    restated = {"kind": "RESTATEMENT", "rows": {"A": [7, 70]}}
    # B 原来就有：修订的数覆盖，不相加（整份重报被标成 NEW HOLDINGS 时不会翻倍）
    assert f13.combine([orig, add, cover_only]) == {"A": [10, 100], "B": [1, 10], "C": [2, 20]}
    full_restate = {"kind": "NEW HOLDINGS", "rows": {"A": [10, 100], "B": [5, 50]}}
    assert f13.combine([orig, full_restate]) == orig["rows"]
    # 整份重报（覆盖了原有行的八成以上）里没有的旧行是清掉了，不能留着
    big = {"kind": None, "rows": {c: [1, 10] for c in "ABCDEFGHIJ"}}
    restate9 = {"kind": "NEW HOLDINGS", "rows": {c: [2, 20] for c in "ABCDEFGHI"}}
    assert f13.combine([big, restate9]) == {c: [2, 20] for c in "ABCDEFGHI"}
    # 只补几行的照常：覆盖已有、补上新的、其余不动
    patch = {"kind": "NEW HOLDINGS", "rows": {"A": [3, 30], "Z": [4, 40]}}
    assert f13.combine([big, patch]) == {**big["rows"], "A": [3, 30], "Z": [4, 40]}
    assert f13.combine([orig, add, restated]) == {"A": [7, 70]}
    assert f13.combine([]) is None
    # 原件不该被改到
    assert orig["rows"]["B"] == [5, 50]


# --------------------------------------------------------------------------
# CUSIP -> 代码
# --------------------------------------------------------------------------

def test_figi_ticker():
    assert f13.figi_ticker({"data": [{"ticker": "BRK/B", "securityType2": "Common Stock"}]}) == \
        ("BRK-B", "Common Stock")
    assert f13.figi_ticker({"warning": "No identifier found."}) == (None, None)


def test_map_cusips_caches_and_retries_rate_limit(tmp_path):
    calls, sleeps, limited = [], [], [True]
    answers = {"AAA111111": "AAA", "BBB222222": None}

    async def post(client, jobs):
        calls.append([j["idValue"] for j in jobs])
        if limited.pop() if limited else False:
            return None                 # 第一次 429
        return [{"data": [{"ticker": answers[j["idValue"]], "securityType2": "Common Stock"}]}
                if answers[j["idValue"]]
                else {"warning": "No identifier found."} for j in jobs]

    async def sleep(s):
        sleeps.append(s)

    cache = tmp_path / "map.json"
    out = asyncio.run(f13.map_cusips({"AAA111111", "BBB222222"}, cache, post=post, sleep=sleep,
                                     now=1e9))
    assert out == {"AAA111111": "AAA"} and sleeps == [60]
    # 第二次：都在缓存里（没查到的也记着），不再请求
    calls.clear()
    asyncio.run(f13.map_cusips({"AAA111111", "BBB222222"}, cache, post=post, sleep=sleep, now=1e9))
    assert calls == []
    # 一个多月后，没查到的再试一次
    asyncio.run(f13.map_cusips({"AAA111111", "BBB222222"}, cache, post=post, sleep=sleep,
                               now=1e9 + 31 * 86400))
    assert calls == [["BBB222222"]]


# --------------------------------------------------------------------------
# 汇总和单票视图
# --------------------------------------------------------------------------

MGRS = [{"id": "A", "name": "Alice", "firm": "Alpha", "cik": 1},
        {"id": "B", "name": "Bob", "firm": "Beta", "cik": 2},
        {"id": "C", "name": "Carol", "firm": "Gamma", "cik": 3},
        {"id": "D", "name": "Dan", "firm": "Delta", "cik": 4},
        {"id": "E", "name": "Eve", "firm": "Eps", "cik": 5}]


def _data():
    cur, prev = date(2026, 9, 30), date(2026, 6, 30)
    holdings = [
        # Alice：XYZ 从 100 加到 300（+200%），还有两个 CUSIP 都映射到 GOOG
        {"prev": {"XYZ000001": [100, 1_000], "GOO000001": [10, 100]},
         "cur": {"XYZ000001": [300, 3_600], "GOO000002": [10, 120]}, "filed": "2026-11-14"},
        # Bob：XYZ 新建仓
        {"prev": {"OTH000001": [1, 1_000]}, "cur": {"XYZ000001": [50, 600], "OTH000001": [1, 1_000]},
         "filed": "2026-11-16"},
        # Carol：XYZ 清仓；ABC 减 2%（小变动）
        {"prev": {"XYZ000001": [40, 400], "ABC000001": [100, 1_000]},
         "cur": {"ABC000001": [98, 1_000]}, "filed": "2026-11-10"},
        # Dan：当前季没报
        {"prev": {"XYZ000001": [1, 10]}, "cur": None},
        # Eve：上一季没有，没法比
        {"prev": None, "cur": {"XYZ000001": [9, 99]}},
    ]
    tickers = {"XYZ000001": "XYZ", "GOO000001": "GOOG", "GOO000002": "GOOG", "ABC000001": "ABC",
               "OTH000001": "OTH"}
    return f13.build(MGRS, holdings, tickers, cur, prev, date(2026, 12, 6))


def test_build():
    d = _data()
    assert d["period"] == "2026-09-30" and d["next_deadline"] == "2027-02-16"
    assert [m["status"] for m in d["managers"]] == ["ok", "ok", "ok", "not_filed", "no_prev"]
    assert d["managers"][0]["total"] == [1_100, 3_720]
    assert sorted(d["tickers"]["XYZ"]) == [[0, 100, 300, 1_000, 3_600], [1, 0, 50, 0, 600],
                                           [2, 40, 0, 400, 0]]
    # 两个 CUSIP 合到同一个代码上
    assert d["tickers"]["GOOG"] == [[0, 10, 10, 100, 120]]


def test_view_counts_order_and_summary():
    v = f13.view(_data(), "XYZ", 1.0)
    assert v["reported"] == 3 and v["tracked"] == 5 and v["holders"] == 2
    assert v["counts"] == {"new": 1, "add": 1, "reduce": 0, "sold": 1, "hold": 0, "minor": 0}
    assert v["summary"] == "增持的家数是减持的 2.0 倍"
    by = {a["manager"]: a for a in v["actions"]}
    assert by["Alice"]["action"] == "add" and by["Alice"]["pct"] == 200.0
    assert by["Bob"]["action"] == "new" and by["Bob"]["pct"] is None
    assert by["Carol"]["action"] == "sold" and by["Carol"]["weight"] == pytest.approx(400 / 1_400 * 100,
                                                                                      abs=0.01)
    # 按动作占组合多少排：Alice 加了 200 股 × 12 = 2400 / 3720 最大
    assert [a["manager"] for a in v["top"]][0] == "Alice"
    assert v["split"] == {"factor": 1.0, "checked": True}


def test_view_minor_moves_are_listed_but_not_counted():
    v = f13.view(_data(), "ABC", 1.0)
    assert v["counts"]["minor"] == 1 and v["counts"]["reduce"] == 0
    assert v["top"] == [] and v["actions"][0]["minor"] is True
    assert v["summary"] == "跟踪的管理人这季没有明显加减"


def test_view_split_adjusts_previous_shares():
    d = _data()
    # 季内 2:1 拆股：Alice 从 100（拆后 200）到 300 是 +50%，不是 +200%
    v = f13.view(d, "XYZ", 2.0)
    assert next(a for a in v["actions"] if a["manager"] == "Alice")["pct"] == 50.0
    # 拆股没查到：当 1 算，标出来
    assert f13.view(d, "XYZ", None)["split"] == {"factor": None, "checked": False}


def test_view_unknown_ticker():
    v = f13.view(_data(), "NOPE", 1.0)
    assert v["actions"] == [] and v["summary"] == "跟踪的 3 家这季和上季都没有持有"


@pytest.mark.parametrize("buy,sell,text", [
    (0, 0, "跟踪的管理人这季没有明显加减"),
    (3, 0, "3 家增持，没有减持的"),
    (0, 2, "2 家减持，没有增持的"),
    (5, 4, "增持和减持的家数差不多（5 比 4）"),
    (15, 40, "减持的家数是增持的 2.7 倍"),
])
def test_summary_text(buy, sell, text):
    assert f13.summary_text(buy, sell) == text


def test_parse_splits():
    p = {"chart": {"result": [{"events": {"splits": {
        "1": {"numerator": 10, "denominator": 1}, "2": {"numerator": 1, "denominator": 2}}}}]}}
    assert f13.parse_splits(p) == 5.0
    assert f13.parse_splits({"chart": {"result": [{}]}}) == 1.0
    assert f13.parse_splits(None) is None


def test_split_factor_caches_only_success():
    calls = []

    async def ok():
        calls.append(1)
        return {"chart": {"result": [{"events": {"splits": {"x": {"numerator": 3, "denominator": 1}}}}]}}

    async def fail():
        calls.append(0)
        return None

    q0, q1 = date(2026, 6, 30), date(2026, 9, 30)
    assert asyncio.run(f13.split_factor("BAD", q0, q1, fetch=fail)) is None
    assert asyncio.run(f13.split_factor("BAD", q0, q1, fetch=fail)) is None
    assert asyncio.run(f13.split_factor("XYZ", q0, q1, fetch=ok)) == 3.0
    assert asyncio.run(f13.split_factor("XYZ", q0, q1, fetch=ok)) == 3.0
    assert calls == [0, 0, 1]


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

def test_endpoint(env, tmp_path, monkeypatch):  # noqa: F811
    client, login, _ = env
    out = tmp_path / "f13"
    monkeypatch.setattr(f13, "OUT_DIR", out)
    h = login("u")
    assert client.get("/api/m/13f/XYZ").status_code == 401
    assert client.get("/api/m/13f/XYZ", headers=h).status_code == 503     # 还没生成

    out.mkdir()
    d = _data()
    d["tickers"]["BRK-B"] = d["tickers"]["XYZ"]
    (out / f13.OUT_FILE).write_text(json.dumps(d), encoding="utf-8")
    seen = []

    async def no_split(ticker, prev, cur, fetch=None):
        seen.append(ticker)
        return 1.0

    monkeypatch.setattr(f13, "split_factor", no_split)
    r = client.get("/api/m/13f/xyz", headers=h)
    assert r.status_code == 200 and r.json()["counts"]["new"] == 1
    assert client.get("/api/m/13f/BRK.B", headers=h).json()["ticker"] == "BRK-B"
    # 没人持有的票不去查拆股
    assert client.get("/api/m/13f/NOPE", headers=h).json()["actions"] == []
    assert seen == ["XYZ", "BRK-B"]
    assert client.get("/api/m/13f/A$A", headers=h).status_code == 400


# --------------------------------------------------------------------------
# 一家管理人两季（假的 SEC）
# --------------------------------------------------------------------------

class _Resp:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body

    @property
    def content(self):
        return self.body


class _FakeSec:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    async def get(self, url):
        self.calls.append(url)
        return _Resp(self.routes[url])


def _amend(kind):
    return (f'<edgarSubmission xmlns="http://www.sec.gov/edgar/thirteenffiler"><formData><coverPage>'
            f'<amendmentInfo><amendmentType>{kind}</amendmentType></amendmentInfo></coverPage>'
            f'</formData></edgarSubmission>').encode()


def test_manager_holdings_merges_amendments_and_caches(tmp_path):
    base = "https://www.sec.gov/Archives/edgar/data/7/"
    routes = {
        "https://data.sec.gov/submissions/CIK0000000007.json": {"filings": {"recent": {
            "form": ["13F-HR/A", "13F-HR", "13F-HR", "13F-HR", "10-K"],
            "accessionNumber": ["a-3", "a-2", "a-1", "a-0", "x"],
            "filingDate": ["2026-11-20", "2026-11-14", "2026-08-14", "2026-05-15", "2026-03-01"],
            "reportDate": ["2026-09-30", "2026-09-30", "2026-06-30", "2026-03-31", ""]}}},
        base + "a3/index.json": {"directory": {"item": [{"name": "primary_doc.xml"},
                                                         {"name": "info.xml"}]}},
        base + "a3/primary_doc.xml": _amend("NEW HOLDINGS"),
        base + "a3/info.xml": _table(_row("CCC000001", 5, 50)),
        base + "a2/index.json": {"directory": {"item": [{"name": "primary_doc.xml"},
                                                         {"name": "x.htm"}, {"name": "t.xml"}]}},
        base + "a2/t.xml": _table(_row("AAA000001", 20, 200)),
        base + "a1/index.json": {"directory": {"item": [{"name": "t.xml"}]}},
        base + "a1/t.xml": _table(_row("AAA000001", 10, 90), _row("BBB000001", 3, 30)),
    }
    sec = _FakeSec(routes)
    cache = tmp_path / "filings"
    h = asyncio.run(f13.manager_holdings(sec, 7, date(2026, 9, 30), date(2026, 6, 30), cache))
    assert h["cur"] == {"AAA000001": [20, 200], "CCC000001": [5, 50]}
    assert h["prev"] == {"AAA000001": [10, 90], "BBB000001": [3, 30]}
    assert h["filed"] == "2026-11-14"
    # 再来一次：申报都在缓存里，只请求 submissions
    sec.calls.clear()
    asyncio.run(f13.manager_holdings(sec, 7, date(2026, 9, 30), date(2026, 6, 30), cache))
    assert sec.calls == ["https://data.sec.gov/submissions/CIK0000000007.json"]


def test_tiny_positions_are_minor_even_when_opened_or_closed():
    # 大组合里几百美元的试探仓：建了、清了都算小变动，不进家数
    holdings = [
        {"prev": {"BIG000001": [1_000, 1_000_000]},
         "cur": {"BIG000001": [1_000, 1_000_000], "XYZ000001": [10, 500]}},
        {"prev": {"BIG000001": [1_000, 1_000_000], "XYZ000001": [10, 400]},
         "cur": {"BIG000001": [1_000, 1_000_000]}},
        {"prev": {"XYZ000001": [10, 100]}, "cur": {"XYZ000001": [20, 220]}},
    ]
    tickers = {"BIG000001": "BIG", "XYZ000001": "XYZ"}
    d = f13.build(MGRS[:3], holdings, tickers, date(2026, 9, 30), date(2026, 6, 30), date(2026, 12, 6))
    v = f13.view(d, "XYZ", 1.0)
    assert v["counts"] == {"new": 0, "add": 1, "reduce": 0, "sold": 0, "hold": 0, "minor": 2}
    assert [a["manager"] for a in v["top"]] == ["Carol"]
    assert v["summary"] == "1 家增持，没有减持的"


def test_map_cusips_keeps_only_equity_types(tmp_path):
    types = {"AAA111111": ("AAA", "Common Stock"), "QQQ111111": ("QQQ", "Mutual Fund"),
             "WWW111111": ("FLYX-WS", "Warrant"), "PPP111111": ("XYZ-P", "Preferred")}

    async def post(client, jobs):
        return [{"data": [{"ticker": types[j["idValue"]][0], "securityType2": types[j["idValue"]][1]}]}
                for j in jobs]

    async def sleep(s):
        pass

    out = asyncio.run(f13.map_cusips(set(types), tmp_path / "m.json", post=post, sleep=sleep, now=1e9))
    assert out == {"AAA111111": "AAA", "QQQ111111": "QQQ"}


def test_fetch_errors_are_not_not_filed():
    holdings = [{"prev": {"XYZ000001": [1, 10]}, "cur": {"XYZ000001": [2, 20]}},
                {"cur": None, "prev": None, "filed": None, "error": "boom"},
                {"cur": None, "prev": None, "filed": None}]
    d = f13.build(MGRS[:3], holdings, {"XYZ000001": "XYZ"}, date(2026, 9, 30), date(2026, 6, 30),
                  date(2026, 12, 6))
    assert [m["status"] for m in d["managers"]] == ["ok", "error", "not_filed"]


def test_refresh_keeps_previous_file_when_many_fetches_fail(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    (out / f13.OUT_FILE).write_text('{"old": true}', encoding="utf-8")
    monkeypatch.setattr(f13.edgar, "contact_email", lambda: "a@example.com")

    async def boom(sec, cik, cur, prev, cache, **kw):
        raise f13.httpx.ConnectError("down")

    monkeypatch.setattr(f13, "manager_holdings", boom)
    with pytest.raises(RuntimeError, match="不发布"):
        asyncio.run(f13.refresh(date(2026, 12, 6), out_dir=out, cache_dir=tmp_path / "c",
                                managers=MGRS))
    assert json.loads((out / f13.OUT_FILE).read_text(encoding="utf-8")) == {"old": True}


def test_split_factor_concurrent_requests_fetch_once():
    calls = []

    async def slow():
        calls.append(1)
        await asyncio.sleep(0.01)
        return {"chart": {"result": [{}]}}

    async def both():
        q0, q1 = date(2026, 6, 30), date(2026, 9, 30)
        return await asyncio.gather(*(f13.split_factor("XYZ", q0, q1, fetch=slow) for _ in range(5)))

    assert asyncio.run(both()) == [1.0] * 5
    assert calls == [1]


# --------------------------------------------------------------------------
# 抢先看：截止日前已交下一季的
# --------------------------------------------------------------------------

@pytest.mark.parametrize("today,early", [
    ("2026-12-07", None),             # Q3 是当前季，Q4 还没结束
    ("2027-01-01", "2026-12-31"),     # Q4 结束了，截止日 2/16 之前
    ("2027-02-16", "2026-12-31"),     # 截止日当天还不换季，照样是抢先看
    ("2027-02-17", None),             # 换季了：Q4 是当前季，Q1 还没结束
])
def test_early_period(today, early):
    t = date.fromisoformat(today)
    cur, _ = f13.periods(t)
    e = f13.early_period(cur, t)
    assert (e.isoformat() if e else None) == early


def test_manager_holdings_reads_early_quarter_and_respects_today(tmp_path):
    base = "https://www.sec.gov/Archives/edgar/data/7/"
    routes = {
        "https://data.sec.gov/submissions/CIK0000000007.json": {"filings": {"recent": {
            "form": ["13F-HR", "13F-HR", "13F-HR"],
            "accessionNumber": ["e-1", "c-1", "p-1"],
            "filingDate": ["2027-01-20", "2026-11-14", "2026-08-14"],
            "reportDate": ["2026-12-31", "2026-09-30", "2026-06-30"]}}},
        base + "e1/index.json": {"directory": {"item": [{"name": "t.xml"}]}},
        base + "e1/t.xml": _table(_row("AAA000001", 30, 300)),
        base + "c1/index.json": {"directory": {"item": [{"name": "t.xml"}]}},
        base + "c1/t.xml": _table(_row("AAA000001", 20, 200)),
        base + "p1/index.json": {"directory": {"item": [{"name": "t.xml"}]}},
        base + "p1/t.xml": _table(_row("AAA000001", 10, 100)),
    }
    cur, prev, early = date(2026, 9, 30), date(2026, 6, 30), date(2026, 12, 31)
    h = asyncio.run(f13.manager_holdings(_FakeSec(routes), 7, cur, prev, tmp_path / "f",
                                         early=early, today=date(2027, 2, 1)))
    assert h["early"] == {"AAA000001": [30, 300]} and h["early_filed"] == "2027-01-20"
    assert h["cur"] == {"AAA000001": [20, 200]} and h["filed"] == "2026-11-14"
    # 回放到 1/10：那时还没交下一季
    h = asyncio.run(f13.manager_holdings(_FakeSec(routes), 7, cur, prev, tmp_path / "f",
                                         early=early, today=date(2027, 1, 10)))
    assert h["early"] is None and h["early_filed"] is None and h["cur"] is not None
    # 抢先看那份取数失败：只丢抢先看，主表照常；主表那份失败照样抛
    broken = {k: v for k, v in routes.items() if not k.startswith(base + "e1/")}
    h = asyncio.run(f13.manager_holdings(_FakeSec(broken), 7, cur, prev, tmp_path / "g",
                                         early=early, today=date(2027, 2, 1)))
    assert h["early"] is None and h["early_filed"] is None
    assert h["cur"] == {"AAA000001": [20, 200]} and h["prev"] == {"AAA000001": [10, 100]}
    broken = {k: v for k, v in routes.items() if not k.startswith(base + "c1/")}
    with pytest.raises(KeyError):
        asyncio.run(f13.manager_holdings(_FakeSec(broken), 7, cur, prev, tmp_path / "h",
                                         early=early, today=date(2027, 2, 1)))


def _early_data():
    cur, prev, early = date(2026, 9, 30), date(2026, 6, 30), date(2026, 12, 31)
    holdings = [
        # Alice：早交了，XYZ 从 300 减到 150
        {"prev": {"XYZ000001": [100, 1_000]}, "cur": {"XYZ000001": [300, 3_600]},
         "early": {"XYZ000001": [150, 1_800], "OTH000001": [1, 1_800]}, "early_filed": "2027-01-15"},
        # Bob：早交了，XYZ 新建（本季没有）
        {"prev": {"OTH000001": [1, 1_000]}, "cur": {"OTH000001": [1, 1_000]},
         "early": {"XYZ000001": [40, 480], "OTH000001": [1, 1_000]}, "early_filed": "2027-02-02"},
        # Carol：还没交下一季
        {"prev": {"XYZ000001": [40, 400]}, "cur": {"XYZ000001": [40, 400]}},
        # Dan：当前季没交、下一季交了 —— 没法比，不算
        {"prev": {"XYZ000001": [1, 10]}, "cur": None, "early": {"XYZ000001": [5, 60]}},
        # Eve：取数出错
        {"cur": None, "prev": None, "filed": None, "error": "boom"},
    ]
    tickers = {"XYZ000001": "XYZ", "OTH000001": "OTH"}
    return f13.build(MGRS, holdings, tickers, cur, prev, date(2027, 2, 3), early)


def test_build_early_section():
    d = _early_data()
    e = d["early"]
    assert e["period"] == "2026-12-31" and e["deadline"] == "2027-02-16"
    assert [m[0] for m in e["managers"]] == [0, 1]
    assert e["managers"][0] == [0, "2027-01-15", 3_600, 3_600]
    assert sorted(e["tickers"]["XYZ"]) == [[0, 300, 150, 3_600, 1_800], [1, 0, 40, 0, 480]]
    # 主数据照旧：Alice 和 Carol 可比
    assert [m["status"] for m in d["managers"]] == ["ok", "ok", "ok", "not_filed", "error"]
    # 不在申报期就是 None
    assert _data()["early"] is None and f13.view(_data(), "XYZ", 1.0)["early"] is None


def test_view_early_is_separate_from_main_counts():
    v = f13.view(_early_data(), "XYZ", 1.0, 1.0)
    # 主卡片：Alice 加、Carol 持平，没有被抢先看的数据影响
    assert v["counts"]["add"] == 1 and v["counts"]["reduce"] == 0 and v["counts"]["new"] == 0
    e = v["early"]
    assert e["filed"] == 2 and e["holders"] == 2
    assert e["counts"] == {"new": 1, "add": 0, "reduce": 1, "sold": 0, "hold": 0, "minor": 0}
    by = {a["manager"]: a for a in e["actions"]}
    assert by["Alice"]["action"] == "reduce" and by["Alice"]["pct"] == -50.0
    assert by["Bob"]["action"] == "new"
    assert e["summary"] == "增持和减持的家数差不多（1 比 1）"
    # 当前季末之后 3:1 拆股：Alice 300（拆后 900）到 150 是 -83.33%
    e2 = f13.view(_early_data(), "XYZ", 1.0, 3.0)["early"]
    assert next(a for a in e2["actions"] if a["manager"] == "Alice")["pct"] == -83.33
    # 已交的人都没碰过这只
    assert f13.view(_early_data(), "NOPE", 1.0)["early"]["summary"] == "已交的 2 家这季和上季都没有持有"


def test_endpoint_early_checks_splits_for_the_early_quarter(env, tmp_path, monkeypatch):  # noqa: F811
    client, login, _ = env
    out = tmp_path / "f13"
    out.mkdir()
    monkeypatch.setattr(f13, "OUT_DIR", out)
    (out / f13.OUT_FILE).write_text(json.dumps(_early_data()), encoding="utf-8")
    seen = []

    async def splits(ticker, prev, cur, fetch=None):
        seen.append((ticker, prev.isoformat(), cur.isoformat()))
        return 2.0 if cur.isoformat() == "2026-12-31" else 1.0

    monkeypatch.setattr(f13, "split_factor", splits)
    r = client.get("/api/m/13f/XYZ", headers=login("u")).json()
    assert seen == [("XYZ", "2026-06-30", "2026-09-30"), ("XYZ", "2026-09-30", "2026-12-31")]
    assert r["early"]["split"] == {"factor": 2.0, "checked": True}
    assert r["split"] == {"factor": 1.0, "checked": True}


def test_managers_file_ids_and_ciks_are_unique():
    managers = f13.load_managers()
    assert len(managers) == 87
    assert len({m["id"] for m in managers}) == len(managers)
    assert len({int(m["cik"]) for m in managers}) == len(managers)
    assert all(m["name"] and m["firm"] for m in managers)


@pytest.mark.parametrize("num, den, factor", [
    (1253, 1000, 1.0),       # GE 2024-04-02 分拆：Yahoo 记在 splits 里，股数没变
    (1281, 1000, 1.0),
    (10, 1, 10.0), (1, 200, 0.005), (3, 2, 1.5), (21, 20, 1.05), (1500, 1000, 1.5), ("4.0", "1.0", 4.0),
    (1, 0, 1.0)])
def test_spin_offs_are_not_splits(num, den, factor):
    p = {"chart": {"result": [{"events": {"splits": {"1": {"numerator": num, "denominator": den}}}}]}}
    assert f13.parse_splits(p) == pytest.approx(factor)


def _figi(names, calls):
    async def post(client, jobs):
        ids = [j["idValue"] for j in jobs]
        calls.append(ids)
        return [{"data": [{"ticker": names[i], "securityType2": "Common Stock"}]} if names.get(i)
                else {"warning": "No identifier found."} for i in ids]
    return post


async def _nosleep(_s):
    pass


def test_old_cusip_mappings_are_checked_again(tmp_path, monkeypatch):
    """公司改了代码、CUSIP 没变：三个月后要跟上，否则新代码的卡片一直写「没有持有」。"""
    monkeypatch.setattr(f13, "FIGI_REFRESH_PER_RUN", 2)
    cache, calls, day = tmp_path / "m.json", [], 86400
    names = {"A1": "OLD", "B1": "BBB", "C1": "CCC"}

    def run(now):
        calls.clear()
        return asyncio.run(f13.map_cusips(set(names), cache, post=_figi(names, calls), sleep=_nosleep,
                                          now=now))
    run(1e9)
    names.update(A1="NEW", B1=None)
    assert run(1e9 + 89 * day)["A1"] == "OLD" and calls == []
    got = run(1e9 + 91 * day)
    assert got == {"A1": "NEW", "B1": "BBB", "C1": "CCC"}         # 重查没结果的用旧代码
    assert calls == [["A1", "B1"]]                                 # 一次只补查一小批
    run(1e9 + 92 * day)
    assert calls == [["C1"]]                                       # 剩下的下次再查


def test_refresh_trouble_keeps_the_old_mapping(tmp_path):
    cache = tmp_path / "m.json"
    asyncio.run(f13.map_cusips({"A1"}, cache, post=_figi({"A1": "AAA"}, []), sleep=_nosleep, now=1e9))

    async def limited(client, jobs):
        return None
    out = asyncio.run(f13.map_cusips({"A1"}, cache, post=limited, sleep=_nosleep, now=1e9 + 9e7))
    assert out == {"A1": "AAA"}
    with pytest.raises(RuntimeError, match="限流"):                # 新的查不成还是要报
        asyncio.run(f13.map_cusips({"A1", "Z9"}, cache, post=limited, sleep=_nosleep, now=1e9 + 9e7))
