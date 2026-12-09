# -*- coding: utf-8 -*-
"""按键取锁的表有上限：满了先清没人拿着的锁，拿着的不动。"""
import asyncio

from app.core.common import bounded_lock


def test_reuses_lock_for_same_key():
    locks = {}
    assert bounded_lock(locks, "A") is bounded_lock(locks, "A")


def test_prunes_idle_locks_but_keeps_held_ones():
    async def run():
        locks = {}
        held = bounded_lock(locks, "HELD", max_size=3)
        async with held:
            bounded_lock(locks, "B", max_size=3)
            bounded_lock(locks, "C", max_size=3)
            bounded_lock(locks, "D", max_size=3)        # 满了：B、C 没人拿，清掉
            assert set(locks) == {"HELD", "D"}
            assert locks["HELD"] is held
        return locks

    assert len(asyncio.run(run())) == 2
