# -*- coding: utf-8 -*-
"""手机接口的限流：按「谁」和「哪类请求」数最近一段时间的次数，超了回 429。

几档：
  - 注册 / 密码登录：按来源 IP，防有人拿邀请码或密码一个个试。密码登录另有按用户名的
    连错锁定（mobile_store.login），两道各管各的
  - 登录后的所有请求：按用户，防写坏的客户端把服务器刷爆
  - 要去 SEC 取数的请求（财务、分部、内部人、增发）：按用户另数一份，上限低得多 ——
    服务器对 SEC 用的是同一个联系邮箱、同一份 10 次 / 秒的额度，一个人刷不能连累所有人

计数放在进程内存里：服务是单进程部署，重启清零无所谓。多进程部署的话每个进程各数各的，
上限实际是 N 倍，要换成共享存储。
"""
from __future__ import annotations

import os
import time
from collections import deque

AUTH = ("auth", 20, 60.0)       # 每个 IP 每分钟 20 次注册 / 登录
USER = ("user", 240, 60.0)      # 每个用户每分钟 240 次请求
SEC = ("sec", 30, 60.0)         # 每个用户每分钟 30 次要去 SEC 取数的请求
MAIL = ("mail", 5, 3600.0)      # 每个用户 / IP 每小时 5 封验证或找回邮件（省额度，也防拿来轰炸别人邮箱）
# 登录以后再验一次密码的地方（改密码、删号、换绑邮箱 / Google）：拿着偷来的 token 的人
# 不能靠它们一分钟试两百多次密码
REAUTH = ("reauth", 10, 600.0)  # 每个用户 10 分钟 10 次
LOGO = ("logo", 600, 60.0)      # 每个 IP 每分钟 600 次图标（不用登录；一屏名单几十个）
LLM = ("llm", 6, 600.0)         # 每个管理员 10 分钟 6 次手动重跑财报速看（每次调一回模型，要花钱）

_MAX_KEYS = 20_000
_WINDOWS = {b[0]: b[2] for b in (AUTH, USER, SEC, MAIL, REAUTH, LOGO, LLM)}
_LONGEST = max(_WINDOWS.values())


class Limiter:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._hits: dict[tuple, deque] = {}

    def reset(self) -> None:
        self._hits.clear()

    def allow(self, bucket: tuple, who: str, *, count: bool = True) -> float:
        """记一次。没超返回 0；超了返回还要等几秒（这一次不计数）。count=False 只看不记。"""
        name, limit, per = bucket
        now = self._clock()
        q = self._hits.setdefault((name, who), deque())
        while q and now - q[0] >= per:
            q.popleft()
        if len(q) >= limit:
            return max(per - (now - q[0]), 0.1)
        if not count:
            return 0.0
        q.append(now)
        if len(self._hits) > _MAX_KEYS:
            self._prune(now)
        return 0.0

    def _prune(self, now: float) -> None:
        """key 太多时清掉已经没有近期记录的（一堆不同 IP 各来一次的情况）。"""
        # 每个 key 按它自己那一档的窗口判断：用统一的窗口的话，漏掉一小时的 MAIL 会被提前清掉
        # （额度提前重置），取最长的又会让一分钟的档白占一小时内存
        for key in [k for k, q in self._hits.items()
                    if not q or now - q[-1] >= _WINDOWS.get(k[0], _LONGEST)]:
            del self._hits[key]


limiter = Limiter()


def client_ip(request) -> str:
    """请求从哪来。服务在反向代理后面时，直连的对端永远是代理自己 —— 所有人会被算成一个人。
    MOBILE_TRUST_PROXY=1 时改看代理写的 X-Forwarded-For 第一个地址。只有在服务**只能**经
    代理访问时才能开：能直连的话，这个头谁都能随便写。"""
    if os.environ.get("MOBILE_TRUST_PROXY", "").strip().lower() in ("1", "true", "yes"):
        forwarded = request.headers.get("x-forwarded-for", "")
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return request.client.host if request.client else "unknown"
