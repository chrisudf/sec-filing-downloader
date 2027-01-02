"""统计美股公司按起始营收分组的十年年均营收增速，给 engine.GROWTH_BASE_RATES 定线。

用法：python valuation/growth_base_rates.py <联系邮箱>（SEC 要求 User-Agent 带邮箱，约 1 分钟）
口径：SEC XBRL frames 年度营收，2009–2015 起步、十年后仍在申报的公司；同一家公司的多个起步年各算一次。
只含活下来的公司，也没剔除并购，所以算出来的比例偏高。
"""
import sys
import time
from collections import defaultdict

import httpx

TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax", "RevenuesNetOfInterestExpense")
BUCKETS = ((50e9, float("inf")), (10e9, float("inf")), (2e9, 10e9))


def main(email):
    rev = defaultdict(dict)
    with httpx.Client(headers={"User-Agent": f"growth-base-rates {email}"}, timeout=40) as c:
        for y in range(2009, 2026):
            for tag in TAGS:
                r = c.get(f"https://data.sec.gov/api/xbrl/frames/us-gaap/{tag}/USD/CY{y}.json")
                time.sleep(0.12)
                if r.status_code == 404:        # 这个标签那年没人用
                    continue
                r.raise_for_status()
                for x in r.json()["data"]:
                    rev[y][x["cik"]] = max(rev[y].get(x["cik"], 0), x["val"])
    for lo, hi in BUCKETS:
        g = sorted((rev[y + 10][k] / v) ** 0.1 - 1 for y in range(2009, 2016)
                   for k, v in rev[y].items() if lo <= v < hi and rev[y + 10].get(k, 0) > 0)
        print(f"起点 ${lo / 1e9:.0f}B 以上" + (f"、${hi / 1e9:.0f}B 以下" if hi < 1e12 else ""), f"n={len(g)}",
              f"中位 {g[len(g) // 2]:.1%}", f"前 10% {g[int(len(g) * 0.9)]:.1%}",
              *(f"≥{p:.0%}: {sum(x >= p for x in g) / len(g):.1%}" for p in (0.10, 0.15, 0.20)))


if __name__ == "__main__":
    main(sys.argv[1])
