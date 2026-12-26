# -*- coding: utf-8 -*-
"""线上（SEC_VALUATION_ONLINE=1）跑估值和本机不一样的地方都在这里。

- 每个人用自己的 API key：存在他自己的浏览器里，跑估值时随请求带来。服务器只在那次任务的内存里留着，
  不写盘、不写日志，也从不拿服务器自己的 key（财报速看那把）顶上
- 不和 PE 整表、手机加票时的现算 PE 同时跑：容器内存上限 512 MB，每边都要再起一个 150 MB 左右的子进程
- 当天跑好的直接再给一次（同一把 key、同一个模型）：关了页面回来再点，不该再花一次钱
"""
from __future__ import annotations

import hmac
import os
import secrets
import time
from datetime import date
from pathlib import Path

from app.core import edgar

ROOT = Path(__file__).resolve().parents[2]
PE_RANK_DIR = ROOT / "reports" / "pe_rank"
_SALT = secrets.token_bytes(32)
_held = None                                        # 估值在跑时是占着的锁文件


def enabled() -> bool:
    return os.environ.get("SEC_VALUATION_ONLINE", "").strip().lower() in ("1", "true", "yes")


def owner(choice: dict) -> str:
    """认得出「同一把 key、同一个模型」的记号。加了每次启动都换的随机数，倒推不出 key。"""
    text = "\n".join((choice.get("provider", ""), choice.get("model", ""), choice.get("api_key", "")))
    return hmac.new(_SALT, text.encode(), "sha256").hexdigest()


def finished_today(jobs: dict, ticker: str, who: str) -> str | None:
    """这个人今天最近一次跑好这只票、报告还在的任务号。"""
    for jid, j in reversed(list(jobs.items())):
        if (j.get("ticker") == ticker and j.get("status") == "done" and j.get("owner") == who
                and date.fromtimestamp(j.get("created", 0)) == date.today() and Path(j["result"]).exists()):
            return jid
    return None


def hold() -> None:
    """占住 PE 整表的锁，跑完要 release()。整表或手机的现算正在跑时报 409。
    估值跑的这几分钟里，定时任务会等它跑完，网页的「刷新」会说明原因，现算排队等。"""
    global _held
    from app.services import pe_ondemand
    from valuation import pe_rank
    if pe_ondemand.busy():
        raise edgar.EdgarError(409, "手机上刚加的票正在算 PE，服务器内存不够两边一起跑，过一两分钟再试")
    PE_RANK_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(PE_RANK_DIR / pe_rank.LOCK_FILE, "a+b")
    if pe_rank._try_lock(fh):
        _held = fh
        return
    fh.close()
    raise edgar.EdgarError(409, "PE 分位表正在更新，服务器内存不够两边一起跑，过几分钟再试")


def release() -> None:
    global _held
    if _held:
        _held.close()
        _held = None


def wait_until_idle() -> None:
    """给现算 PE 的后台线程用：估值在跑就等着。"""
    while _held:
        time.sleep(1)
