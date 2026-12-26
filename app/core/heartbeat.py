# -*- coding: utf-8 -*-
"""定时任务报平安：跑成功了访问一次心跳服务（healthchecks.io 这类）的地址，到点没收到由那边发邮件。

任务失败只在服务器的日志里留一行，没人天天去看；机器断电、cron 没起来更是一行都没有。所以反过来：
只报成功，「没收到」就是出事了。地址放环境变量，没配就什么都不做：

  PE_RANK_HEARTBEAT_URL        每日 PE 表（valuation/pe_rank.py）
  F13_HEARTBEAT_URL            每日 13F（app/mobile/f13.py）
  MOBILE_BACKUP_HEARTBEAT_URL  每日账号库备份（deploy/mobile-db-backup.sh 最后一步）

本机拉备份那一步是 PowerShell，读用户环境变量 SEC_BACKUP_PULL_HEARTBEAT_URL（scripts/mobile_backup_pull.ps1）。
财报速看是常驻的轮询，有自己的一套（app/mobile/earnings.py 的 ping_heartbeat）。

命令行：python -m app.core.heartbeat MOBILE_BACKUP_HEARTBEAT_URL
"""
from __future__ import annotations

import os
import sys

import httpx

TIMEOUT = 10.0


def ping(var: str) -> bool:
    """访问一次环境变量 var 里的地址，返回有没有报上。报不上不抛：不能因为它让跑成功的任务变成失败。"""
    url = os.environ.get(var, "").strip()
    if not url:
        return False
    try:
        httpx.get(url, timeout=TIMEOUT).raise_for_status()
        return True
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        # 不写地址：拿到地址的人就能替它报平安
        print(f"心跳没报上去（{var}）：{type(e).__name__}", file=sys.stderr)
        return False


if __name__ == "__main__":
    for name in sys.argv[1:]:
        ping(name)
