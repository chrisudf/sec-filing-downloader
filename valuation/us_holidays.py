# -*- coding: utf-8 -*-
"""美国联邦假日：SEC 这些天不收件，13F 截止日和 Form 4 迟报天数都要跳过。"""
from datetime import date, timedelta


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    return d - timedelta(days=1) if d.weekday() == 5 else d + timedelta(days=1) if d.weekday() == 6 else d


def federal_holidays(year: int) -> set[date]:
    """SEC 不收件的联邦假日（落在周末的按惯例挪到周五 / 周一）。"""
    return {
        _observed(date(year, 1, 1)),
        _nth_weekday(year, 1, 0, 3),        # 马丁·路德·金纪念日
        _nth_weekday(year, 2, 0, 3),        # 总统日
        _last_weekday(year, 5, 0),          # 阵亡将士纪念日
        _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),        # 劳动节
        _nth_weekday(year, 10, 0, 2),       # 哥伦布日
        _observed(date(year, 11, 11)),
        _nth_weekday(year, 11, 3, 4),       # 感恩节
        _observed(date(year, 12, 25)),
    }
