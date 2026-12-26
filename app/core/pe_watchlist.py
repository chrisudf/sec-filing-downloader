# -*- coding: utf-8 -*-
"""网页 Watchlist PE 的票单：单独一个文本文件，和 watchlist-scanner 的 watchlist.toml 互不影响。

- 仓库里的 valuation/watchlist.txt 是初始名单。
- 网页上改过一次以后，用的是 reports/pe_rank/watchlist.txt（线上是 docker 卷，重建容器不丢），
  仓库里那份就不再读了；要回到初始名单，删掉它即可。

格式：一行一只，`#` 后面是注释；ETF / 指数在代码后面空一格写 etf（SEC 没有 EPS，不用去取）。
没写也行：取不到数时会问一次 Yahoo 是不是基金。文件里的顺序就是网页「票单顺序」。
"""
from __future__ import annotations

import os
from pathlib import Path

from app.core import edgar
from app.core.common import validate_ticker

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "valuation" / "watchlist.txt"
LIVE = ROOT / "reports" / "pe_rank" / "watchlist.txt"
MAX_TICKERS = 80        # 每只约 13 秒，整表刷新限时 30 分钟（pe_rank_service.TIMEOUT）

HEADER = ("# 网页 Watchlist PE 的票单（网页上「编辑名单」保存的）。一行一只，ETF 在后面写 etf。\n"
          "# 可以直接改；网页下次保存会整份重写，自己加的注释不保留。\n")


def path() -> Path:
    return LIVE if LIVE.exists() else SEED


def parse(text: str) -> list[tuple[str, str]]:
    """-> [(代码, kind)]，去重保序。纯函数。"""
    out: dict[str, str] = {}
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if words:
            out.setdefault(words[0].upper(), words[1].lower() if len(words) > 1 else "stock")
    return list(out.items())


def read(p: Path | None = None) -> list[tuple[str, str]]:
    # utf-8-sig：Windows 记事本存的文件开头可能带 BOM，不去掉会粘在第一行上
    # 手改时存成了别的编码：坏掉的只会是注释，代码都是英文字母，不能让整个页面打不开
    return parse((p or path()).read_text(encoding="utf-8-sig", errors="replace"))


def tickers() -> list[str]:
    return [t for t, _ in read()]


def save(names: list[str]) -> list[str]:
    """整份替换，返回存下来的名单。代码不对、空名单、太多都不存。"""
    clean: list[str] = []
    for raw in names:
        try:
            t = validate_ticker(raw).replace(".", "-")      # BRK.B：SEC 和 Yahoo 都写 BRK-B
        except edgar.EdgarError:
            raise edgar.EdgarError(400, f"股票代码格式不对：{raw.strip()[:20] or '（空）'}")
        if t not in clean:
            clean.append(t)
    if not clean:
        raise edgar.EdgarError(400, "名单不能是空的")
    if len(clean) > MAX_TICKERS:
        raise edgar.EdgarError(400, f"最多 {MAX_TICKERS} 只，现在有 {len(clean)} 只")
    kinds = dict(read(SEED)) | dict(read())                 # 原来标过 etf 的接着标
    lines = [t if kinds.get(t, "stock") == "stock" else f"{t} {kinds[t]}" for t in clean]
    LIVE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LIVE.with_name(f".{LIVE.name}.{os.getpid()}.tmp")
    tmp.write_text(HEADER + "\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, LIVE)
    return clean
