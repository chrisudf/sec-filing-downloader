# -*- coding: utf-8 -*-
"""标的图标：从上游取一次，整理成统一的方图，存盘，之后都从盘上回。

为什么经服务器转一道，而不是让 app 直接去图标站取：
  - app 直接取的话，图标站能从请求里看出每台手机的自选名单；经这里转，上游只看得到
    服务器在取哪些代码，分不出是谁的
  - 上游给的图不整齐：有的是带底色的方图，有的是透明底的标志，白色标志放在白底上就看不见。
    这里统一整理成 128×128 不透明方图（透明底的按标志深浅配白底或深底），app 只管裁圆角
  - 换图标源只改一个环境变量，app 不用发版

图标是各家公司的商标。默认的上游是公开的免费地址，自己用没问题；对外分发前要换成
有授权的源（见 docs/mobile-api.md）。

环境变量 MOBILE_LOGO_URL：上游地址模板，`{ticker}` 换成代码。不设 = 用默认；设成空 = 关掉
（接口一律 404，app 显示字母方块）。
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx

from app.core.common import bounded_lock
from app.mobile import limit as mobile_limit
from app.mobile import store

DEFAULT_URL = "https://financialmodelingprep.com/image-stock/{ticker}.png"
SIZE = 128
INNER = 0.72                    # 透明底的标志占方图边长的比例，四周留白
LIGHT_TILE = (255, 255, 255)
DARK_TILE = (21, 23, 28)
LIGHT_LOGO = 0.72               # 标志的平均亮度高过这个数就配深底
HIT_TTL = 30 * 86400.0          # 取到的图 30 天后重取一次（公司换标志）
MISS_TTL = 3 * 86400.0          # 上游明确没有的，3 天内不再问
RETRY_AFTER = 300.0             # 上游超时 / 出错的，5 分钟内不再问（不落盘）
MAX_BYTES = 1_000_000
TIMEOUT = 6.0
# 所有人加起来，每分钟最多去上游取这么多次：接口不用登录，别让人拿它当跳板刷上游
FETCH = ("logo_fetch", 120, 60.0)
RETRY_MAX = 2000

_locks: dict[str, asyncio.Lock] = {}
_retry_at: dict[str, float] = {}


class Transient(Exception):
    """上游这一次没给出明确结果（超时、5xx、限流）。"""


def upstream() -> str:
    v = os.environ.get("MOBILE_LOGO_URL")
    return DEFAULT_URL if v is None else v.strip()


def cache_dir() -> Path:
    return store.db_path().parent / "logos"


def _name(ticker: str) -> str:
    return re.sub(r"[^A-Z\-]", "_", ticker)


def _mean_luminance(im) -> float:
    """看得见的像素的平均亮度（0 黑 – 1 白），按不透明度加权。"""
    num = den = 0.0
    px = im.resize((32, 32)).tobytes()                     # RGBA，一个像素 4 字节
    for i in range(0, len(px), 4):
        r, g, b, a = px[i:i + 4]
        if a < 16:
            continue
        w = a / 255
        num += w * (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255
        den += w
    return num / den if den else 0.0


def normalize(raw: bytes) -> bytes | None:
    """上游的图 → 128×128 不透明 PNG。不是图片返回 None。

    没装 Pillow 时不整理：是 PNG / JPEG 就原样回（app 那边白底兜着），别的不要。"""
    try:
        from PIL import Image, ImageOps
    except ImportError:                                     # pragma: no cover
        return raw if raw[:8] == b"\x89PNG\r\n\x1a\n" or raw[:3] == b"\xff\xd8\xff" else None
    try:
        im = Image.open(io.BytesIO(raw))
        if max(im.size) > 4096 or min(im.size) < 8:
            return None
        im = im.convert("RGBA")
    except Exception:
        return None
    alpha = im.getchannel("A")
    hist = alpha.histogram()
    see_through = sum(hist[:16]) / (im.width * im.height)
    if see_through > 0.02:
        # 透明底的标志：裁到看得见的部分，缩进方图中间，按深浅配底色
        box = alpha.point(lambda a: 255 if a >= 16 else 0).getbbox()
        if box is None:
            return None
        im = im.crop(box)
        tile = DARK_TILE if _mean_luminance(im) > LIGHT_LOGO else LIGHT_TILE
        inner = int(SIZE * INNER)
        im.thumbnail((inner, inner), Image.LANCZOS)
        canvas = Image.new("RGBA", (SIZE, SIZE), tile + (255,))
        canvas.alpha_composite(im, ((SIZE - im.width) // 2, (SIZE - im.height) // 2))
        out = canvas.convert("RGB")
    else:
        # 本来就是带底色的方图：铺满
        flat = Image.new("RGBA", im.size, LIGHT_TILE + (255,))
        flat.alpha_composite(im)
        out = ImageOps.fit(flat.convert("RGB"), (SIZE, SIZE), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


async def _download(url: str) -> bytes | None:
    """取到返回字节；上游明确说没有返回 None；说不清的抛 Transient。"""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*"})
    except httpx.HTTPError as e:
        raise Transient(str(e)) from e
    if r.status_code in (404, 410):
        return None
    if r.status_code != 200:
        raise Transient(f"HTTP {r.status_code}")
    if len(r.content) > MAX_BYTES:
        return None
    return r.content


def _fresh(path: Path, ttl: float, now: float) -> bool:
    try:
        return now - path.stat().st_mtime < ttl
    except OSError:
        return False


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


async def get(ticker: str) -> bytes | None:
    """ticker 已经校验过。返回图片字节，或 None（没有 / 关掉了 / 暂时取不到）。"""
    url = upstream()
    if not url:
        return None
    name = _name(ticker)
    d = cache_dir()
    hit, miss = d / f"{name}.png", d / f"{name}.miss"
    now = time.time()
    if _fresh(hit, HIT_TTL, now):
        return _read(hit)
    stale = _read(hit)                                      # 过期的旧图：取不到新的时先用着
    if _fresh(miss, MISS_TTL, now) or _retry_at.get(name, 0) > now:
        return stale
    async with bounded_lock(_locks, name):
        if _fresh(hit, HIT_TTL, time.time()):               # 等锁的时候别人已经取好了
            return _read(hit)
        if mobile_limit.limiter.allow(FETCH, "all"):
            return stale
        try:
            raw = await _download(url.replace("{ticker}", quote(ticker, safe="")))
        except Transient:
            if len(_retry_at) >= RETRY_MAX:          # 只留还没到期的：接口不用登录，别让它无限长
                now = time.time()
                for k in [k for k, v in _retry_at.items() if v <= now]:
                    del _retry_at[k]
                if len(_retry_at) >= RETRY_MAX:
                    _retry_at.clear()
            _retry_at[name] = time.time() + RETRY_AFTER
            return stale
        data = normalize(raw) if raw else None
        d.mkdir(parents=True, exist_ok=True)
        if data is None:
            miss.write_bytes(b"")
            return stale
        tmp = d / f"{name}.tmp"
        tmp.write_bytes(data)
        tmp.replace(hit)                                    # 原子替换：读的人不会读到半张图
        miss.unlink(missing_ok=True)
        _retry_at.pop(name, None)
        return data


def media_type(data: bytes) -> str:
    return "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png"
