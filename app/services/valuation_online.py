# -*- coding: utf-8 -*-
"""线上（SEC_VALUATION_ONLINE=1）跑估值和本机不一样的地方都在这里。

- 模型只走 API，由服务器环境变量指定：线上没有 claude CLI 的登录态，网页上也不许改模型和 key
- 每天最多跑几次：能打开网页的人都在花同一把 key 的钱
- 不和 PE 整表同时跑：容器内存上限 512 MB，两边各要再起一个 150 MB 左右的子进程
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date
from pathlib import Path

from app.core import edgar

ROOT = Path(__file__).resolve().parents[2]
JOBS = ROOT / "jobs"                                # droplet 上是数据卷，重新部署不会清零
PE_RANK_DIR = ROOT / "reports" / "pe_rank"
DEFAULT_LIMIT = 5


def enabled() -> bool:
    return os.environ.get("SEC_VALUATION_ONLINE", "").strip().lower() in ("1", "true", "yes")


def daily_limit() -> int:
    """VALUATION_DAILY_LIMIT（0 = 暂停）。写错了按默认值算，不能变成不限次数。"""
    raw = os.environ.get("VALUATION_DAILY_LIMIT", "").strip()
    if not raw:
        return DEFAULT_LIMIT
    if raw.isascii() and raw.isdigit():
        return int(raw)
    print(f"警告: VALUATION_DAILY_LIMIT={raw!r} 不是整数，按 {DEFAULT_LIMIT} 算", file=sys.stderr)
    return DEFAULT_LIMIT


def _used() -> int:
    try:
        d = json.loads((JOBS / "valuation_quota.json").read_text(encoding="utf-8"))
        return int(d["used"]) if d["date"] == date.today().isoformat() else 0
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, KeyError, TypeError) as e:
        # 读不出来不能当成 0 次：那等于没有上限
        raise edgar.EdgarError(500, "今天的估值次数读不出来：检查服务器上的 jobs/valuation_quota.json") from e


def quota() -> dict:
    limit = daily_limit()
    return {"limit": limit, "left": max(0, limit - _used())}


def check_quota() -> None:
    q = quota()
    if q["left"] <= 0:
        raise edgar.EdgarError(429, f"今天的估值次数用完了（每天 {q['limit']} 次），明天再来")


def charge() -> None:
    """第一次问模型之前记一次。取数阶段就失败的没花钱，不算；记不上就不往下跑。"""
    used = _used() + 1
    JOBS.mkdir(exist_ok=True)
    tmp = JOBS / ".valuation_quota.json.tmp"
    tmp.write_text(json.dumps({"date": date.today().isoformat(), "used": used}), encoding="utf-8")
    os.replace(tmp, JOBS / "valuation_quota.json")


def hold_pe_rank():
    """占住 PE 整表的锁 -> 打开的锁文件，关掉就放开。整表正在跑时报 409。
    估值跑的这几分钟里，定时任务会等它跑完，网页的「刷新」会说明原因。"""
    from valuation import pe_rank
    PE_RANK_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(PE_RANK_DIR / pe_rank.LOCK_FILE, "a+b")
    if pe_rank._try_lock(fh):
        return fh
    fh.close()
    raise edgar.EdgarError(409, "PE 分位表正在更新，服务器内存不够两边一起跑，过几分钟再试")
