# -*- coding: utf-8 -*-
"""标的图标：整理成统一方图、存盘只取一次、上游没有 / 出错各自怎么记、接口不用登录但有限流。"""
import asyncio
import io
import os
import time

import pytest

from app.mobile import limit as mobile_limit
from app.mobile import logo as ml
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

Image = pytest.importorskip("PIL.Image")


def _png(im) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def _mark(color, size=(100, 40)) -> bytes:
    """透明底上一块纯色标志（宽的，不是方的）。"""
    im = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    im.paste(Image.new("RGBA", size, color + (255,)), ((100 - size[0]) // 2, (100 - size[1]) // 2))
    return _png(im)


def _open(data: bytes):
    return Image.open(io.BytesIO(data))


# --------------------------------------------------------------------------
# normalize
# --------------------------------------------------------------------------

def test_dark_mark_on_transparent_gets_a_white_tile():
    out = _open(ml.normalize(_mark((20, 20, 20))))
    assert out.size == (ml.SIZE, ml.SIZE) and out.mode == "RGB"
    assert out.getpixel((2, 2)) == ml.LIGHT_TILE                    # 四周是底色
    assert out.getpixel((ml.SIZE // 2, ml.SIZE // 2)) == (20, 20, 20)
    # 标志缩在中间，左右留白：最左边那一列全是底色
    assert all(out.getpixel((6, y)) == ml.LIGHT_TILE for y in range(ml.SIZE))


def test_white_mark_on_transparent_gets_a_dark_tile():
    """白色标志放白底上看不见（QQQ 的 Invesco 标志就是这样）。"""
    out = _open(ml.normalize(_mark((255, 255, 255))))
    assert out.getpixel((2, 2)) == ml.DARK_TILE
    assert out.getpixel((ml.SIZE // 2, ml.SIZE // 2)) == (255, 255, 255)


def test_opaque_tile_is_kept_full_bleed():
    out = _open(ml.normalize(_png(Image.new("RGB", (200, 200), (10, 120, 200)))))
    assert out.size == (ml.SIZE, ml.SIZE)
    assert out.getpixel((0, 0)) == (10, 120, 200) and out.getpixel((127, 127)) == (10, 120, 200)


def test_non_square_opaque_image_is_center_cropped():
    im = Image.new("RGB", (300, 100), (200, 0, 0))
    im.paste(Image.new("RGB", (100, 100), (0, 0, 200)), (100, 0))   # 中间一块蓝
    out = _open(ml.normalize(_png(im)))
    assert out.getpixel((64, 64)) == (0, 0, 200) and out.getpixel((3, 64)) == (0, 0, 200)


def test_palette_and_jpeg_inputs():
    pal = Image.new("RGB", (64, 64), (0, 150, 0)).convert("P")
    assert _open(ml.normalize(_png(pal))).getpixel((30, 30))[1] > 120
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (250, 250, 250)).save(buf, "JPEG")
    assert _open(ml.normalize(buf.getvalue())).size == (ml.SIZE, ml.SIZE)


@pytest.mark.parametrize("raw", [b"", b"<html>not found</html>", b"\x89PNG\r\n\x1a\nbroken",
                                 _png(Image.new("RGBA", (50, 50), (0, 0, 0, 0))),      # 全透明
                                 _png(Image.new("RGB", (4, 4), (1, 2, 3)))])           # 太小
def test_garbage_is_rejected(raw):
    assert ml.normalize(raw) is None


# --------------------------------------------------------------------------
# get：存盘、没有、出错
# --------------------------------------------------------------------------

class Upstream:
    """假上游：记下被问了哪些地址，按脚本回。"""

    def __init__(self, monkeypatch, reply):
        self.urls: list[str] = []
        self.reply = reply

        async def download(url):
            self.urls.append(url)
            r = self.reply(url) if callable(self.reply) else self.reply
            if isinstance(r, Exception):
                raise r
            return r
        monkeypatch.setattr(ml, "_download", download)


def get(ticker):
    return asyncio.run(ml.get(ticker))


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("MOBILE_DB", str(tmp_path / "m.db"))
    monkeypatch.delenv("MOBILE_LOGO_URL", raising=False)
    mobile_limit.limiter.reset()
    ml._retry_at.clear()
    ml._locks.clear()
    return tmp_path / "logos"


def test_fetched_once_then_served_from_disk(cache, monkeypatch):
    up = Upstream(monkeypatch, _mark((0, 0, 0)))
    first = get("AAA")
    assert _open(first).size == (ml.SIZE, ml.SIZE)
    assert get("AAA") == first
    assert up.urls == [ml.DEFAULT_URL.replace("{ticker}", "AAA")]
    assert (cache / "AAA.png").read_bytes() == first


def test_upstream_says_no_is_remembered(cache, monkeypatch):
    up = Upstream(monkeypatch, None)
    assert get("ZZZ") is None
    assert get("ZZZ") is None
    assert len(up.urls) == 1 and list(cache.glob("*.miss")) == []       # 不落盘：乱写的代码留不下文件
    assert ml._retry_at["ZZZ"] - time.time() > ml.MISS_TTL - 60
    ml._retry_at["ZZZ"] = time.time() - 1                               # 记到期了再问一次
    assert get("ZZZ") is None
    assert len(up.urls) == 2


def test_old_miss_files_are_swept_once(cache, monkeypatch):
    cache.mkdir()
    (cache / "OLD.miss").write_bytes(b"")
    monkeypatch.setattr(ml, "_swept", False)
    Upstream(monkeypatch, _mark((0, 0, 0)))
    get("AAA")
    assert [p.name for p in cache.iterdir()] == ["AAA.png"]


def test_one_source_cannot_use_up_the_shared_budget(cache, monkeypatch):
    """一个来源乱写代码：只用完它自己的份，别人没缓存过的图标照样取得到。"""
    up = Upstream(monkeypatch, None)
    monkeypatch.setattr(ml, "FETCH_IP", ("logo_fetch_ip", 3, 60.0))
    for t in ("QA", "QB", "QC", "QD", "QE"):
        asyncio.run(ml.get(t, "1.1.1.1"))
    assert len(up.urls) == 3
    up.reply = _mark((0, 0, 0))
    assert asyncio.run(ml.get("NVDA", "2.2.2.2")) is not None


def test_not_an_image_counts_as_no(cache, monkeypatch):
    up = Upstream(monkeypatch, b"<html>rate limited</html>")
    assert get("AAA") is None
    assert get("AAA") is None
    assert len(up.urls) == 1


def test_upstream_error_is_not_remembered_as_missing(cache, monkeypatch):
    up = Upstream(monkeypatch, ml.Transient("timeout"))
    assert get("AAA") is None
    assert not (cache / "AAA.miss").exists()
    assert get("AAA") is None                    # 5 分钟内不再问
    assert len(up.urls) == 1
    ml._retry_at["AAA"] = time.time() - 1                 # 过了这 5 分钟
    up.reply = _mark((0, 0, 0))
    assert get("AAA") is not None
    assert len(up.urls) == 2


def test_expired_logo_is_refetched_and_old_one_survives_a_failure(cache, monkeypatch):
    up = Upstream(monkeypatch, _mark((0, 0, 0)))
    first = get("AAA")
    old = time.time() - ml.HIT_TTL - 10
    os.utime(cache / "AAA.png", (old, old))
    up.reply = ml.Transient("down")
    assert get("AAA") == first                   # 取不到新的，旧的先用着
    ml._retry_at.clear()
    up.reply = _mark((200, 0, 0))
    second = get("AAA")
    assert second != first and len(up.urls) == 3
    assert (cache / "AAA.png").read_bytes() == second


def test_url_template_and_switch_off(cache, monkeypatch):
    up = Upstream(monkeypatch, _mark((0, 0, 0)))
    monkeypatch.setenv("MOBILE_LOGO_URL", "https://logos.example/t/{ticker}?size=128")
    get("BRK-B")
    assert up.urls == ["https://logos.example/t/BRK-B?size=128"]
    assert (cache / "BRK-B.png").exists()
    monkeypatch.setenv("MOBILE_LOGO_URL", "")
    assert get("BRK-B") is None                  # 关掉后连存着的也不给
    assert get("CCC") is None
    assert len(up.urls) == 1


def test_file_name_cannot_leave_the_cache_dir(cache, monkeypatch):
    Upstream(monkeypatch, _mark((0, 0, 0)))
    get("..")                                    # validate_ticker 放得过这个
    assert [p.name for p in cache.iterdir()] == ["__.png"]


def test_global_fetch_budget(cache, monkeypatch):
    up = Upstream(monkeypatch, _mark((0, 0, 0)))
    monkeypatch.setattr(ml, "FETCH", ("logo_fetch", 2, 60.0))
    assert get("AAA") and get("BBB")
    assert get("CCC") is None                    # 这一分钟的名额用完了
    assert not (cache / "CCC.miss").exists()              # 不记成「没有」
    assert get("AAA")                            # 存着的照给
    assert len(up.urls) == 2


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

def test_endpoint_needs_no_login_and_is_cacheable(env, monkeypatch):
    client, _login, _ = env
    ml._retry_at.clear()
    Upstream(monkeypatch, _mark((0, 0, 0)))
    r = client.get("/api/m/logo/aaa")                     # 没带 token；小写也行
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "public, max-age=604800"
    assert _open(r.content).size == (ml.SIZE, ml.SIZE)


def test_endpoint_404_and_bad_ticker(env, monkeypatch):
    client, _login, _ = env
    ml._retry_at.clear()
    up = Upstream(monkeypatch, None)
    assert client.get("/api/m/logo/ZZZ").status_code == 404
    assert client.get("/api/m/logo/A1$").status_code == 400
    assert client.get("/api/m/logo/" + "A" * 11).status_code == 400
    assert len(up.urls) == 1                              # 格式不对的根本不去问上游


def test_endpoint_rate_limited_by_ip(env, monkeypatch):
    client, _login, _ = env
    ml._retry_at.clear()
    Upstream(monkeypatch, _mark((0, 0, 0)))
    monkeypatch.setattr(mobile_limit, "LOGO", ("logo", 3, 60.0))
    assert [client.get("/api/m/logo/AAA").status_code for _ in range(4)] == [200, 200, 200, 429]
