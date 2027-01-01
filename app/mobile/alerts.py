# -*- coding: utf-8 -*-
"""盘中提醒：价格提醒（现价涨到 / 跌到某个数）和 zone_live（现价进入自己的价值区 / 跌破下沿）。

扫描一天只有开盘、尾盘两份，这两样等不了：服务器在美股盘前到盘后（纽约时间工作日 4:00–20:00，
按 America/New_York 算，夏令时自动跟）每分钟取一轮报价来比。默认不启动：MOBILE_PUSH=1 而且
MOBILE_ALERTS=1 才起（发送、回执都复用 mobile_push，那边没开就没人查回执）。和推送轮询一样
只支持单进程部署。没开的时候接口照常能增删提醒，只是不会触发（server_enabled=false）。

每一轮：
  1. 要看哪些票 = 所有人还在等的价格提醒的票 ∪ 开了 zone_live（而且有设备）的人名单里有价值区的票。
     一轮最多 MAX_TICKERS 只，超了先保价格提醒（先建的在前），其余这一轮不看，记一条日志。
  2. 报价走 mobile_quotes.get_quotes：和 app 的报价共用同一份 15 秒缓存、同一份全局额度
     （每分钟最多向 Yahoo 取 600 次）。一只没缓存的票一次请求，另加每 10 分钟一次日线（昨收）。
     所以最坏每分钟约 MAX_TICKERS × 1.1 次；只有自己一个人、三十只票时约每分钟 33 次。
  3. 用哪个价：盘前 / 盘后有成交就用那一笔，否则用常规时段最新价；这一笔成交超过 FRESH 没更新
     就不用（盘前还没成交时拿到的是昨天的收盘价，不能拿它当现价去触发）。
  4. 价格提醒：above 是现价 >= 设的价，below 是现价 <= 设的价。触发一次记下 triggered_at，
     不再推；要再等一次得在 app 里重新打开（rearm）。建的时候现价已经在那一边的，第一轮就触发。
  5. zone_live：和上一次看到的位置比 —— 从上方进到区内报「进入价值区」，从区内 / 上方掉到下沿
     以下报「跌破价值区下沿」。同一只票同一个方向纽约时间一天最多一次（在边上来回穿不会连着响）。
     第一次看到这只票、或者价值区改过（用户自己改、默认区间改）只记位置不报。
     尾盘扫描的「进入价值区」照常另推一条（那是收盘确认，类别 state）。
  6. 拆股 / 合股：设的价和价值区不会自动换算（分拆上市也会被当成拆股，换错了更糟）。报价里带着
     拆股、而提醒是在那之前设的，就不拿新价去比，推一条「请重设」（提醒记成已触发；自己填的区间
     每次拆股只说一次，默认区间不出声，等 scanner 作废它）。拆股当天开盘前 Yahoo 还没登记时看不出来，
     这时靠跳变认：比上一轮的价或昨收高出 / 低出近一倍的照常推，后面加一句先核对。
  7. 发：要发的先写进 alert_outbox，再按用户合成一条发出去。一个用户这一轮只有一只票的事，
     点开是那只票（/ticker/XXX），滚到价格提醒或价值区那张卡片；好几只票，点开是动态页
     （/feed）—— app 只认这两种跳转。
     静音时段里不发，留在 outbox 里，静音一结束的那一轮合成一条补推（价格提醒照样已经记成
     触发了：价格是那时候到的，不是静音结束时）。推送服务暂时不通也留着下一轮再发。
     留了超过 24 小时还没发出去的丢掉。发不依赖开盘：静音在收盘后才结束也照常补推。
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import suppress
from datetime import datetime, timezone

from app.mobile import push as mobile_push
from app.mobile import quotes as mobile_quotes
from app.mobile import store
from app.mobile import stream as mobile_stream
from app.mobile.context import Ctx, Shared, before_split

log = logging.getLogger("mobile_alerts")

MAX_TICKERS = 150           # 一轮最多看这么多只票
FRESH = 15 * 60             # 报价里这一笔成交超过这么久没更新就不拿来比
DIGEST_LINES = 4
SESSION_LABEL = {"pre": "盘前", "regular": "盘中", "post": "盘后"}


def enabled() -> bool:
    """MOBILE_ALERTS=1 而且推送本身开着（MOBILE_PUSH=1）才算开。"""
    on = os.environ.get("MOBILE_ALERTS", "").strip().lower() in ("1", "true", "yes")
    return on and mobile_push.enabled()


def interval() -> float:
    try:
        return max(30.0, float(os.environ.get("MOBILE_ALERTS_INTERVAL", "60")))
    except ValueError:
        return 60.0


# --------------------------------------------------------------------------
# 纯函数：用哪个价、触发没有、位置变没变
# --------------------------------------------------------------------------

def live_price(q: dict | None, now: float) -> tuple[float, str] | None:
    """一份报价里现在能当「现价」用的那个数和它的时段；没有 / 太旧返回 None。"""
    if not q:
        return None
    ext = q.get("ext")
    if ext and ext.get("price") is not None:
        price, when, session = ext["price"], ext.get("time"), ext.get("session") or "pre"
    else:
        price, when, session = q.get("price"), q.get("time"), "regular"
    if price is None or when is None or now - when > FRESH or price <= 0:
        return None
    return float(price), session


def alert_hit(alert: dict, price: float) -> bool:
    return price >= alert["price"] if alert["kind"] == "above" else price <= alert["price"]


def _money(v: float) -> str:
    return f"{v:,.2f}" if v >= 1 else f"{v:.4g}"


def alert_text(alert: dict, price: float, session: str) -> str:
    verb = "涨到" if alert["kind"] == "above" else "跌到"
    return f"{SESSION_LABEL.get(session, '')}{verb} {_money(price)}，到了你设的 {_money(alert['price'])}"


JUMP = 1.8                  # 和上一轮的价（或昨收）差出这么多倍，就提醒一句可能是拆股


def jumped(price: float, *refs: float | None) -> bool:
    return any(r and max(price / r, r / price) >= JUMP for r in refs)


JUMP_NOTE = "（和上次看到的价差得很多，先核对是不是拆股或合股）"


def split_text(split: dict) -> str:
    return f"{split['day'][5:]} {mobile_quotes.split_label(split)}"


def zone_step(was: dict | None, zone: dict, price: float, session: str, day: str
              ) -> tuple[dict, str | None]:
    """一只票这一轮的 zone_live：返回 (要记下的新一行, 要报的一句话或 None)。

    was 是上一次记的（{"pos", "lo", "hi", "in_day", "below_day"}），day 是纽约时间今天。"""
    pos = "above" if price > zone["hi"] else "below" if price < zone["lo"] else "in"
    row = {"pos": pos, "lo": zone["lo"], "hi": zone["hi"],
           "in_day": (was or {}).get("in_day"), "below_day": (was or {}).get("below_day")}
    if not was or was["lo"] != zone["lo"] or was["hi"] != zone["hi"]:
        return row, None                # 第一次看到 / 区间改过：只记，不当成行情变化
    label = SESSION_LABEL.get(session, "")
    if pos == "in" and was["pos"] == "above" and was.get("in_day") != day:
        row["in_day"] = day
        return row, (f"{label}进入价值区：现价 {_money(price)}，"
                     f"区间 {zone['lo']:g}–{zone['hi']:g}")
    if pos == "below" and was["pos"] in ("above", "in") and was.get("below_day") != day:
        row["below_day"] = day
        return row, f"{label}跌破价值区下沿：现价 {_money(price)}，下沿 {zone['lo']:g}"
    return row, None


def zone_split(was: dict | None, zone: dict, split: dict) -> tuple[dict, str | None]:
    """价值区是拆股前定的：不比位置，记成 "split"。自己填的说一次请重设，默认区间不出声。"""
    row = {"pos": "split", "lo": zone["lo"], "hi": zone["hi"],
           "in_day": (was or {}).get("in_day"), "below_day": (was or {}).get("below_day")}
    if zone.get("source") != "user" or (was or {}).get("pos") == "split":
        return row, None
    return row, f"{split_text(split)}，你填的价值区 {zone['lo']:g}–{zone['hi']:g} 是拆股前的，请重设"


def digest(rows: list[dict]) -> dict:
    """一个用户待发的几件事合成一条通知。只有一只票：点开是那只票；好几只：点开是动态页。
    同一只票既有价格提醒又有价值区的：滚到价值区，价格提醒那张卡片就挨在它下面。"""
    focus = None
    tickers = list(dict.fromkeys(r["ticker"] for r in rows))
    if len(tickers) == 1:
        title, url = tickers[0], f"/ticker/{tickers[0]}"
        lines = [r["text"] for r in rows[:DIGEST_LINES]]
        kinds = {r["focus"] for r in rows}
        focus = kinds.pop() if len(kinds) == 1 else "zone"
    else:
        title, url = f"{len(rows)} 条盘中提醒", "/feed"
        lines = [f"{r['ticker']} {r['text']}" for r in rows[:DIGEST_LINES]]
    if len(rows) > DIGEST_LINES:
        lines.append(f"…还有 {len(rows) - DIGEST_LINES} 条")
    return {"title": title, "body": "\n".join(lines), "data": mobile_push.link(url, focus),
            "sound": "default", "channelId": "default", "priority": "high"}


# --------------------------------------------------------------------------
# 一轮
# --------------------------------------------------------------------------

def _collect() -> tuple[list[dict], list[tuple[dict, dict[str, dict]]], list[str]]:
    """(还在等的价格提醒, [(开了 zone_live 的用户, {代码: 生效的价值区})], 这一轮要看的票)。"""
    alerts = store.pending_alerts()
    watchers: list[tuple[dict, dict[str, dict]]] = []
    users = store.zone_live_users()
    if users:
        shared = Shared()
        for user in users:
            ctx = Ctx(user, shared)
            zones = {t: z for t in ctx.tickers if (z := ctx.zone(t))}
            if zones:
                watchers.append((user, zones))
    wanted = list(dict.fromkeys([a["ticker"] for a in alerts]
                                + [t for _u, zones in watchers for t in zones]))
    if len(wanted) > MAX_TICKERS:
        log.warning("盘中提醒要看 %d 只票，超过一轮的上限 %d：多出来的这一轮不看",
                    len(wanted), MAX_TICKERS)
        wanted = wanted[:MAX_TICKERS]
    return alerts, watchers, wanted


_last: dict[str, float] = {}        # 代码 -> 上一轮看到的现价，只用来认跳变


def _evaluate(alerts, watchers, quotes: dict, now: datetime) -> int:
    """拿报价比一遍：触发的价格提醒记成已触发、zone_live 的位置记下来，要报的写进 outbox。
    返回新写进 outbox 的条数。"""
    ts = now.timestamp()
    day = now.astimezone(mobile_stream.NY).date().isoformat()
    live = {t: p for t, q in quotes.items() if (p := live_price(q, ts))}
    splits = {t: q["split"] for t, q in quotes.items() if q and q.get("split")}
    odd = {t for t, (price, _s) in live.items()
           if t not in splits and jumped(price, _last.get(t), (quotes[t] or {}).get("prev_close"))}
    for t in [t for t in _last if t not in quotes]:
        del _last[t]
    _last.update({t: price for t, (price, _s) in live.items()})
    n = 0
    for a in alerts:
        hit, split = live.get(a["ticker"]), splits.get(a["ticker"])
        set_day = datetime.fromtimestamp(a["created"], mobile_stream.NY).date().isoformat()
        if split and set_day < split["day"]:
            text = f"{split_text(split)}，你设的 {_money(a['price'])} 是拆股前的价，请重设"
        elif hit and alert_hit(a, hit[0]):
            text = alert_text(a, *hit) + (JUMP_NOTE if a["ticker"] in odd else "")
        else:
            continue
        if store.trigger_alert(a["id"], ts, text):      # 记成已触发和写进 outbox 是一个事务
            n += 1
    for user, zones in watchers:
        try:
            was = store.get_zone_live(user["id"])
            rows, texts = {}, []
            for t, zone in zones.items():
                if t not in live:
                    continue
                if t in splits and before_split(zone, splits[t]["day"]):
                    rows[t], text = zone_split(was.get(t), zone, splits[t])
                else:
                    rows[t], text = zone_step(was.get(t), zone, live[t][0], live[t][1], day)
                    if text and t in odd:
                        text += JUMP_NOTE
                if text:
                    texts.append((t, text))
            store.save_zone_live(user["id"], rows, texts, ts)      # 位置和 outbox 一个事务
            n += len(texts)
        except Exception:  # noqa: BLE001 —— 一个用户出错不能拖住别的用户
            log.exception("盘中提醒处理用户 %s 失败", user["name"])
    return n


# 用户 id -> (那一份 outbox 的行号, 已经直发成功的 (Expo token, Firebase 设备号))。Expo 临时失败、
# 整份留到下一轮时，已经直发收到的安卓不再发一次（和 mobile_push._direct_sent 一个做法）。
# 下一轮多了新的行就算新的一份，照发给所有设备：新的那条要送到，旧的几条跟着重复一次可以接受。
# 只在内存里：进程重启最多重复一条。
_direct_sent: dict[int, tuple[tuple[int, ...], set[tuple[str, str | None]]]] = {}


async def _flush(now: datetime, post, fcm_post) -> int:
    """把 outbox 里能发的发出去，返回发出去的通知条数（一台设备算一条）。"""
    ts = now.timestamp()
    pending = await asyncio.to_thread(lambda: store.get_outbox(before=ts - store.OUTBOX_KEEP))
    for uid in set(_direct_sent) - set(pending):
        del _direct_sent[uid]               # 那一份已经发完 / 过期了
    sent = 0
    for uid, rows in pending.items():
        try:
            ids = [r["id"] for r in rows]
            devices = await asyncio.to_thread(store.get_devices, uid)
            if not devices:                 # 没设备可推（退出了、停用了）：不留着
                await asyncio.to_thread(store.drop_outbox, ids)
                continue
            if mobile_push.in_quiet(await asyncio.to_thread(store.get_quiet, uid), now):
                continue                    # 静音中：留着，静音结束后的那一轮合成一条发
            prev = _direct_sent.get(uid)
            already = prev[1] if prev and prev[0] == tuple(ids) else set()
            todo = [d for d in devices if mobile_push._reg(d) not in already]
            result = await mobile_push.deliver(digest(rows), todo, post, fcm_post)
            for token in result["dead"]:
                await asyncio.to_thread(store.remove_device, token)
            for err in result["errors"]:
                log.warning("盘中提醒推给用户 %s: %s", uid, err)
            if result["tickets"]:
                await asyncio.to_thread(store.add_tickets, result["tickets"], ts)
            if mobile_push.again(result, ("alert", uid, *ids)):
                # 推送服务暂时不通：留着下一轮再发；已经直发到的记下，下一轮跳过
                done = set(result["direct"])
                _direct_sent[uid] = (tuple(ids), already | {mobile_push._reg(d) for d in todo
                                                            if d["token"] in done})
                continue
            _direct_sent.pop(uid, None)
            await asyncio.to_thread(store.drop_outbox, ids)
            sent += len(devices) - len(result["dead"])
        except Exception:  # noqa: BLE001
            log.exception("盘中提醒发给用户 %s 失败", uid)
    return sent


async def tick(now: datetime | None = None, quotes=None, post=None, fcm_post=None) -> int:
    """处理一轮，返回推出去的通知条数。now、quotes（async (代码列表) -> {代码: 报价}）、post、
    fcm_post 只给测试用。"""
    now = now or datetime.now(timezone.utc)
    if mobile_stream.ny_session(now.timestamp()) is not None:
        alerts, watchers, wanted = await asyncio.to_thread(_collect)
        if wanted:
            get = quotes or mobile_quotes.get_quotes
            got: dict = {}
            for i in range(0, len(wanted), mobile_quotes.MAX_TICKERS):
                got.update(await get(wanted[i:i + mobile_quotes.MAX_TICKERS]))
            await asyncio.to_thread(_evaluate, alerts, watchers, got, now)
    return await _flush(now, post or mobile_push._post, fcm_post)


async def run_forever(every: float) -> None:
    while True:
        try:
            await tick()
        except Exception:  # noqa: BLE001 —— 一轮出错不能让检查停下来
            log.exception("盘中提醒这一轮失败")
        await asyncio.sleep(every)


def start() -> asyncio.Task | None:
    """服务启动时调用；没开 MOBILE_ALERTS（或没开 MOBILE_PUSH）就不起。"""
    if not enabled():
        return None
    every = interval()
    log.info("盘中提醒已启动，每 %.0f 秒一轮（纽约时间工作日 4:00–20:00 取报价）", every)
    return asyncio.get_running_loop().create_task(run_forever(every))


async def stop(task: asyncio.Task | None) -> None:
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
