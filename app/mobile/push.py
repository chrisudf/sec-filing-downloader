# -*- coding: utf-8 -*-
"""手机推送：每分钟看一眼有没有新的扫描，按用户比出新发生的事，一份扫描一个用户只推一条。

默认不启动。MOBILE_PUSH=1 才在服务启动时起轮询（只支持单进程部署 —— 多个 worker 会各推一遍）。

每个用户记三样东西（mobile_store 的 push_* 表）：
  - cursor    处理到哪一份扫描。没变就什么都不做
  - snapshot  上一次尾盘扫描时每只票「按这个用户的价值区」的状态和位置
  - seen      报过的事的 id（申报、内部人、止损、日历）

新扫描来了以后报什么：
  状态类    跌破 20 日线（右侧止损）/ 状态变了 / 进入价值区 / 跌破价值区下沿。
            后三样是拿这次和 snapshot 比出来的，所以用户自己填的区间也能报「进入价值区」
            （动态页做不到这一点：它不存历史）。只在尾盘扫描比 —— 开盘那份的状态是盘中价算的
  申报类    近 7 天 8-K 里要紧的两档（urgent / important），没报过的
  内部人    有新报上来的买入（老的滚出 180 天窗口、修正申报都不算）
  日历类    财报 / 除息在 CALENDAR_DAYS 天内。默认关
（另有一个类别 zone_live 和价格提醒不归这里管：它们不等扫描，盘中取报价来比，见 mobile_alerts。）

第一次（用户刚登记设备、还没有 cursor）只记账不推：否则一开通知就把现状当新闻全推一遍。
用户关掉的类别照样记账，之后再打开不会补推旧事。
刚加进名单的票也是第一次先记账：状态、内部人买入、扫描那天以前交的申报都只记不推。
这次没取到行情的票（或者整只不在扫描里）沿用上一次的快照行，不当成「状态变成数据不足」。

一次扫描 scanner 写两遍：第一遍只有主名单是新的，用户自己加的票还是上一份的；几分钟后第二遍带着
extra_meta，才换成这次算的。第一遍只处理主名单，第二遍（游标多个 +extra）补上其余的；主名单在
第一遍已经记过账，第二遍比不出新东西，不会再推。

静音时段（用户自己设的一段本地时间，可以跨午夜）：这段时间里有事要推就先不处理这份扫描
—— 不发也不记账，每一轮重新看一眼，静音一结束照常发。中间又来了新扫描也没关系：
比的始终是「上一次记账」和「最新一份扫描」，攒下来的事合在一条里。没事可推的扫描照常记账。

发送走 Expo 推送服务（https://docs.expo.dev/push-notifications/sending-notifications/）。
推送内容（代码和事件标题）会经过 Expo 的服务器。安卓设备报了 Firebase 设备号、服务器
又配了 FCM 密钥时改走 Firebase 直发（见 mobile_fcm：小米这类会冻住后台 app 的系统上
Expo 的消息弹不出来），直发失败退回 Expo。

送达分两步确认。发送当下 Expo 回一张「收下了」的回执单（ticket），这只代表 Expo 收到；
真正交给苹果 / 谷歌的结果要过一阵才有，得拿回执单的 id 去查（receipt）。所以每轮结束后
再查一次发出去满 RECEIPT_DELAY 的那些：查出设备已失效的删掉，别的错记日志。Expo 只留
24 小时，过期没查到的就不查了。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from contextlib import suppress
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from app.core import tls
from app.mobile import fcm
from app.mobile import store
from app.mobile.context import (Ctx, Shared, feed_items, insider_count_key, insider_keys,
                                snapshot_row, state_focus)
from app.mobile.view import RIGHT_SIDE, ZONE_STATES, base_state
from app.services import ticker_card_service as tc

log = logging.getLogger("mobile_push")

EXPO_URL = "https://exp.host/--/api/v2/push/send"
RECEIPTS_URL = "https://exp.host/--/api/v2/push/getReceipts"
BATCH = 100                 # Expo 一次请求最多 100 条
RECEIPT_BATCH = 1000        # 查回执一次最多 1000 个 id
RECEIPT_DELAY = 15 * 60     # Expo 建议发出后约 15 分钟再查
RECEIPT_KEEP = 24 * 3600    # Expo 只保留 24 小时
CALENDAR_DAYS = 2           # 财报 / 除息提前这么多天提醒
DIGEST_LINES = 4            # 一条通知里最多列几件事
TIER_ORDER = {"urgent": 0, "important": 1, "headline": 2}
TOKEN_RE = re.compile(r"^Expo(nent)?PushToken\[[A-Za-z0-9_\-]{1,200}\]$")


def valid_token(token: str) -> bool:
    return bool(TOKEN_RE.match(token or ""))


# Firebase 设备号：一般一百多到两百字符，字母数字和 _ - :
FCM_RE = re.compile(r"^[A-Za-z0-9_\-:]{20,500}$")


def valid_fcm(token: str) -> bool:
    return bool(FCM_RE.match(token or ""))


# --------------------------------------------------------------------------
# 静音时段（纯函数）
# --------------------------------------------------------------------------

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def quiet_error(start: str, end: str, tz: str) -> str | None:
    """静音时段哪里不对；没问题返回 None。"""
    if not (_HHMM_RE.match(start or "") and _HHMM_RE.match(end or "")):
        return "时间要写成 HH:MM，比如 22:00"
    if start == end:
        return "开始和结束不能是同一个时间"
    try:
        ZoneInfo(tz)
    except Exception:  # noqa: BLE001 —— 不认识的名字、空串、带路径的名字，报法各不相同
        return "不认识这个时区"
    return None


def in_quiet(quiet: dict | None, now: datetime) -> bool:
    """now（带时区）落不落在静音时段里。含开始、不含结束；开始晚于结束就是跨午夜。"""
    if not quiet:
        return False
    try:
        local = now.astimezone(ZoneInfo(quiet["tz"])).time()
        start, end = time.fromisoformat(quiet["start"]), time.fromisoformat(quiet["end"])
    except Exception:  # noqa: BLE001 —— 库里的值坏了就当没设，不能因此一直不推
        return False
    if start < end:
        return start <= local < end
    return local >= start or local < end


def scan_key(scan: dict | None) -> str | None:
    if not scan or not scan.get("generated_et"):
        return None
    return f"{scan.get('mode')}:{scan['generated_et']}" + ("+extra" if "extra_meta" in scan else "")


def _held(scan: dict) -> set[str]:
    """第一遍写盘里还没算的票：不在主名单、只在 extra_results 里的。第二遍（有 extra_meta）是空的。"""
    if "extra_meta" in scan:
        return set()

    def symbols(key):
        return {r.get("symbol") for r in scan.get(key) or []}
    return symbols("extra_results") - symbols("results")


# 一次扫描就从区内 / 上方掉到下沿的一半以下：多半是拆股了而这边还不知道（没人取过它的报价）
FAR = 1.8
FAR_NOTE = "（离得很远，先核对是不是拆股）"

# seen 里的两种记号：这只票的申报 / 内部人买入已经记过一次现状。分开记：两样是分开查的，
# 查到了申报、没查成内部人的，下次查到的内部人买入里还是旧事
KNOWN = {"8k": "ticker:8k:", "insider": "ticker:insider:"}


def _known(st: dict, key: str) -> set[str]:
    marks = {e[len(KNOWN[key]):] for e in st["seen"] if e.startswith(KNOWN[key])}
    # 一个记号都没有 = 加这个记号（2026-12）之前就在用的人：快照里有的都算记过
    return marks or set(st["snapshot"])


# --------------------------------------------------------------------------
# 比出新发生的事（纯函数）
# --------------------------------------------------------------------------

def plan(ctx: Ctx, prefs: dict[str, bool], st: dict) -> dict | None:
    """这份扫描对这个用户要做什么。None = 这份已经处理过（或还没有扫描）。

    返回 {"cursor", "events", "snapshot", "seen", "forget"}：events 是要推的（已按偏好过滤、要紧的
    在前），snapshot 是要整份换上的新快照（开盘扫描为 None = 不动），seen 是要记成「报过」的 id，
    forget 是要从「报过」里删掉的 id（移出名单的票的记号）。"""
    key = scan_key(ctx.scan)
    if key is None or st["cursor"] == key:
        return None
    closing = ctx.scan.get("mode") == "close"
    baseline = st["cursor"] is None
    try:
        today = date.fromisoformat(ctx.scan["generated_et"][:10])
    except ValueError:
        return None
    label = tc.STATE_LABEL.get
    held, known_tickers = _held(ctx.scan), {k: _known(st, k) for k in KNOWN}

    events: list[dict] = []

    def checked(t: str, key: str) -> bool:
        """这次真查过吗。没查（null）、没查成（error）的不算记过现状：下一次查到时里面还是旧事。"""
        r = ctx.results.get(t)
        if r is None or t in held or (key in r and r[key] is None):
            return False
        return not (r.get(key) or {}).get("error")

    seen: set[str] = {mark + t for key, mark in KNOWN.items() for t in ctx.tickers
                      if t in known_tickers[key] or checked(t, key)}
    stopped: set[str] = set()

    def push(category, ticker, title, tier, focus):
        if not baseline and prefs.get(category):
            events.append({"category": category, "ticker": ticker, "title": title, "tier": tier,
                           "focus": focus})

    for i in feed_items(ctx):
        kind, known = i["kind"], i["id"] in st["seen"]
        if i["ticker"] in held:
            continue
        if kind == "stop":
            stopped.add(i["ticker"])
            seen.add(i["id"])
            if not known:
                push("state", i["ticker"], "收盘跌破 20 日线，右侧状态结束", "urgent",
                     i["focus"])
        elif kind == "filing":
            seen.add(i["id"])
            old = i["ticker"] not in known_tickers["8k"] and (i["date"] or "") < today.isoformat()
            if not known and not old and i["tier"] in ("urgent", "important"):
                push("filing", i["ticker"], i["title"], i["tier"], i["focus"])
        elif kind == "insider":
            keys = insider_keys(ctx, i["ticker"])
            seen.update(keys)
            # 一笔都没用新编号记过、但旧编号报过：升级后的第一轮，只记不推
            upgraded = (not any(k in st["seen"] for k in keys)
                        and insider_count_key(ctx, i["ticker"]) in st["seen"])
            if (not upgraded and i["ticker"] in known_tickers["insider"]
                    and any(k not in st["seen"] for k in keys)):
                push("insider", i["ticker"], i["title"], i["tier"], i["focus"])
        elif kind in ("earnings", "exdiv"):
            try:
                due = date.fromisoformat(i["date"] or "") <= today + timedelta(days=CALENDAR_DAYS)
            except ValueError:
                due = False
            if due:                     # 还没到提醒窗口的先不记，到了再报
                seen.add(i["id"])
                if not known:
                    push("calendar", i["ticker"], f"{i['title']} {i['date'][5:]}", "headline",
                         i["focus"])

    snapshot = None
    if closing:
        snapshot = {}
        for t in ctx.tickers:
            was = st["snapshot"].get(t)
            row = ctx.row(t) if t in ctx.results and t not in held else None
            now = snapshot_row(row) if row else None
            if now is None:             # 这次没有它的数：留着上一次的，下次还能接着比
                if was:
                    snapshot[t] = was
                continue
            snapshot[t] = now
            if not was:                 # 新加进名单的票：只记，不报
                continue
            if (row["zone"] or {}).get("split"):     # 价值区作废了：上一次的状态也去掉价值区标签再比
                was = {"state": base_state(was["state"]), "where": None}
            changed = bool(was["state"] and now["state"] and was["state"] != now["state"])
            if changed and t not in stopped:
                push("state", t, f"{label(was['state'], was['state'])} → "
                                 f"{label(now['state'], now['state'])}",
                     "important" if now["state"] in ZONE_STATES + RIGHT_SIDE else "headline",
                     state_focus(now["state"]))
            # 位置变化只在「上一次也有价值区」时才算：区间是刚填 / 刚改的不算行情变化
            if now["where"] == "below" and was["where"] in ("above", "in"):
                far = row["close"] * FAR <= row["zone"]["lo"]
                push("state", t, "跌破价值区下沿" + (FAR_NOTE if far else ""), "important", "zone")
            elif now["where"] == "in" and was["where"] == "above" and not changed:
                push("state", t, "进入价值区", "important", "zone")

    events.sort(key=lambda e: TIER_ORDER.get(e["tier"], 3))
    return {"cursor": key, "events": events, "snapshot": snapshot, "seen": seen,
            "forget": {mark + t for key, mark in KNOWN.items()
                       for t in known_tickers[key] if t not in ctx.tickers}}


def link(url: str, focus: str | None = None) -> dict:
    """通知的 data。focus 是打开个股页后滚到哪张卡片，没有就停在顶部。单独一个字段，别接在 url
    后面（/ticker/X?focus=…）：app 只认固定格式的地址，装着旧版的手机点了会完全没反应。"""
    return {"url": url, "focus": focus} if focus else {"url": url}


def digest(events: list[dict], scan: dict) -> dict:
    """多件事合成一条通知。一件事点进去是那只票（滚到说这件事的卡片），多件事点进去是动态页。"""
    focus = None
    if len(events) == 1:
        e = events[0]
        title, body, url = e["ticker"], e["title"], f"/ticker/{e['ticker']}"
        focus = e["focus"]
    else:
        mode = "尾盘" if scan.get("mode") == "close" else "开盘"
        title = f"{mode}扫描：{len(events)} 件新事"
        lines = [f"{e['ticker']} {e['title']}" for e in events[:DIGEST_LINES]]
        if len(events) > DIGEST_LINES:
            lines.append(f"…还有 {len(events) - DIGEST_LINES} 件")
        body, url = "\n".join(lines), "/feed"
    msg = {"title": title, "body": body, "data": link(url, focus),
           "sound": "default", "channelId": "default"}
    if any(e["tier"] == "urgent" for e in events):
        msg["priority"] = "high"
    return msg


# --------------------------------------------------------------------------
# 发送
# --------------------------------------------------------------------------

async def _post_json(url: str, payload) -> tuple[int, dict]:
    headers = {"accept": "application/json", "content-type": "application/json"}
    token = os.environ.get("EXPO_ACCESS_TOKEN", "").strip()
    if token:                            # 只有在 Expo 后台开了 enhanced push security 才需要
        headers["authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(timeout=15, verify=tls.context()) as client:
        r = await client.post(url, json=payload, headers=headers)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


async def _post(messages: list[dict]) -> tuple[int, dict]:
    return await _post_json(EXPO_URL, messages)


async def _post_receipts(ids: list[str]) -> tuple[int, dict]:
    return await _post_json(RECEIPTS_URL, {"ids": ids})


# 这几种是连接就没建起来，消息肯定没送出去；别的网络错误都可能是「收下了但没回话」
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
UNSURE_TRIES = 2            # 可能送到了的，加上第一次一共最多发这么多次
_unsure: dict[tuple, int] = {}      # 哪一份通知 -> 已经「可能送到」几次。只在内存里


def again(result: dict, key: tuple) -> bool:
    """这份通知下一轮要不要整份重发。没送到的一直重试；可能送到了的最多再发一次 ——
    推送服务回得慢时，不设上限就是每分钟给同一台手机发一遍。"""
    if result["retry"]:
        return True
    if result.get("unsure"):
        n = _unsure.pop(key, 0) + 1
        if n < UNSURE_TRIES:
            if len(_unsure) >= 1000:        # 有的份后来没再来（用户删了设备）：别一直攒着
                _unsure.clear()
            _unsure[key] = n
            return True
        return False
    _unsure.pop(key, None)
    return False


async def send(messages: list[dict], post=_post) -> dict:
    """发一批。返回 {"retry": 整批稍后重试吗, "unsure": 可能已经送到了吗, "dead": [失效的 token],
    "errors": [说明], "tickets": [(回执 id, token)]}。

    retry 只在「这次根本没送到 Expo」时为 True（网络不通 / 429 / 5xx）；Expo 明确拒绝的
    （别的 4xx）和单条失败不重试 —— 重试只会再失败一遍。请求发出去了、没等到回应的（读超时、
    连接中途断开）标成 unsure：Expo 可能已经收下，要不要再发由 again() 定。"""
    out = {"retry": False, "unsure": False, "dead": [], "errors": [], "tickets": []}
    for start in range(0, len(messages), BATCH):
        chunk = messages[start:start + BATCH]
        try:
            status, body = await post(chunk)
        except NOT_SENT as e:
            out["retry"] = True
            out["errors"].append(f"连不上推送服务: {type(e).__name__}")
            continue
        except (httpx.HTTPError, OSError) as e:
            out["unsure"] = True
            out["errors"].append(f"推送服务没回应，可能已经收下: {type(e).__name__}")
            continue
        if status == 429 or status >= 500:
            out["retry"] = True
            out["errors"].append(f"推送服务暂时不可用 ({status})")
            continue
        if status != 200:
            codes = ", ".join(str(e.get("code")) for e in body.get("errors", [])) or "无说明"
            out["errors"].append(f"推送服务拒绝了请求 ({status}: {codes})")
            continue
        tickets = body.get("data")
        if not isinstance(tickets, list):
            tickets = [tickets] if isinstance(tickets, dict) else []
        for msg, ticket in zip(chunk, tickets):      # 回执和消息同序
            if ticket.get("status") == "ok":
                if ticket.get("id"):
                    out["tickets"].append((ticket["id"], msg["to"]))
                continue
            code = (ticket.get("details") or {}).get("error")
            if code == "DeviceNotRegistered":
                out["dead"].append(msg["to"])
            else:
                out["errors"].append(f"{code or '未知错误'}: {ticket.get('message')}")
    return out


# --------------------------------------------------------------------------
# 轮询
# --------------------------------------------------------------------------

def _prepare(user: dict, shared: Shared, now: datetime) -> tuple[dict | None, dict | None, list[dict]]:
    """返回 (记账计划, 要发的通知, 这个用户的设备)。没事可发时后两样是 None / []。"""
    ctx = Ctx(user, shared)
    p = plan(ctx, store.get_prefs(user["id"]), store.get_push_state(user["id"]))
    if p is None or not p["events"]:
        return p, None, []
    if in_quiet(store.get_quiet(user["id"]), now):
        return None, None, []           # 静音中：这份先不处理，下一轮再看
    return p, digest(p["events"], shared.scan), store.get_devices(user["id"])


async def deliver(msg: dict, devices: list[dict], post=_post, fcm_post=None) -> dict:
    """一条通知发给一个用户的所有设备。能直发的安卓先走 Firebase，其余（包括直发失败的）
    走 Expo。返回 Expo 的 send() 结果，外加 "direct"（已经直发成功的设备行的 Expo token）。

    同一个 Firebase 设备号可能挂在几行上（Expo token 换过、重复登记），只发一次，
    这几行都算直发成功，免得同一台手机收两条。"""
    groups: dict[str, list[dict]] = {}
    if fcm.configured():
        for d in devices:
            if d["platform"] == "android" and d.get("fcm"):
                groups.setdefault(d["fcm"], []).append(d)
    r = await fcm.send([(f, msg) for f in groups], post=fcm_post)
    for f in r["dead"]:
        await asyncio.to_thread(store.clear_fcm, f)
    for err in r["errors"]:
        log.warning("Firebase 直发: %s", err)
    done = {d["token"] for f in r["ok"] for d in groups[f]}
    # 直发没成的退回 Expo（设备号失效的也退：可能只是换了号，Expo 那边还认）。同一台手机挂了
    # 几行的，只经最新登记的那行退（get_devices 按 updated 升序），不然一台手机收几条
    stale = {d["token"] for f, rows in groups.items() if f not in r["ok"] for d in rows[:-1]}
    rest = [d for d in devices if d["token"] not in done and d["token"] not in stale]
    out = await send([{"to": d["token"], **msg} for d in rest], post) if rest else \
        {"retry": False, "unsure": False, "dead": [], "errors": [], "tickets": []}
    out["direct"] = sorted(done)
    return out


# 用户 id -> (这份计划的 cursor, 已经直发成功的 (Expo token, Firebase 设备号))。Expo 那边临时失败、
# 整份下一轮重来时，已经直发收到的安卓不再发一次。连设备号一起记：中间重新登记换了号的，算新的照发。
# 只在内存里：进程重启最多重复一条，不值得落库。
_direct_sent: dict[int, tuple[str, set[tuple[str, str | None]]]] = {}


def _reg(d: dict) -> tuple[str, str | None]:
    return d["token"], d.get("fcm")


def _commit(user: dict, p: dict) -> None:
    store.save_push_state(user["id"], cursor=p["cursor"], snapshot=p["snapshot"], seen=p["seen"],
                          forget=p["forget"])


async def tick(post=_post, now: datetime | None = None, fcm_post=None) -> int:
    """处理一轮，返回这一轮推出去的通知条数（一台设备算一条）。now、fcm_post 只给测试用。"""
    now = now or datetime.now(timezone.utc)
    shared = await asyncio.to_thread(Shared)
    if scan_key(shared.scan) is None:
        return 0
    sent = 0
    for user in await asyncio.to_thread(store.users_with_devices):
        try:
            p, msg, devices = await asyncio.to_thread(_prepare, user, shared, now)
            if p is None:
                continue
            if msg and devices:
                prev = _direct_sent.get(user["id"])
                already = prev[1] if prev and prev[0] == p["cursor"] else set()
                todo = [d for d in devices if _reg(d) not in already]
                result = await deliver(msg, todo, post, fcm_post)
                for token in result["dead"]:
                    await asyncio.to_thread(store.remove_device, token)
                for err in result["errors"]:
                    log.warning("推送给 %s: %s", user["name"], err)
                if result["tickets"]:
                    await asyncio.to_thread(store.add_tickets, result["tickets"], now.timestamp())
                if again(result, ("scan", user["id"], p["cursor"])):
                    # 不记账，下一轮整份重来；已经直发到的记下，下一轮跳过
                    done = set(result["direct"])
                    _direct_sent[user["id"]] = (p["cursor"],
                                                already | {_reg(d) for d in todo if d["token"] in done})
                    continue
                sent += len(devices) - len(result["dead"])
            await asyncio.to_thread(_commit, user, p)
            _direct_sent.pop(user["id"], None)
        except Exception:  # noqa: BLE001 —— 一个用户出错不能拖住别的用户
            log.exception("推送轮询处理用户 %s 失败", user["name"])
    return sent


async def check_receipts(post=_post_receipts, now: datetime | None = None) -> dict:
    """查发出去满 RECEIPT_DELAY 的通知的回执。返回 {"checked", "ok", "dead": [token], "errors": [说明]}。

    回执里没有的 id 是 Expo 还没出结果，留着下轮再查；发出去超过 RECEIPT_KEEP 的不再查。
    请求本身失败（网络、429、5xx）这一轮什么都不动。"""
    now = now or datetime.now(timezone.utc)
    ts = now.timestamp()
    out = {"checked": 0, "ok": 0, "dead": [], "errors": []}
    due = await asyncio.to_thread(store.due_tickets, ts - RECEIPT_DELAY, RECEIPT_BATCH)
    if due:
        try:
            status, body = await post(list(due))
        except (httpx.HTTPError, OSError) as e:
            out["errors"].append(f"连不上推送服务: {type(e).__name__}")
            return out
        if status != 200 or not isinstance(body.get("data"), dict):
            out["errors"].append(f"查回执失败 ({status})")
            return out
        done = []
        for tid, receipt in body["data"].items():
            if tid not in due:
                continue
            done.append(tid)
            out["checked"] += 1
            if receipt.get("status") == "ok":
                out["ok"] += 1
                continue
            code = (receipt.get("details") or {}).get("error")
            if code == "DeviceNotRegistered":
                out["dead"].append(due[tid])
            else:
                out["errors"].append(f"{code or '未知错误'}: {receipt.get('message')}")
        for token in out["dead"]:
            await asyncio.to_thread(store.remove_device, token)
        await asyncio.to_thread(store.drop_tickets, done)
    await asyncio.to_thread(lambda: store.drop_tickets([], older_than=ts - RECEIPT_KEEP))
    return out


async def run_forever(interval: float) -> None:
    while True:
        try:
            await tick()
        except Exception:  # noqa: BLE001 —— 轮询不能因为一轮出错就停
            log.exception("推送轮询这一轮失败")
        try:
            receipts = await check_receipts()
            for err in receipts["errors"]:
                log.warning("推送回执: %s", err)
        except Exception:  # noqa: BLE001
            log.exception("查推送回执失败")
        await asyncio.sleep(interval)


def enabled() -> bool:
    return os.environ.get("MOBILE_PUSH", "").strip().lower() in ("1", "true", "yes")


def start() -> asyncio.Task | None:
    """服务启动时调用；没开 MOBILE_PUSH 就不起。"""
    if not enabled():
        return None
    try:
        interval = max(10.0, float(os.environ.get("MOBILE_PUSH_INTERVAL", "60")))
    except ValueError:
        interval = 60.0
    log.info("推送轮询已启动，每 %.0f 秒一轮", interval)
    return asyncio.get_running_loop().create_task(run_forever(interval))


async def stop(task: asyncio.Task | None) -> None:
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
