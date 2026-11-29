# -*- coding: utf-8 -*-
"""生成手机页的图标（static/pwa/icons/*.png）。只用标准库，改了图案重跑一次即可：

    python scripts/make_pwa_icons.py

图案：深色底上三根由低到高的柱子，右上角一个绿点。内容都画在中间 60% 以内——
Android 的 maskable 图标会把四周裁成圆或圆角方，只保证中间 80% 可见。
"""
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "static" / "pwa" / "icons"
BG = (11, 12, 16)
BAR = (124, 127, 243)
DOT = (124, 243, 168)
BARS = ((0.22, 0.34, 0.56), (0.42, 0.54, 0.42), (0.62, 0.74, 0.30))   # (x0, x1, 顶边 y)，底边 0.76
BOTTOM = 0.76
DOT_C, DOT_R = (0.74, 0.215), 0.055
SS = 3      # 每个像素 3×3 取样，圆点边缘才不锯齿


def _color(x: float, y: float) -> tuple[int, int, int]:
    if (x - DOT_C[0]) ** 2 + (y - DOT_C[1]) ** 2 <= DOT_R ** 2:
        return DOT
    for x0, x1, top in BARS:
        if x0 <= x < x1 and top <= y < BOTTOM:
            return BAR
    return BG


def _png(size: int) -> bytes:
    rows = bytearray()
    for py in range(size):
        rows.append(0)      # 每行开头的 filter 字节
        for px in range(size):
            acc = [0, 0, 0]
            for sy in range(SS):
                for sx in range(SS):
                    c = _color((px + (sx + .5) / SS) / size, (py + (sy + .5) / SS) / size)
                    acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2]
            rows.extend(v // (SS * SS) for v in acc)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))   # 8 位 RGB，不带透明
            + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
            + chunk(b"IEND", b""))


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for name, size in (("icon-192.png", 192), ("icon-512.png", 512), ("apple-touch-icon.png", 180)):
        (OUT / name).write_bytes(_png(size))
        print(name, size)
