# -*- coding: utf-8 -*-
"""SEC XBRL 分部营收提取：解析各期申报的 XBRL instance 文件。

companyfacts/frames 这类免费 JSON API 会剥掉全部维度数据，分部营收只存在于
每份申报的 instance（现代申报为 EDGAR 提取的 *_htm.xml）里，必须按申报解析。

用法: python fetch_segments.py TICKER OUT.json EMAIL [YEARS]
也可作为模块导入: from valuation.fetch_segments import build_segments

口径要点（每条都对应真实公司踩过的坑）：
- revenue concept 因公司而异，且 ASC 606 分拆表和 ASC 280 分部表常标在
  不同 concept 下（DE/BA/UNH）——concept 按轴独立选，不能全局取一个
- 同成员可能同时有裸维度和 ConsolidationItems=OperatingSegments 限定两个
  事实且数值不同（MO 的 AllOtherSegments），裸维度是外部口径，优先取
- 同一轴上父子层级混标（AAPL 的 ProductMember 与 iPhone/Mac 并存）会导致
  重复计数。合计行、「其中」项、第二套切法都要在多期里反复成立才剔除；只看一期
  「删掉谁刚好凑得上总额」会误删真业务（HOOD 的期权收入）
- 同一期被多份申报覆盖（10-K 含比较期），整期按 filed 最新的申报取
- Q4 = 年度 - 前三季 按成员推导，四个数必须出自同一套分组：公司调整分部后
  （MSFT 2024-08）下一年会按新分组重报前三季，年度却还是旧的，合计照样对得上
- 季度不一定是 13 周（COST 第四季 16–17 周），长短判断统一用 xbrl_basis.is_quarter
- filings.recent 只保证最近 1000 份或 1 年（GS/JPM 恰好 1 年），
  窗口不够时要继续翻 filings.files 分页
- 每份申报解析结果不可变，按 accession 落盘缓存（原子写入，损坏自愈）
"""
import io
import json
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import httpx

try:
    from valuation import sec_rate
    from valuation.xbrl_basis import is_quarter
except ImportError:      # 直接跑脚本时没有包路径
    import sec_rate
    from xbrl_basis import is_quarter

XBRLI = "http://www.xbrl.org/2003/instance"
XBRLDI = "http://xbrl.org/2006/xbrldi"

REVENUE_LOCALNAMES = [
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "Revenues",
    # 银行（GS/JPM/SOFI）与公用事业把分部营收标在行业口径下
    "RevenuesNetOfInterestExpense",
    "RegulatedAndUnregulatedOperatingRevenue",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
]
# 合并总额参照的优先序：RevenuesNetOfInterestExpense 一旦出现即为损益表
# 第一行（银行的 Total net revenue），必须先于 ASC 606 附注口径
TOPLINE_PRIORITY = (["RevenuesNetOfInterestExpense"]
                    + [ln for ln in REVENUE_LOCALNAMES
                       if ln != "RevenuesNetOfInterestExpense"])
# 轴按 local name 匹配：属性值里的前缀（srt:/us-gaap:）是申报方自选文本
TARGET_AXES = {
    "ProductOrServiceAxis": "product",
    "StatementBusinessSegmentsAxis": "segment",
    "StatementGeographicalAxis": "geo",
}

REQUEST_GAP = sec_rate.GAP
MAX_FILINGS = 48            # 防误选超大范围
MAX_INSTANCE_BYTES = 30_000_000
PARSE_VER = 9               # 解析逻辑变更时递增，旧缓存自动失效
# 集中度披露：带 1 的才是现行 us-gaap concept（无后缀版已弃用、返回零条）
CONC_TAGS = {"ConcentrationRiskPercentage1", "ConcentrationRiskPercentage"}
# 只为这批 concept 记 transform 丢弃数：计数要喂零期护栏与前端告警，
# 混进申报里无关的数值事实会把"本来就没披露分部营收"的公司报成解析故障
_COUNTED_CONCEPTS = set(REVENUE_LOCALNAMES) | CONC_TAGS
CACHE_DIR = Path(__file__).resolve().parent.parent / "jobs" / "segments_cache"


class SegmentsError(ValueError):
    """取数失败，信息可直接展示给用户。transient=True 表示上游瞬态错误
    （限速/维护），调用方应映射为 5xx 而不是「没有数据」。retry=True 表示只是这一份
    没下全，过会儿再取就可能好（结果只该短暂缓存）。"""

    def __init__(self, msg: str, transient: bool = False, retry: bool = False):
        self.transient = transient
        self.retry = retry
        super().__init__(msg)


def _headers(email: str) -> dict:
    return {"User-Agent": f"sec-filing-downloader segments ({email})",
            "Accept-Encoding": "gzip"}


def _get(client: httpx.Client, url: str) -> httpx.Response:
    for attempt in (0, 1):
        sec_rate.wait(REQUEST_GAP)
        r = client.get(url)
        if r.status_code == 200:
            return r
        if r.status_code in (403, 429, 500, 502, 503) and attempt == 0:
            time.sleep(1.5)  # 瞬态限速/维护，退避一次再试
            continue
        break
    transient = r.status_code in (403, 429, 500, 502, 503)
    raise SegmentsError(
        f"SEC 接口返回 {r.status_code}: {url.rsplit('/', 1)[-1]}", transient)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1]


def _iso(text: str) -> str:
    """XBRL 期间允许 dateUnion（date 或 dateTime），只取日期部分。"""
    return text.strip()[:10]


def _instance_names(names: list) -> list:
    """从文件名列表里挑 XBRL instance：现代申报为 EDGAR 提取件 *_htm.xml，
    2019 年前的申报没有提取件，退回原始 instance（排除 linkbase 四件套）。"""
    cands = [n for n in names if n.endswith("_htm.xml")]
    if not cands:
        cands = [n for n in names
                 if re.search(r"-\d{8}\.xml$", n)
                 and not re.search(r"(_cal|_def|_lab|_pre)\.xml$", n)]
    return cands


def _fetch_instance(client: httpx.Client, cik: int, acc: str) -> bytes | None:
    """定位并下载申报的 XBRL instance；超过 MAX_INSTANCE_BYTES 返回 None。

    EDGAR 正在滚动把已披露申报的目录收缩成四个文件（index 两件 + 母版
    txt + -xbrl.zip）：刚披露的申报和被迁移的老申报都取不到单独的
    *_htm.xml（NVDA 2026-08-26 / 2024-11-20、AVGO 2026-06 实测），
    instance 只存在于 -xbrl.zip 里——必须解包兜底，否则分部卡
    恰好在财报日当天必挂。"""
    acc_nodash = acc.replace("-", "")
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}"
    idx = _get(client, f"{base}/index.json").json()
    names = [it["name"] for it in idx["directory"]["item"]]
    cands = _instance_names(names)
    if cands:
        content = _get(client, f"{base}/{sorted(cands)[0]}").content
        return None if len(content) > MAX_INSTANCE_BYTES else content
    zips = [n for n in names if n.endswith("-xbrl.zip")]
    if zips:
        blob = _get(client, f"{base}/{sorted(zips)[0]}").content
        try:
            with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                pick = None
                inner = _instance_names(zf.namelist())
                if inner:  # 2019 年前的原始 instance .xml 直接在包里
                    pick = sorted(inner)[0]
                else:
                    # 现代申报的原始包里没有提取件（*_htm.xml 是 EDGAR
                    # 播发时生成的，目录收缩后不复存在）：XBRL 以 iXBRL
                    # 内嵌在主文档里。主文档命名 <ticker>-YYYYMMDD.htm，
                    # 匹配不到再退回包里最大的 .htm
                    htms = [n for n in zf.namelist()
                            if n.lower().endswith(".htm")]
                    prim = [n for n in htms if re.search(r"-\d{8}\.htm$", n)]
                    if prim:
                        pick = sorted(prim)[0]
                    elif htms:
                        pick = max(htms, key=lambda n: zf.getinfo(n).file_size)
                if pick is not None:
                    # 解压前按声明尺寸挡 zip 炸弹，与直取路径同一上限
                    if zf.getinfo(pick).file_size > MAX_INSTANCE_BYTES:
                        return None
                    return zf.read(pick)
        except (zipfile.BadZipFile, zlib.error) as e:
            # 成员数据损坏走 zlib.error 而非 BadZipFile：不归一会以未处理
            # 异常逃出结构性跳过路径，整个请求变 500
            raise SegmentsError(f"申报 {acc} 的 -xbrl.zip 损坏（{e}）") from None
    raise SegmentsError(f"申报 {acc} 里找不到 XBRL instance")


_IX_NS = ("http://www.xbrl.org/2013/inlineXBRL",
          "http://www.xbrl.org/2008/inlineXBRL")
_XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"

# iXBRL transform 白名单：同一语义在五代注册表（TR1-TR5）里名字不同，
# EDGAR 五个注册表全收——NVDA 2019-2020 的申报用 TR1-3 无连字符旧名，
# 只认 TR4 连字符名会让整份申报解析出零期并被永久缓存成空结果（且无
# skip 记录，全军覆没守卫也不触发）。
# comma-decimal 族（欧陆逗号小数：numcommadecimal/num-comma-decimal 等）
# 语义相反，逗号剥离会把 1.234,5 读成 12345——不实现正确解析就不进白名单，
# 走 dropped 计数上浮，绝不静默吞。
_IX_FMT_ZERO = {
    "fixed-zero",   # TR4/TR5
    "zerodash",     # TR2/TR3
    "numdash",      # TR1
}
_IX_FMT_DOT_DECIMAL = {
    "num-dot-decimal",  # TR4/TR5（逗号/空格/nbsp 千分位 + 点小数）
    "numdotdecimal",    # TR2/TR3
    "numcommadot",      # TR1：逗号千分位 + 点小数
    "numspacedot",      # TR1：空格千分位 + 点小数
}


def _ix_number(el, dropped: dict | None = None) -> float | None:
    """ix:nonFraction -> 数值。format 按白名单族清洗（千分位剥离 + 点小数），
    scale 缩放（NVDA 营收 '96,221'×10⁶、集中度 '22'×10⁻²），sign 取负。
    未识别的 transform 返回 None 并按名计入 dropped——注册表还在演进，
    静默丢弃会把「解析器过时」伪装成「公司没披露」。"""
    if el.get(_XSI_NIL) == "true":
        return None
    fmt = (el.get("format") or "").rsplit(":", 1)[-1]
    txt = "".join(el.itertext()).strip()
    if fmt in _IX_FMT_ZERO or txt in ("", "—", "–", "-"):
        val = 0.0
    elif fmt in _IX_FMT_DOT_DECIMAL:
        try:
            val = float(txt.replace(",", "").replace("\xa0", "").replace(" ", ""))
        except ValueError:
            return None
    elif fmt == "":
        # 无 format = 字面值：不剥空格（"1 2"→12 是静默错数），只容忍
        # 千分位逗号/nbsp（与旧行为一致）
        try:
            val = float(txt.replace(",", "").replace("\xa0", ""))
        except ValueError:
            return None
    else:
        if dropped is not None:
            dropped[fmt] = dropped.get(fmt, 0) + 1
        return None
    try:
        val *= 10.0 ** int(el.get("scale") or 0)
    except ValueError:
        return None
    return -val if el.get("sign") == "-" else val


def _fact_items(root, dropped: dict | None = None, count_concepts=None):
    """统一两种载体的数值事实遍历，产出 (concept 局部名, contextRef, 值)。

    普通 instance：概念是顶层元素标签，值在 text；
    iXBRL（XHTML 内嵌，收缩目录申报的唯一形态）：事实是 ix:nonFraction，
    概念在 @name，值要按 format/scale/sign 还原。同一事实在 iXBRL 里
    常重复出现（封面+附注），调用方按 contextRef 覆盖去重。
    dropped：未识别 transform 的丢弃计数（见 _ix_number）。
    count_concepts：只为这批 concept 计数（None=全部）。计数会喂零期护栏与
    前端告警——把申报里每个无关数值事实都算进来，会让"公司本来就没披露分部
    营收"变成一句"解析器故障"（PR #16 评审）。"""
    if _local(root.tag) == "html":
        for ns in _IX_NS:
            for el in root.iter(f"{{{ns}}}nonFraction"):
                cref = el.get("contextRef")
                if cref is None:
                    continue
                ln = _local(el.get("name", ""))
                counted = (dropped if count_concepts is None
                           or ln in count_concepts else None)
                val = _ix_number(el, counted)
                if val is not None:
                    yield ln, cref, val
        return
    for el in root.iter():
        cref = el.get("contextRef")
        if cref is None or not el.text or not el.text.strip():
            continue
        try:
            yield _local(el.tag), cref, float(el.text.strip())
        except ValueError:
            continue


RPO_TAG = "RevenueRemainingPerformanceObligation"
RPO_START = RPO_TAG + "ExpectedTimingOfSatisfactionStartDateAxis"
CONTRACT_TAGS = {RPO_TAG: "rpo", "ContractWithCustomerLiability": "liab"}


def _duration_months(text: str) -> int | None:
    """XBRL 时长 -> 月数：P5Y -> 60，P6Y1M6D -> 73，P12M -> 12。"""
    m = re.fullmatch(r"P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)D)?", (text or "").strip())
    return int(m[1] or 0) * 12 + int(m[2] or 0) + int(m[3] or 0) // 30 if m and any(m.groups()) else None


def _contract_facts(root) -> list[dict]:
    """在手订单（RPO）和预收款的带维度时点事实；companyfacts 会剥掉它们。

    months：同一个起始日下披露过的最长确认期。「未来 12 个月那一块」（PANW）和
    「全部订单」（AMZN）标法一样，只差这个时长，认不认作总额由使用方判断。"""
    ctx = {}
    for c in root.iter(f"{{{XBRLI}}}context"):
        inst = c.find(f"{{{XBRLI}}}period/{{{XBRLI}}}instant")
        if inst is None:
            continue
        dims = {_local(m.get("dimension", "")): _local((m.text or "").strip())
                for m in c.iter(f"{{{XBRLDI}}}explicitMember")}
        for m in c.iter(f"{{{XBRLDI}}}typedMember"):
            dims[_local(m.get("dimension", ""))] = _local("".join(m.itertext()).strip())
        ctx[c.get("id")] = (_iso(inst.text or ""), dims)
    months: dict = {}
    for el in root.iter():
        if not isinstance(el.tag, str) or not _local(el.tag).startswith(
                RPO_TAG + "ExpectedTimingOfSatisfactionPeriod"):
            continue
        end, dims = ctx.get(el.get("contextRef"), (None, {}))
        n = _duration_months(el.text)
        if n is not None and set(dims) <= {RPO_START, "RangeAxis"}:
            k = (end, dims.get(RPO_START))
            months[k] = max(n, months.get(k, 0))
    out = {}
    for ln, cref, val in _fact_items(root):
        if ln in CONTRACT_TAGS and cref in ctx and ctx[cref][1]:
            end, dims = ctx[cref]
            out[(ln, cref)] = {"kind": CONTRACT_TAGS[ln], "end": end, "value": val, "dims": dims,
                               "months": months.get((end, dims.get(RPO_START)))}
    return list(out.values())


def _parse_instance(xml_bytes: bytes) -> dict:
    """单份 instance（普通 XBRL 或 iXBRL XHTML）-> {"periods":
    {(start,end): {"total": v|None, "axes": {axis_key: {member: value}}}},
    "concentration": [...], "dropped_transforms": {fmt: 次数}}，
    只收季度/年度跨度的营收事实。"""
    root = ET.fromstring(xml_bytes)
    dropped: dict = {}  # 未识别 iXBRL transform 的丢弃计数，随结果上浮

    contexts = {}
    for ctx in root.iter(f"{{{XBRLI}}}context"):
        period = ctx.find(f"{{{XBRLI}}}period")
        if period is None:
            continue
        s = period.find(f"{{{XBRLI}}}startDate")
        e = period.find(f"{{{XBRLI}}}endDate")
        if s is None or e is None:
            continue
        dims = {}
        typed = False
        for m in ctx.iter(f"{{{XBRLDI}}}explicitMember"):
            dims[_local(m.get("dimension", ""))] = _local(m.text or "")
        for _ in ctx.iter(f"{{{XBRLDI}}}typedMember"):
            typed = True
        try:
            start, end = _iso(s.text), _iso(e.text)
            days = (date.fromisoformat(end) - date.fromisoformat(start)).days
        except (ValueError, TypeError):
            continue
        # 全部期间上下文都留着：营收事实在用的时候按季度/年度跨度过滤，
        # 集中度事实（10-Q 里常见半年/9个月跨度）不受限
        contexts[ctx.get("id")] = {"start": start, "end": end, "days": days,
                                   "dims": dims, "typed": typed}

    facts = {ln: {} for ln in REVENUE_LOCALNAMES}
    # (concept, contextRef) -> value：iXBRL 同一事实常重复出现（封面+附注），
    # 按键覆盖去重；两个集中度 concept 同 context 并存时互不挤占
    conc_facts: dict = {}
    for ln, cref, val in _fact_items(root, dropped, _COUNTED_CONCEPTS):
        if cref not in contexts:
            continue
        if ln in facts:
            facts[ln][cref] = val
        elif ln in CONC_TAGS:
            conc_facts[(ln, cref)] = val

    def span_ok(c: dict) -> bool:
        return is_quarter(c["start"], c["end"]) or 340 <= c["days"] <= 380

    def axis_facts(ln: str, axis: str):
        """concept 在某轴上通过维度白名单的事实：{(start,end,member): (val, bare)}"""
        out = {}
        for cref, val in facts[ln].items():
            c = contexts[cref]
            if c["typed"] or axis not in c["dims"] or not span_ok(c):
                continue
            extra = {d: m for d, m in c["dims"].items() if d != axis}
            if extra and extra != {"ConsolidationItemsAxis": "OperatingSegmentsMember"}:
                continue
            key = (c["start"], c["end"], c["dims"][axis])
            bare = not extra
            # 同成员的裸维度事实是外部口径，优先于 OperatingSegments 限定值
            # （MO 的 AllOtherSegments 两者差 10 亿）；同 shape 重复时后者覆盖
            if key not in out or (bare and not out[key][1]):
                out[key] = (val, bare)
            elif bare == out[key][1]:
                out[key] = (val, bare)
        return {k: v for k, (v, _) in out.items()}

    def axis_facts_matrix(ln: str, axis: str):
        """产品/地区 × 经营分部 的矩阵事实按成员跨分部求和。SOFI 2023 起
        产品分拆只有双维度矩阵、不再标产品单维合计——仅在该 concept 的
        单维事实为空时启用，避免与合计双计。"""
        sums: dict = {}
        for cref, val in facts[ln].items():
            c = contexts[cref]
            if c["typed"] or axis not in c["dims"] or not span_ok(c):
                continue
            extra = {d: m for d, m in c["dims"].items()
                     if d not in (axis, "StatementBusinessSegmentsAxis")}
            if "StatementBusinessSegmentsAxis" not in c["dims"]:
                continue
            if extra and extra != {"ConsolidationItemsAxis": "OperatingSegmentsMember"}:
                continue
            key = (c["start"], c["end"], c["dims"][axis])
            sums[key] = sums.get(key, 0) + val
        return sums

    # 合并总额：按主线口径优先序跨 concept 取无维度事实（银行的
    # Total net revenue 必须压过 ASC 606 附注口径；GOOG 的总额和分部
    # 也不在同一 concept 下）
    ref_totals: dict = {}
    for ln in TOPLINE_PRIORITY:
        for cref, val in facts[ln].items():
            c = contexts[cref]
            if c["typed"] or c["dims"] or not span_ok(c):
                continue
            ref_totals.setdefault((c["start"], c["end"]), val)

    periods: dict = {}
    # concept 按轴独立选，且不能「第一个有事实的就用」：SOFI 的分部轴上
    # ASC 606 附注（子集，缺 Lending）和 ASC 280 分部表并存——按「成员和
    # 贴近合并总额」的对账质量挑 concept，平手按候选顺序
    for axis, axis_key in TARGET_AXES.items():
        cands = []
        for ln in REVENUE_LOCALNAMES:
            rows = axis_facts(ln, axis)
            if not rows and axis != "StatementBusinessSegmentsAxis":
                rows = axis_facts_matrix(ln, axis)
            if rows:
                cands.append((ln, rows))
        if not cands:
            continue
        best = None
        for order, (ln, rows) in enumerate(cands):
            sums: dict = {}
            for (s, e, _m), v in rows.items():
                sums[(s, e)] = sums.get((s, e), 0) + v
            diffs = [abs(msum - ref_totals[k]) / abs(ref_totals[k])
                     for k, msum in sums.items()
                     if k in ref_totals and ref_totals[k]]
            score = sorted(diffs)[len(diffs) // 2] if diffs else float("inf")
            if best is None or score < best[0] - 1e-9:
                best = (score, order, rows)
        rows = best[2]
        for (s, e, member), val in rows.items():
            slot = periods.setdefault((s, e), {"total": None, "axes": {}})
            slot["axes"].setdefault(axis_key, {})[member] = val

    for key, slot in periods.items():
        slot["total"] = ref_totals.get(key)

    # 集中度披露：ConcentrationRiskPercentage1 + 全部维度原样带出，
    # 分类（类型/基准/交易对手）留给服务端——基准轴必须保留，
    # 「占应收款 46%」标成「占营收 46%」是对标站踩过的错
    concentration = []
    for (_ln, cref), val in conc_facts.items():
        c = contexts[cref]
        if c["typed"]:
            continue
        concentration.append({"start": c["start"], "end": c["end"],
                              "days": c["days"], "value": val,
                              "dims": dict(c["dims"])})
    return {"periods": periods, "concentration": concentration,
            "contract": _contract_facts(root),
            "dropped_transforms": dropped}


def _parse_filing_cached(client: httpx.Client, cik: int, acc: str) -> dict:
    """按 accession 落盘缓存：申报内容不可变，解析一次终身复用。
    原子写入（tmp+replace），读到损坏文件就删掉重解析。

    太大读不了的（ETR 的 10-K 有 58 MB，容器只有 512 MB 内存）落一个带原因的标记，免得每次
    重下；下载不完整、解析不了的不落盘。两种都要报出来：存成空结果会像公司没披露。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache = CACHE_DIR / f"{cik}_{acc.replace('-', '')}_v{PARSE_VER}.json"
    out = None
    if cache.exists():
        try:
            out = json.loads(cache.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            cache.unlink(missing_ok=True)
    if out is not None:
        if out.get("skip"):
            raise SegmentsError(out["skip"])
        return out
    content = _fetch_instance(client, cik, acc)
    if content is None:
        out = {"skip": f"XBRL 文件超过 {MAX_INSTANCE_BYTES // 1_000_000} MB，没有读"}
    else:
        try:
            parsed = _parse_instance(content)
        except ET.ParseError as e:
            raise SegmentsError("XBRL 文件不完整，读不了", retry=True) from e
        out = {"periods": {f"{s}|{e}": v for (s, e), v in parsed["periods"].items()},
               "concentration": parsed.get("concentration", []),
               "contract": parsed.get("contract", []),
               "dropped_transforms": parsed.get("dropped_transforms") or {}}
    fd, tmp = tempfile.mkstemp(dir=CACHE_DIR, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(out, ensure_ascii=False))
    try:
        os.replace(tmp, cache)
    except FileNotFoundError:
        pass  # 并发清扫删了 tmp：数据已在手，丢一次落盘无害
    if out.get("skip"):
        raise SegmentsError(out["skip"])
    return out


def _tol(total: float) -> float:
    return max(abs(total) * 0.005, 2e6)


GENERIC_RE = re.compile(r"^(Products?|Services?|ServiceOther|ProductsAndServices.*)(Member)?$")
MAX_CHILDREN = 7          # 一个合计行最多由几个子项加成
MAX_REPEATED = 3          # 「其中」项和另一套切法，最多一起去掉几个
MAX_STEPS = 300_000       # 一根轴上找加总关系最多走几步（约 0.3 秒）；几十个产品的药企会超，超了就不再找


def _rounding(values) -> float:
    """申报的数取整到千还是百万（看共同的末位零），几个数相加的误差就是这个量级。"""
    vals = [abs(v) for v in values if v]
    return next((u for u in (1e6, 1e5, 1e3) if vals and all(v % u == 0 for v in vals)), 1.0)


def _subsets(target: float, items: list, tol: float, lo: int, hi: int, budget: list):
    """items [(名, 正数)] 里 lo–hi 个相加等于 target 的组合，逐个给出。budget[0] 是还能走几步。"""
    items = sorted((x for x in items if 0 < x[1] <= target + tol), key=lambda x: -x[1])
    upto = [0.0]                    # 前 i 项之和；从大到小排，紧接着的几项就是剩下里最大的
    for _, v in items:
        upto.append(upto[-1] + v)

    def walk(i, left, picked):
        budget[0] -= 1
        if len(picked) >= lo and abs(left) <= tol:
            yield tuple(picked)
        most = upto[min(len(items), i + hi - len(picked))] - upto[i]
        if budget[0] <= 0 or i >= len(items) or len(picked) >= hi or left < -tol or most < left - tol:
            return
        name, v = items[i]
        if v <= left + tol:
            yield from walk(i + 1, left - v, picked + [name])
        yield from walk(i + 1, left, picked)
    return walk(0, target, [])


def _held(n: int, ok: int) -> bool:
    """一条加总关系在 n 期里能验、ok 期成立，算不算真的：至少两期，而且八成以上的期都成立。"""
    return ok >= 2 and ok >= 0.8 * n


def _find_parents(periods: list[dict], budget: list) -> dict:
    """{合计行: [子项组, …]}：一个成员在多期里都正好等于另外几个成员之和，它就是合计行
    （HOOD 的交易收入 = 期权 + 加密 + 股票 + 事件合约 + 其他；GOOG 的广告 = 搜索 + YouTube + 联盟）。
    子项会换（NVDA 数据中心先按计算/网络拆，后按超大客户/其他拆），所以一个合计行可以有几组。"""
    parents: dict = {}
    for p in dict.fromkeys(n for m in periods for n in m):
        left = [m for m in periods if m.get(p, 0) > 0]      # 还没有哪组子项能解释的期
        while True:
            hit = _split_of(p, left, budget)
            if hit is None:
                break
            combo, explained = hit
            parents.setdefault(p, []).append(combo)
            left = [m for m in left if not any(m is x for x in explained)]
    return parents


def _split_of(p: str, periods: list[dict], budget: list) -> tuple | None:
    """(子项组, 它在哪几期正好加成 p)；拿每种成员组合的最近一期去找，再拿别的期验。"""
    unit = [(m, _rounding(m.values())) for m in periods]
    for ref in reversed({frozenset(m): m for m in periods}.values()):
        others = [(n, v) for n, v in ref.items() if n != p]
        for combo in _subsets(ref[p], others, _rounding(ref.values()) * 4, 2, MAX_CHILDREN, budget):
            budget[0] -= len(unit)
            seen = [(m, u) for m, u in unit if all(c in m for c in combo)]
            ok = [m for m, u in seen if abs(sum(m[c] for c in combo) - m[p]) <= u * (1 + len(combo) / 2)]
            if _held(len(seen), len(ok)):
                return combo, ok
    return None


def _without_parents(members: dict, parents: dict) -> dict:
    """去掉合计行，留下子项。子项没列全的那期反过来：留合计行，去掉零星的子项。"""
    out = dict(members)
    for p, groups in parents.items():
        if p not in members:
            continue
        kids = [[c for c in g if c in members] for g in groups]
        if any(len(k) == len(g) for k, g in zip(kids, groups)):
            out.pop(p, None)
        else:
            for c in max(kids, key=len, default=[]):
                if c not in parents:
                    out.pop(c, None)
    return out


def _find_repeated(cells: list[tuple[dict, float]], budget: list) -> list[tuple]:
    """多期里都正好等于「成员和 − 总额」的那几个成员：不是合计行，但和别的成员说的是同一笔钱。
    两种：「其中」项（META 的美国含在美加里）；另一套切法（AMZN 的产品/服务两项，和七条业务线
    各自加起来都是总额）。总额取整和合计行同一量级才算，靠 0.5% 凑出来的不算。"""
    found: list = []
    left = [(m, t) for m, t in cells
            if sum(m.values()) - t > _rounding([*m.values(), t]) * (1 + len(m) / 2)]
    while True:
        hit = _repeat_of(left, budget)
        if hit is None:
            return found
        combo, explained = hit
        found.append(combo)
        left = [c for c in left if not any(c is x for x in explained)]


def _repeat_of(cells: list, budget: list) -> tuple | None:
    slack = [(c, sum(c[0].values()) - c[1], _rounding([*c[0].values(), c[1]]) * (1 + len(c[0]) / 2))
             for c in cells]            # (这一期, 多出来多少, 取整误差)
    for ref, total in reversed({frozenset(c[0]): c for c in cells}.values()):
        excess = sum(ref.values()) - total
        combos = [c for c in _subsets(excess, list(ref.items()),
                                      _rounding([*ref.values(), total]) * 4, 1, MAX_REPEATED, budget)
                  if len(c) < len(ref)]
        # 两套切法都行时去掉「产品 / 服务」这种笼统的
        combos.sort(key=lambda c: (-sum(bool(GENERIC_RE.match(n)) for n in c), len(c)))
        for combo in combos:
            seen = [x for x in slack if all(n in x[0][0] for n in combo)]
            ok = [c for c, over, tol in seen if abs(over - sum(c[0][n] for n in combo)) <= tol]
            if _held(len(seen), len(ok)):
                return combo, ok
    return None


def _overlap_rules(cells) -> tuple[dict, list, set]:
    """一根轴上哪些是合计行、哪些是重复项：[(members, total)] 所有期一起认，每期同一个结论。
    逐期各自凑数会把「期权」当成多出来的删掉、留下合计行（HOOD 2026 年的三季）。"""
    cells = list(cells)
    parents = _find_parents([m for m, _ in cells], [MAX_STEPS])
    cells = [(_without_parents(m, parents), t) for m, t in cells]
    seen = Counter(n for m, _ in cells for n in m)
    return parents, _find_repeated([c for c in cells if c[1] is not None], [MAX_STEPS]), \
        {n for n, k in seen.items() if 2 * k > len(cells)}


def _slim(members: dict, total, rules) -> tuple[dict, bool | None]:
    """按规则去重 -> (留下的成员, 加起来是不是总额)。认不出来的不动，标 False。"""
    parents, repeated, usual = rules
    m = _without_parents(members, parents)
    if total is None or not m:
        return m, None
    tol = _tol(total)
    fits = [c for c in repeated if len(m) > len(c) and all(n in m for n in c)
            and abs(sum(m.values()) - sum(m[n] for n in c) - total) <= tol]
    if fits:
        m = {n: v for n, v in m.items() if n not in fits[0]}
    # 只有这一期报了两套完整的切法（IBM 2018-03 又按业务、又按技术类型）：留各期通用的那套
    kept = {n: v for n, v in m.items() if n in usual}
    if len(kept) < len(m) and abs(sum(kept.values()) - total) <= tol \
            and abs(sum(m.values()) - 2 * total) <= 2 * tol:
        m = kept
    return m, abs(sum(m.values()) - total) <= tol


def _list_filings(client: httpx.Client, cik: int, cutoff: str) -> list[dict]:
    """10-K/10-Q 列表，reportDate >= cutoff。recent 只保证最近 1000 份或
    1 年（GS/JPM 恰好只剩 1 年），不够就继续翻 filings.files 分页。"""
    subs = _get(client, f"https://data.sec.gov/submissions/CIK{cik:010d}.json").json()

    def block_rows(block: dict) -> list[dict]:
        return [dict(zip(("form", "acc", "report", "filed"), t))
                for t in zip(block["form"], block["accessionNumber"],
                             block["reportDate"], block["filingDate"])]

    rows = block_rows(subs["filings"]["recent"])
    oldest_filed = min((r["filed"] for r in rows), default="")
    if oldest_filed and oldest_filed > cutoff:
        for extra in subs["filings"].get("files", []):
            if extra["filingTo"] >= cutoff:
                older = _get(client, "https://data.sec.gov/submissions/"
                             + extra["name"]).json()
                rows += block_rows(older)
    return [r for r in rows
            if r["form"] in ("10-K", "10-Q") and r["report"] and r["report"] >= cutoff]


def _conc_group(entry: dict):
    """集中度分组键（期间+类型+基准）：序数命名跨申报不稳定（FY24 的
    10-K 叫 CustomerOne、下年比较期叫 CustomerB，同一家客户），必须
    整组取 filed 最新；分组不带类型+基准又会被 10-Q 复用年度上下文的
    应收款事实把 10-K 的营收集中度整组误杀。"""
    bench = type_m = ""
    for axis, m in entry["dims"].items():
        if "Benchmark" in axis:
            bench = m
        elif "ConcentrationRiskByType" in axis:
            type_m = m
    return (entry["start"], entry["end"], type_m, bench)


def _collect_versions(client: httpx.Client, cik: int, picked: list[dict],
                      contract: dict | None = None):
    """逐申报收集：每期全部成员版本（比较期会被多份申报覆盖）、
    无维度总额（同样留全部版本）、集中度分组。

    单份申报结构性缺 instance（zip 兜底后仍没有）只跳过该申报并记录，
    不再击杀整卡——否则其余十几份可解析申报陪葬，卡片只剩一行报错。
    瞬态失败（限速/维护）必须继续冒泡：吞掉会把空结果焊死进落盘缓存。"""
    versions: dict = {}
    totals: dict = {}
    conc_cells: dict = {}  # _conc_group -> (filed, [entries])
    skipped: list = []     # [(acc, 原因, 过会儿再取可能就好)]，上浮到 API warning
    dropped_fmt: dict = {}  # 未识别 iXBRL transform 聚合计数（fmt -> 次数）
    for row in picked:
        try:
            parsed = _parse_filing_cached(client, cik, row["acc"])
        except SegmentsError as e:
            if e.transient:
                raise
            skipped.append((row["acc"], str(e), e.retry))
            continue
        for fmt, n in (parsed.get("dropped_transforms") or {}).items():
            dropped_fmt[fmt] = dropped_fmt.get(fmt, 0) + n
        if contract is not None:    # 只收本期：比较期由它自己那份申报负责
            rows = [x for x in parsed.get("contract", []) if x["end"] == row["report"]]
            if rows:
                contract[row["report"]] = rows
        for entry in parsed.get("concentration", []):
            k = _conc_group(entry)
            if k not in conc_cells or row["filed"] > conc_cells[k][0]:
                conc_cells[k] = (row["filed"], [entry])
            elif row["filed"] == conc_cells[k][0]:
                conc_cells[k][1].append(entry)
        for pkey, slot in parsed["periods"].items():
            s, e = pkey.split("|")
            if slot.get("total") is not None:
                totals.setdefault((s, e), []).append((row["filed"], slot["total"]))
            for axis_key, members in slot.get("axes", {}).items():
                versions.setdefault((axis_key, s, e), []).append(
                    (row["filed"], members))
    return versions, totals, conc_cells, skipped, dropped_fmt


def _detect_aliases(versions: dict) -> dict:
    """跨申报改名成员缝合：MSFT 把 SearchAndNewsAdvertising 改名
    SearchAdvertising 并按新名重标比较期——同一期的新旧两版里，
    值完全相等且双向唯一的成员对视为改名，旧名统一映射到新名。"""
    aliases: dict = {}
    for (axis_key, _s, _e), vers in versions.items():
        if len(vers) < 2:
            continue
        vers.sort(key=lambda t: t[0])  # 只按 filed 排序（dict 不可比较）
        newest = vers[-1][1]
        for _, old in vers[:-1]:
            for om, ov in old.items():
                if om in newest or abs(ov) < 1e6:
                    # 近零值谁都能对上（LLY 曾把 FY22 的 COVID 抗体 0 值
                    # 错配成 Zepbound），$1M 以下不参与改名判定
                    continue
                hits = [nm for nm, nv in newest.items()
                        if nm not in old and abs(nv - ov) <= max(abs(ov) * 1e-6, 1)]
                if len(hits) == 1:
                    aliases.setdefault(axis_key, {})[om] = hits[0]
    return aliases


def _rename(members: dict, amap: dict | None) -> dict:
    """成员名过一遍改名映射（防环）。"""
    if not amap:
        return members
    out = {}
    for m, v in members.items():
        seen = {m}
        while m in amap and amap[m] not in seen:
            m = amap[m]
            seen.add(m)
        out.setdefault(m, v)
    return out


def _pick_cells(versions: dict, aliases: dict) -> dict:
    """整期按 filed 最新的申报取（分部重述时不混用新旧口径）。"""
    cells: dict = {}
    for (axis_key, s, e), vers in versions.items():
        filed, members = max(vers, key=lambda t: t[0])
        cells[(axis_key, s, e)] = (filed, _rename(members, aliases.get(axis_key)))
    return cells


def _same_era(vers: list, filed: str, breaks: list[str]) -> list:
    """vers 里和 filed 那天的申报同一口径的版本（中间没有隔着重分组），按好坏排：
    那天之前最近的在前，之后的由早到晚排在后面。"""
    ok = sorted((v for v in vers if not any(min(v[0], filed) < b <= max(v[0], filed) for b in breaks)),
                key=lambda t: t[0])
    return [v for v in ok if v[0] <= filed][::-1] + [v for v in ok if v[0] > filed]


def _build_axes(cells: dict, totals: dict) -> tuple[dict, dict]:
    """-> (axes, {轴: 去重规则})。"""
    axes: dict = {}
    rules: dict = {}
    for axis_key in dict.fromkeys(k[0] for k in cells):
        mine = {(s, e): (filed, members, max(totals.get((s, e)) or [("", None)])[1])
                for (a, s, e), (filed, members) in cells.items() if a == axis_key}
        rules[axis_key] = _overlap_rules((m, t) for _, m, t in mine.values())
        for (s, e), (filed, members, total) in mine.items():
            members, reconciled = _slim(members, total, rules[axis_key])
            kind = "quarterly" if is_quarter(s, e) else "annual"
            axes.setdefault(axis_key, {"annual": {}, "quarterly": {}})[kind][e] = {
                "start": s, "filed": filed, "members": members, "total": total,
                "reconciled": reconciled, "derived": False,
            }
    return axes, rules


REGROUPED = 0.01     # 重报的往年数里，挪动的金额超过这一期的 1% 算重新分过组


def _regroup_dates(versions: dict, axis_key: str, amap) -> list[str]:
    """这根轴从哪几天的申报起重新分过组：同一期、同名成员的数和之前报的对不上。

    换一次分组会在之后一年的季报、年报里逐期重报去年同期（MSFT 2024-11、2025-02、05、08 各改一期），
    那是同一次，只记最早那天；换过之后才报的数又被改，才是下一次。"""
    moves: dict = {}
    for (a, s, e), vers in versions.items():
        if a != axis_key:
            continue
        seq = [(f, _rename(m, amap)) for f, m in sorted(vers, key=lambda t: t[0])]
        for (before, old), (filed, new) in zip(seq, seq[1:]):
            moved = sum(abs(new[n] - old[n]) for n in new.keys() & old.keys())
            if moved > max(REGROUPED * sum(map(abs, old.values())), 2e6):
                moves[filed] = max(before, moves.get(filed, ""))     # 被改掉的数里最晚报的那天
    dates: list[str] = []
    for filed, before in sorted(moves.items()):
        if not dates or before >= dates[-1] or \
                (date.fromisoformat(filed) - date.fromisoformat(dates[-1])).days >= 370:
            dates.append(filed)
    return dates


def _derive_q4(axes: dict, versions: dict, totals: dict, aliases: dict, rules: dict) -> None:
    """Q4 推导：年度 - 同财年前三季（成员必须三季齐全才推）。

    四个数要出自同一次分组。都取最新的不行：下一年的申报会按新分组重报去年，三季和年度重报到
    哪一步不一定一样，合计还是对的，各成员却错了（MSFT 2023 年 6 月那季，生产力分部推成 432 亿，
    实际 183 亿；IBM 剥离 Kyndryl 后只重报了年度，服务收入推成 −59 亿）。所以从最新的年报往回找，
    找到能配齐同口径三季的那份为止。推完再按成员和 vs 总额对账，超容差不要，宁缺勿错。"""
    for axis_key, data in axes.items():
        amap = aliases.get(axis_key)
        breaks = _regroup_dates(versions, axis_key, amap)

        def pick(span, filed):
            """和 filed 那天同口径的一版 -> (members, total, reconciled)；有对得上总额的优先。"""
            best = None
            # 改过财年的公司，前三季里可能有一季本身是推导的，没有申报可取
            for f, members in _same_era(versions.get((axis_key, *span), []), filed, breaks):
                total = next((t for d, t in totals.get(span, []) if d == f), None)
                cell = (*_slim(_rename(members, amap), total, rules[axis_key]),)
                cand = (cell[0], total, cell[1])
                if cand[2]:
                    return cand
                best = best or cand
            return best

        for a_end, a_cell in data["annual"].items():
            if a_end in data["quarterly"]:
                continue
            ae = date.fromisoformat(a_end)
            in_year = sorted((k, c["start"]) for k, c in data["quarterly"].items()
                             if timedelta(0) < ae - date.fromisoformat(k) < timedelta(days=340))
            if len(in_year) != 3:
                continue
            a_span = (a_cell["start"], a_end)
            for filed in sorted({f for f, _ in versions[(axis_key, *a_span)]}, reverse=True):
                quarters = [pick((s, k), filed) for k, s in in_year]
                q4 = None if None in quarters else _minus_quarters(pick(a_span, filed), quarters)
                if q4:
                    data["quarterly"][a_end] = {
                        "start": (date.fromisoformat(in_year[-1][0]) + timedelta(days=1)).isoformat(),
                        "filed": filed, **q4, "derived": True}
                    break
    for data in axes.values():
        data["annual"] = dict(sorted(data["annual"].items()))
        data["quarterly"] = dict(sorted(data["quarterly"].items()))


def _minus_quarters(year: tuple, quarters: list[tuple]) -> dict | None:
    """全年减三季，每个都是 (members, total, reconciled)；推不出靠得住的返回 None。"""
    members, a_total, a_ok = year
    # 年报和季报各剩一个对不上名字的，就是同一项换了叫法（AMZN 的 Advertising / AdvertisingServices）；
    # 配错了后面和总额对不上，照样不出
    lone = [set(members) - set().union(*(q[0] for q in quarters)),
            set.intersection(*(set(q[0]) for q in quarters)) - set(members)]
    if a_ok and len(lone[0]) == len(lone[1]) == 1:
        old, new = lone[0].pop(), lone[1].pop()
        members = {new if n == old else n: v for n, v in members.items()}
    q4 = {m: v - sum(q[0][m] for q in quarters)
          for m, v in members.items() if all(m in q[0] for q in quarters)}
    if not q4 or any(v < 0 < min(members[m], *(q[0][m] for q in quarters)) for m, v in q4.items()):
        return None                 # 三季和全年都是正的，减出负的：口径没对上
    if a_total is None or any(q[1] is None for q in quarters):
        return {"members": q4, "total": None, "reconciled": None}
    total = a_total - sum(q[1] for q in quarters)
    ok = abs(sum(q4.values()) - total) <= _tol(total)
    # 本来就只列一部分营收的（GOOG 的业务线不含云），差额一直都在，成员一个不差就照推
    if not ok and (a_ok is not False or any(set(q[0]) != set(members) for q in quarters)):
        return None
    return {"members": q4, "total": total, "reconciled": ok}


def _dedupe_concentration(conc_cells: dict) -> list:
    """同一份申报内 inline-XBRL 可能重复吐同一事实，按维度+期间去重。"""
    seen: set = set()
    out = []
    for _, (_filed, entries) in sorted(conc_cells.items()):
        for e in entries:
            k = (tuple(sorted(e["dims"].items())), e["start"], e["end"])
            if k not in seen:
                seen.add(k)
                out.append(e)
    out.sort(key=lambda e: (e["end"], -e["value"]))
    return out


def _sweep_stale_cache() -> None:
    """PARSE_VER 升级后旧版本缓存全部变孤儿（曾积到六成死重），连同
    进程被杀残留的 .tmp 一起清掉；容忍并发（missing_ok）。"""
    if not CACHE_DIR.exists():
        return
    keep = f"_v{PARSE_VER}.json"
    now = time.time()
    for f in CACHE_DIR.iterdir():
        try:
            if f.name.endswith(".tmp"):
                # 只清一小时前的残留 tmp：并发冷取数正在写的不能碰
                if now - f.stat().st_mtime > 3600:
                    f.unlink(missing_ok=True)
            elif f.name.endswith(".json") and not f.name.endswith(keep):
                f.unlink(missing_ok=True)
        except OSError:
            pass  # Windows 上删被占用文件会 PermissionError，跳过即可


def build_segments(ticker: str, email: str, cik: int | None = None,
                   years: int = 3) -> dict:
    """返回 {ticker, cik, axes: {product|segment|geo: {"annual": {end: {...}},
    "quarterly": {end: {"members", "total", "reconciled", "derived"}}}},
    concentration: [...]}"""
    ticker = ticker.upper()
    with httpx.Client(headers=_headers(email), timeout=90,
                      follow_redirects=True) as client:
        if cik is None:
            m = _get(client, "https://www.sec.gov/files/company_tickers.json").json()
            cik = next((int(v["cik_str"]) for v in m.values()
                        if v["ticker"].upper() == ticker), None)
            if cik is None:
                raise SegmentsError(f"SEC EDGAR 中未找到 {ticker}")

        rows = _list_filings(
            client, cik,
            (date.today() - timedelta(days=int(years * 366) + 400)).isoformat())
        if not rows:
            raise SegmentsError(f"{ticker} 没有 10-K/10-Q 申报（外国发行人暂不支持分部图）")
        latest = max(r["report"] for r in rows)
        cutoff = (date.fromisoformat(latest)
                  - timedelta(days=int(years * 366) + 30)).isoformat()
        picked = sorted((r for r in rows if r["report"] >= cutoff),
                        key=lambda r: r["report"], reverse=True)[:MAX_FILINGS]

        _sweep_stale_cache()
        contract: dict = {}
        versions, totals, conc_cells, skipped, dropped_fmt = _collect_versions(
            client, cik, picked, contract)

    if not versions and not totals and not conc_cells and (skipped or dropped_fmt):
        # 全军覆没时必须响亮携带真实原因：静默返回空结果会被服务端缓存
        # 6 小时，且 404 文案「没有可用的分部营收数据」把取数故障说成
        # 公司未披露——这正是逐份跳过想避免的假阴性。
        # 两种成因合并成一条（PR #16 评审）：混合批次里（一份缺 instance +
        # 其余败给未识别 transform）原来先命中 skip 分支, 报"全部取不到
        # instance"既不准确、又把唯一可行动的信息（transform 名）吞掉
        causes = []
        if skipped:
            causes.append(f"{len(skipped)} 份申报没读到（{skipped[0][1]}）")
        if dropped_fmt:
            causes.append(
                f"{sum(dropped_fmt.values())} 个数值事实因未识别的 iXBRL "
                f"transform（{'/'.join(sorted(dropped_fmt))}）被丢弃"
                f"——解析器 transform 白名单可能落后于注册表")
        raise SegmentsError(f"{ticker} 解析出零期：" + "；".join(causes),
                            transient=any(again for *_, again in skipped))

    aliases = _detect_aliases(versions)
    cells = _pick_cells(versions, aliases)
    axes, rules = _build_axes(cells, totals)
    _derive_q4(axes, versions, totals, aliases, rules)
    return {"ticker": ticker, "cik": cik, "axes": axes,
            "concentration": _dedupe_concentration(conc_cells), "contract": contract,
            "skipped": skipped, "dropped_transforms": dropped_fmt}


def main() -> None:
    ticker, out_path, email = sys.argv[1].upper(), sys.argv[2], sys.argv[3]
    years = int(sys.argv[4]) if len(sys.argv) > 4 else 3
    try:
        out = build_segments(ticker, email, years=years)
    except SegmentsError as e:
        raise SystemExit(str(e))
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    # 与 API/前端 warning 同等的降级可见性：CLI 不能静默丢申报
    for acc, reason, _ in out.get("skipped") or []:
        print(f"⚠ 跳过 {acc}: {reason}", file=sys.stderr)
    dt = out.get("dropped_transforms") or {}
    if dt:
        print(f"⚠ {sum(dt.values())} 个数值事实因未识别的 iXBRL transform "
              f"被丢弃: {dt}", file=sys.stderr)
    for axis_key, data in out["axes"].items():
        q, a = data["quarterly"], data["annual"]
        print(f"{axis_key}: 季度 {len(q)} 期 / 年度 {len(a)} 期")
        if q:
            end, cell = list(q.items())[-1]
            top = sorted(cell["members"].items(), key=lambda kv: -kv[1])[:6]
            print(f"  最新季 {end} (对账={cell['reconciled']}):",
                  {m: round(v / 1e6) for m, v in top})


if __name__ == "__main__":
    main()
