# -*- coding: utf-8 -*-
"""外国公司的 6-K 里挑「最新一季业绩」那一份。行都抄自 SEC 的真实清单（2026-12-26 取）。"""
import pytest

from app.core.edgar import _pick_latest_6k, covers_quarter

# (提交日, 报告期, 字节数, 主文件名)
TSM = [("2026-11-13", "2026-09-30", 5025858, "tsm-fsx20261113x6k.htm"),
       ("2026-10-22", "2026-09-30", 60876, "tsm-monthend6kx20261022.htm"),
       ("2026-10-15", "2026-09-30", 1352594, "tsm-20261015x6k.htm"),
       ("2026-10-08", "2026-09-30", 100254, "tsm-revenue20261008.htm"),
       ("2026-09-10", "2026-08-31", 100154, "tsm-revenue20260910.htm"),
       ("2026-08-14", "2026-06-30", 4877781, "tsm-fsx20260814x6k.htm"),
       ("2026-08-10", "2026-07-31", 100125, "tsm-revenue20260810.htm"),
       ("2026-07-16", "2026-06-30", 1363874, "tsm-20260716x6k.htm"),
       ("2026-07-13", "2026-06-30", 99496, "tsm-revenue20260713.htm"),
       ("2026-05-15", "2026-03-31", 4369854, "tsm-fsx20260515x6k.htm"),
       ("2026-02-26", "2025-12-31", 11090941, "tsm-fsx20260226x6k.htm")]
ASML = [("2026-10-14", "2026-09-27", 4598485, "form6-kquarterlyfilings.htm"),
        ("2026-07-15", "2026-06-28", 9093545, "form6-kquarterlyfilings.htm"),
        ("2026-04-23", "2026-04-23", 35807, "form6-kagmdisclosureofagmr.htm"),
        ("2026-04-15", "2026-03-29", 4474385, "form6-kquarterlyfilings.htm"),
        ("2026-03-11", "2026-03-09", 5585790, "form6-kagm.htm"),
        ("2026-02-25", "2025-12-31", 87821765, "form6-kannualreportbasedon.htm"),
        ("2026-01-28", "2025-12-31", 5332727, "form6-kquarterlyfilings.htm"),
        ("2025-10-15", "2025-09-28", 4552274, "form6-kquarterlyfilings.htm")]
UMC = [("2026-02-25", "2026-02-25", 5673000, "2025_annual_reports.htm"),
       ("2026-01-07", "2026-01-07", 79203, "6k_on_01072026.htm"),
       ("2025-10-29", "2025-10-29", 6128403, "2025q3_quarterly_reports.htm"),
       ("2025-07-30", "2025-07-30", 6126725, "2025q2_quarterly_reports.htm"),
       ("2025-06-30", "2025-06-30", 57000, "6k_on_06302025.htm"),
       ("2025-04-23", "2025-04-23", 5348615, "2025q1_quarterly_reports.htm"),
       ("2025-03-20", "2024-12-31", 3480259, "umcfs4q24_6k.htm"),
       ("2024-11-13", "2024-09-30", 2742157, "umcfs3q24_6k.htm"),
       ("2024-08-09", "2024-06-30", 2630647, "umcfs2q24_6k.htm")]
SPOT = [("2026-04-28", "2026-04-28", 2805887, "ef20071303_6k.htm"),
        ("2026-04-28", "2026-03-31", 1147262, "spot-20260331x6xk.htm"),
        ("2026-02-10", "2026-02-10", 13740626, "ef20065075_6k.htm"),
        ("2025-11-04", "2025-11-04", 11269656, "ef20057592_6k.htm"),
        ("2025-11-04", "2025-09-30", 1439088, "spot-20250930x6xk.htm"),
        ("2025-07-29", "2025-06-30", 1375236, "spot-20250630x6xk.htm")]
NVO = [("2026-02-05", "2026-02-05", 292438, "f6k_020426.htm"),
       ("2026-02-04", "2025-12-31", 4389376, "novonordisk_remuneration.htm"),
       ("2026-02-03", "2025-12-31", 2800926, "caq42025.htm"),
       ("2025-11-05", "2025-09-30", 2723895, "caq32025.htm")]
SAP = [("2026-10-26", "2026-10-26", 811765, "tm2628113d1_6k.htm"),
       ("2026-07-28", "2026-07-28", 2038989, "tm2621275d1_6k.htm"),
       ("2026-04-28", "2026-04-28", 414399, "tm2612672d1_6k.htm"),
       ("2026-04-21", "2026-04-21", 480865, "tm2612031d1_6k.htm"),
       ("2023-03-31", "2023-03-31", 51000, "tm2311139d1_6k.htm")]


def _pick(rows, on, count=1):
    """某一天去选，看得到的只有那天之前交的。"""
    rows = [dict(zip(("filingDate", "reportDate", "size", "primaryDocument"), r)) for r in rows if r[0] <= on]
    return [r["primaryDocument"] for r in _pick_latest_6k(rows, count)]


@pytest.mark.parametrize("rows, on, want", [
    # 季末那个月的营收公告，报告期也填季度末，只有 100 KB：业绩没出之前先用上一季的
    (TSM, "2026-10-08", "tsm-fsx20260814x6k.htm"),
    (TSM, "2026-10-15", "tsm-20261015x6k.htm"),
    (TSM, "2026-12-26", "tsm-fsx20261113x6k.htm"),
    # 财季不正好在日历季末：以前整年停在年报那一份，Q1–Q3 一份都选不到
    (ASML, "2026-04-20", "form6-kquarterlyfilings.htm"),
    (ASML, "2026-12-26", "form6-kquarterlyfilings.htm"),
    # 年报另按荷兰法出的一份（87 MB）、股东大会材料，都不是季报
    (ASML, "2026-03-12", "form6-kquarterlyfilings.htm"),
    # 2025 年年中起报告期改填提交日
    (UMC, "2025-12-25", "2025q3_quarterly_reports.htm"),
    (UMC, "2026-01-20", "2025q3_quarterly_reports.htm"),
    (UMC, "2026-03-01", "2025_annual_reports.htm"),      # 四季度业绩就叫这个名字
    (SPOT, "2026-03-01", "spot-20250930x6xk.htm"),       # Q4 的报表只在年报里
    (SPOT, "2026-05-01", "spot-20260331x6xk.htm"),
    (NVO, "2026-02-20", "caq42025.htm"),
    # 报告期总填提交日：2023 年那份碰巧落在季度末，以前就一直选它
    (SAP, "2026-12-26", "tm2628113d1_6k.htm"),
])
def test_latest_quarterly_6k(rows, on, want):
    assert _pick(rows, on) == [want]


def test_asml_quarters_in_order():
    got = [r for r in ASML if r[3] == "form6-kquarterlyfilings.htm"]
    rows = [dict(zip(("filingDate", "reportDate", "size", "primaryDocument"), r)) for r in ASML]
    assert [r["reportDate"] for r in _pick_latest_6k(rows, 4)] == [r[1] for r in got][:4]


def test_one_per_quarter_and_empty_list():
    assert _pick(TSM, "2026-12-26", 9) == ["tsm-fsx20261113x6k.htm", "tsm-fsx20260814x6k.htm",
                                           "tsm-fsx20260515x6k.htm", "tsm-fsx20260226x6k.htm"]
    assert _pick([], "2026-12-26") == []


def test_small_company_is_not_filtered_by_size_alone():
    rows = [("2026-11-01", "2026-09-30", 90_000, "q3.htm"), ("2026-08-01", "2026-06-30", 80_000, "q2.htm")]
    assert _pick(rows, "2026-12-26") == ["q3.htm"]


@pytest.mark.parametrize("filed, end, want", [
    ("2026-10-14", "2026-09-27", True), ("2026-08-14", "2026-06-30", True),
    ("2026-09-10", "2026-08-31", False),       # 八月营收
    ("2022-09-30", "2022-09-30", False),       # 提交日碰巧是季度末
    ("2026-10-26", "2026-10-26", False), ("2026-10-26", "", False), ("", "2026-09-30", False)])
def test_covers_quarter(filed, end, want):
    assert covers_quarter({"filingDate": filed, "reportDate": end}) is want
