# -*- coding: utf-8 -*-
"""手机接口的「按用户视图」：拿 scanner 按票算好的结果，套上这个用户的价值区。

全是纯函数，不读文件、不联网。

为什么 scanner 不用为多用户拆开：scanner.next_state 里价值区只在「收盘在 20 日线下、
又不是右侧止损当天」这一个分支起作用——把 PULLBACK 改叫 LEFT_ZONE / NEAR_ZONE。
右侧状态 (CONFIRMED / TREND) 和 UPTREND 都不看价值区。所以换一个用户的价值区，
只要把这两个标签退回 PULLBACK 再按新区间重贴一次。

口径必须和 scanner 保持一致的两处（改 scanner 时同步改这里）：
  - user_state  <->  scanner.next_state 的 in_zone / near_zone 判定
  - zone_pos    <->  scanner.zone_position 的文案
"""
from __future__ import annotations

import math

RIGHT_SIDE = ("CONFIRMED", "TREND")
ZONE_STATES = ("LEFT_ZONE", "NEAR_ZONE")
NEAR_PCT_DEFAULT = 5.0      # scanner SETTINGS_DEFAULTS["near_zone_pct"]


def valid_zone(zone) -> tuple[float, float] | None:
    """[下沿, 上沿]：两个有限正数且下沿 < 上沿，否则 None。"""
    try:
        lo, hi = (float(x) for x in zone)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lo) and math.isfinite(hi)) or lo <= 0 or hi <= lo:
        return None
    return lo, hi


def effective_zone(default: dict | None, user: dict | None, *,
                   allow_default: bool = True) -> dict | None:
    """生效顺序：用户自己填的 > 默认 (watchlist.toml 里作者的区间) > 没有。

    default / user 形如 {"lo", "hi", "asof"}；返回多一个 source = "user" | "default"。
    allow_default=False 时不给默认区间（上架后可以整体关掉作者区间，只剩用户自填）。"""
    if user and valid_zone((user.get("lo"), user.get("hi"))):
        return {"lo": float(user["lo"]), "hi": float(user["hi"]),
                "asof": user.get("asof"), "source": "user"}
    if allow_default and default and valid_zone((default.get("lo"), default.get("hi"))):
        return {"lo": float(default["lo"]), "hi": float(default["hi"]),
                "asof": default.get("asof"), "source": "default"}
    return None


def base_state(state: str | None) -> str | None:
    """去掉价值区之后的状态：两个价值区标签退回 PULLBACK，其余不变。"""
    return "PULLBACK" if state in ZONE_STATES else state


def user_state(state: str | None, prev_state: str | None, close: float | None,
               zone: dict | None, near_pct: float = NEAR_PCT_DEFAULT) -> str | None:
    """scanner 给的状态 -> 这个用户的价值区下的状态。

    zone 是默认区间时直接用 scanner 的结果（scanner 就是按它算的，不重算，避免两边
    舍入不同导致同一只票两个标签）。"""
    if zone and zone.get("source") == "default":
        return state
    base = base_state(state)
    if base != "PULLBACK" or zone is None or close is None:
        return base
    # 右侧止损当天 scanner 固定给 PULLBACK，不看价值区
    if state == "PULLBACK" and prev_state in RIGHT_SIDE:
        return base
    if close <= zone["hi"]:
        return "LEFT_ZONE"
    if close <= zone["hi"] * (1 + near_pct / 100):
        return "NEAR_ZONE"
    return "PULLBACK"


def zone_pos(close: float | None, zone: dict | None) -> dict | None:
    """现价相对价值区的位置：where = above | in | below，pct 相对最近的那条边。"""
    if close is None or zone is None:
        return None

    def fmt(v: float) -> str:      # 贴边时给一位小数，同 scanner.zone_position
        return f"{v:+.1f}%" if abs(v) < 1 else f"{v:+.0f}%"

    if close > zone["hi"]:
        pct = (close / zone["hi"] - 1) * 100
        return {"where": "above", "pct": pct, "label": f"上方{fmt(pct)}"}
    if close < zone["lo"]:
        pct = (close / zone["lo"] - 1) * 100
        return {"where": "below", "pct": pct, "label": f"破下沿{fmt(pct)}"}
    return {"where": "in", "pct": 0.0, "label": "区内"}
