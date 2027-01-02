# -*- coding: utf-8 -*-
"""网页 Watchlist PE 的票单：服务器上一份默认名单，每个人的增删存在自己的浏览器里。

- 仓库里的 valuation/watchlist.txt 是初始名单。
- 有 reports/pe_rank/watchlist.txt 时用它（线上是 docker 卷，重建容器不丢），仓库里那份不再读；
  删掉它就回到初始名单。只能在服务器上改，网页不写这个文件。
- 网页把自己的增删随请求带来（add / remove），只影响这一次的回应，服务器不存。
- 和 watchlist-scanner 的 watchlist.toml 互不影响。

格式：一行一只，`#` 后面是注释；ETF / 指数在代码后面空一格写 etf（SEC 没有 EPS，不用去取）。
没写也行：取不到数时会问一次 Yahoo 是不是基金。文件里的顺序就是网页「票单顺序」。
"""
from __future__ import annotations

from pathlib import Path

from app.core import edgar
from app.core.common import validate_ticker

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / "valuation" / "watchlist.txt"
LIVE = ROOT / "reports" / "pe_rank" / "watchlist.txt"
MAX_TICKERS = 80        # 一个人的名单最多几只（默认的 + 自己加的）；自己加的要现算，每只约 10 秒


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


def codes(text: str) -> list[str]:
    """逗号分隔的代码 -> 统一写法（大写，BRK.B 写成 BRK-B），去重保序。有一个不对就报错。"""
    out: list[str] = []
    for raw in filter(str.strip, text.split(",")):
        try:
            t = validate_ticker(raw).replace(".", "-")      # SEC 和 Yahoo 都写 BRK-B
        except edgar.EdgarError:
            raise edgar.EdgarError(400, f"股票代码格式不对：{raw.strip()[:20]}")
        if t not in out:
            out.append(t)
    return out


def personal(add: str = "", remove: str = "") -> list[str]:
    """默认名单去掉 remove、末尾接上 add。同一只两边都有时算加。"""
    added, gone, default = codes(add), set(codes(remove)), tickers()
    return [t for t in default if t not in gone or t in added] + [t for t in added if t not in default]


def fitted(add: str = "", remove: str = "") -> list[str]:
    """看表用：超过上限不报错，从默认名单的末尾去掉，自己加的留着。默认名单以后变长，
    不能让存过增删的浏览器打不开页面、也不能悄悄丢掉自己加的票。"""
    names, default = personal(add, remove), set(tickers())
    own = [t for t in names if t not in default][:MAX_TICKERS]
    return [t for t in names if t in default][:MAX_TICKERS - len(own)] + own


def check(names: list[str]) -> list[str]:
    if not names:
        raise edgar.EdgarError(400, "名单不能是空的")
    if len(names) > MAX_TICKERS:
        raise edgar.EdgarError(400, f"最多 {MAX_TICKERS} 只，现在有 {len(names)} 只")
    return names
