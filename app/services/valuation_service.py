# -*- coding: utf-8 -*-
"""估值报告任务服务：判断层走本地 Claude Code（claude -p 无头模式），数字全部由
valuation/ 下的确定性脚本计算。LLM 只输出假设 config，服务器 schema 严格校验。

POST /api/valuation            -> {job_id}
GET  /api/valuation/{job_id}   -> {status, step, detail, error}
GET  /api/valuation/{job_id}/result -> zip（财报原件 + manifest + 估值.xlsx + config.json）
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import re
import shutil
import sys
import time
import uuid
import zipfile
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.core import edgar
from app.services import judge_settings, postperiod_service, valuation_online
from app.services.adr_cover import cover_text, parse_ads_ratio
from app.services.valuation_adr import (
    _ADR_RATIO_MAX,
    _ADR_RATIO_MIN,
    _SHARES_STALE_DAYS,
    _adr_calibration,
    _adr_cover_check,
    _adr_ratio_label,
    _adr_raw,
    _annual_report_file,
    _days_between,
    _diluted_share_series,
    _files_20f,
    _share_caliber,
)
from app.services.valuation_prompt import (
    _band_meta,
    _compact_facts,
    _fwd_meta,
    _postperiod_filing_index,
    _segment_facts,
    _segment_lines,
    _trading_range_payload,
    fwd_window,
    ttm_end,
)
from app.services.valuation_checks import (
    _fcfm_for_validation,
    _hist_fcfm_median,
    _isnum,
    _validate_judgment,
    check_scale,
)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from valuation.fetch_segments import build_segments  # noqa: E402 —— 同 segments_service 的摆法

VAL = ROOT / "valuation"
JOBS = ROOT / "jobs"
# 连续性锚存放处（v2）——不能放 jobs/：_cleanup_jobs 按 mtime rmtree，锚活不过 3 天
PREV_DIR = ROOT / "prev_configs"
PY = sys.executable

# 判断层单次调用上限。默认模型 opus 后（v2, 2026-07-22）在 ~45k 字符 prompt 上比
# sonnet 慢，且 v2 一次运行最多 3 次调用（schema retry + 经济复审），放宽到 600s
CLAUDE_TIMEOUT = 600


def _claude_timeout() -> int:
    """判断层超时秒数：VALUATION_CLAUDE_TIMEOUT（正整数秒）覆盖默认 600。

    垃圾值忽略并告警，不许毒化任务：用 int() 而非 float()——姊妹仓的教训是
    float('nan') 能通过 float() 转换，把轮询间隔毒成 NaN 引发 boot loop；
    int() 天然拒绝 'nan'/'inf'/小数字符串，再拦非正数即可。每次调用现读环境，
    与 VALUATION_JUDGMENT_CMD 同法（改环境无需重启进程）。"""
    raw = (os.environ.get("VALUATION_CLAUDE_TIMEOUT") or "").strip()
    if not raw:
        return CLAUDE_TIMEOUT
    try:
        v = int(raw)
    except ValueError:
        v = 0
    if v <= 0:
        print(f"警告: VALUATION_CLAUDE_TIMEOUT={raw!r} 不是正整数秒，"
              f"忽略并使用默认 {CLAUDE_TIMEOUT}s", file=sys.stderr)
        return CLAUDE_TIMEOUT
    return v

# 判断层登录失效的识别（stderr 文本匹配）。Claude Code 的鉴权错误不走独立退出码，
# 只能认文案——命中即归类为 auth，前端据此给「登录」按钮而不是一段红字。
# 认漏的代价只是退回普通错误展示，所以宁可宽一点。
_AUTH_PAT = re.compile(
    r"OAuth|Failed to authenticate|authentication_error|Invalid API key|"
    r"session expired|not logged in|please (?:run )?/?login|credentials",
    re.I)
# 凭证文件（Windows/Linux）。macOS 存 Keychain，此文件不存在属正常——探测一律
# "拿不准就放行"，绝不因为读不到文件而拦住任务。
_CRED_PATH = Path.home() / ".claude" / ".credentials.json"

STEP_LABELS = {
    "preflight": "⓪ 检查判断层登录状态…",
    "facts": "① XBRL 取数中…",
    "price": "② 获取现价…",
    "filings": "③ 下载最新 10-K / 10-Q…",
    "sections": "④ 提取财报关键章节…",
    "judgment": "⑤ AI 判断层定假设中（约 1-2 分钟）…",
    "engine": "⑥ 估值引擎计算…",
    "review": "⑤ 引擎查出红旗，请模型改一次假设…",
    "report": "⑦ 生成 Excel 报告…",
    "verify": "⑧ 公式交叉验证…",
    "bundle": "⑨ 打包…",
}

router = APIRouter()
_jobs: dict[str, dict] = {}
_bg_tasks: set = set()  # 事件循环对 task 只持弱引用，不留强引用可能被 GC 后 _running 永远卡 True
_running = False
JOB_TTL = 3 * 24 * 3600  # 任务留 3 天供回看，之后连工作目录一起清


# create_valuation 建的工作目录：TICKER_<uuid 前 12 位>
_JOB_DIR_RE = re.compile(r"[A-Z.\-]{1,10}_[0-9a-f]{12}")


def _cleanup_jobs() -> None:
    """jobs/ 目录与 _jobs 字典此前无限增长；每次新任务前清一次过期任务。
    按目录 mtime 清理也能带走服务重启后失去登记的孤儿目录。
    只删名字是估值任务的目录：jobs/ 下还有手机后端的数据库（mobile/）和几个缓存目录，
    它们 3 天没动过就会被一起删掉（2026-12-17 TSLA 实跑前发现）。"""
    cutoff = time.time() - JOB_TTL
    for jid, job in list(_jobs.items()):
        if job.get("status") in ("done", "failed") and job.get("created", 0) < cutoff:
            _jobs.pop(jid, None)
    if JOBS.exists():
        for d in JOBS.iterdir():
            if d.is_dir() and _JOB_DIR_RE.fullmatch(d.name) and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)


class ValuationRequest(BaseModel):
    ticker: str
    # 下面几个只有线上用
    again: bool = False      # 今天跑过也重新跑
    provider: str = ""
    model: str = ""
    api_key: str = Field(default="", repr=False)     # 只传给这次任务，不进 _jobs（那里会原样返回给网页）


async def _run(cmd: list[str], cwd: Path, timeout: int = 300) -> str:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"{cmd[1] if len(cmd) > 1 else cmd[0]} 超时（{timeout}s）")
    if proc.returncode != 0:
        # verify_report 的 FAIL 明细在 stdout，而 formulas 包把进度条打在 stderr——
        # 只取 (err or out) 会让用户看到一串进度条而不是哪个单元格不一致
        detail = b"\n".join(x for x in (err, out) if x).decode("utf-8", "ignore")
        raise RuntimeError(detail[-800:])
    return out.decode("utf-8", "ignore")


async def _kill(proc) -> None:
    """超时后连子进程一起停。经 shell 启动的命令（claude 在 Windows 上是 .cmd）只杀外壳的话，
    里面的 claude 还会跑到底，用户重试时就有两个在算同一份。要在杀外壳之前做，之后就找不到它了。"""
    if os.name == "nt":
        try:
            tk = await asyncio.create_subprocess_exec(
                "taskkill", "/T", "/F", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(tk.wait(), 10)
        except (OSError, asyncio.TimeoutError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _find_claude() -> str:
    """服务进程的 PATH 可能不含 npm 全局目录，按候选路径兜底。
    Windows 只能用 .cmd/.exe（子进程 shell 是 cmd.exe，跑不了 .ps1 垫片）。"""
    if os.environ.get("CLAUDE_CLI_PATH"):
        return os.environ["CLAUDE_CLI_PATH"]
    exe = shutil.which("claude")
    if exe and exe.lower().endswith(".ps1"):
        cmd_sibling = exe[:-4] + ".cmd"
        exe = cmd_sibling if Path(cmd_sibling).exists() else None
    if exe:
        return exe
    if os.name == "nt":
        candidates = (
            Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd",
            Path.home() / ".local" / "bin" / "claude.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "claude" / "claude.exe",
        )
        hint = "请在终端跑 (Get-Command claude).Source 找到路径"
    else:
        candidates = (
            Path.home() / ".local" / "bin" / "claude",
            Path("/opt/homebrew/bin/claude"),
            Path("/usr/local/bin/claude"),
            Path.home() / ".npm-global" / "bin" / "claude",
        )
        hint = "请在终端跑 which claude 找到路径"
    for cand in candidates:
        if cand.exists():
            return str(cand)
    raise RuntimeError(f"找不到 claude CLI：{hint}，然后设置环境变量 CLAUDE_CLI_PATH 指向它")


class JudgmentAuthError(RuntimeError):
    """判断层未登录/登录失效——与普通失败区分开，前端据此给「登录」按钮。"""


def _auth_state() -> dict:
    """尽力而为地判断本机 Claude Code 是否还登录着。

    返回 {"ok": bool, "reason": str}。**只在能确凿判定"没登录"时返回 False**：
    读不到文件、格式不认识、macOS 走 Keychain——一律 ok=True 放行，让真正的
    调用去报错。探测的价值是"1 秒失败"而不是"替 CLI 做鉴权"，误拦比漏拦贵得多。
    """
    try:
        if not _CRED_PATH.exists():
            return {"ok": True, "reason": "无凭证文件（macOS 走 Keychain，或用 API key）"}
        d = json.loads(_CRED_PATH.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 —— 探测失败不许影响主流程
        return {"ok": True, "reason": f"凭证探测跳过（{e!r:.80}）"}
    oauth = d.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return {"ok": True, "reason": "凭证结构不认识，交给 CLI 判断"}
    # 实测过的失效形态：token 被清空成 ""、expiresAt 归 0。此时 CLI 报
    # "OAuth session expired and could not be refreshed"——没有 refresh token
    # 可用，refresh 无从谈起，只能重新登录
    if not oauth.get("accessToken") and not oauth.get("refreshToken"):
        return {"ok": False, "reason": "凭证已被清空（accessToken/refreshToken 均为空）"}
    exp = oauth.get("refreshTokenExpiresAt")
    if _isnum(exp) and exp and exp / 1000 < time.time():
        return {"ok": False, "reason": "refresh token 已过期"}
    return {"ok": True, "reason": "凭证在位"}


def _login_argv() -> list[str] | None:
    """弹出一个交互式终端跑 `claude /login`。返回 None 表示本平台不支持自动弹窗。

    命令是写死的（只嵌入 _find_claude() 的结果），不接受任何请求参数——这个端点
    只在本机开发服务里存在，但仍然不给它拼接外部输入的机会。
    """
    exe = _find_claude()
    if os.name == "nt":
        # start 需要一个标题占位参数，否则带引号的路径会被当成标题
        return ["cmd", "/c", "start", "Claude 登录", "cmd", "/k", exe, "/login"]
    if sys.platform == "darwin":
        return ["osascript", "-e",
                f'tell application "Terminal" to do script "{exe} /login"',
                "-e", 'tell application "Terminal" to activate']
    for term in ("x-terminal-emulator", "gnome-terminal", "konsole", "xterm"):
        if shutil.which(term):
            return [term, "-e", f"{exe} /login"]
    return None


def _uses_cli() -> bool:
    """判断层是不是走本机 claude CLI（只有它才需要登录）。"""
    return (not os.environ.get("VALUATION_JUDGMENT_CMD")
            and judge_settings.load()["provider"] == "cli")


async def _claude(prompt: str) -> str:
    # VALUATION_JUDGMENT_CMD 可替换判断层命令（测试注入 / 将来切 Anthropic API）
    # VALUATION_MODEL 可换判断层模型：opus(默认) / sonnet / fable，或完整模型 ID。
    # 默认 opus（v2, 2026-07-22）：A/B 实测 sonnet 判断层同输入 4 次采样 base 目标价
    # 全距 25.7%（CV 11.2%），强模型 CV≈3.5%——假设质量是这条管线的地板，判断层
    # 频次低（每标的每季 1-3 次调用），用最强模型的成本可忽略；与 judge_openai_compat
    # 的默认（claude-opus-5-6）对齐。要快可显式 VALUATION_MODEL=sonnet
    cmd = os.environ.get("VALUATION_JUDGMENT_CMD")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    api = None if cmd else judge_settings.api_command()     # 页面「设置」里选的 API 模型
    if api:
        env = api[1]
    custom = bool(cmd or api)
    if not custom:
        model = judge_settings.load()["model"]
        # 只要一问一答：--safe-mode 不带个人的 CLAUDE.md、插件和 hook，--tools "" 不给任何工具
        # （财报里的文字也就没法诱导它读写本机文件）
        cmd = f'"{_find_claude()}" -p --model {model} --safe-mode --tools ""'
    label = (f"模型 API（{judge_settings.label()}）" if api
             else "判断层命令（VALUATION_JUDGMENT_CMD）" if custom else "claude -p")
    timeout = _claude_timeout()
    pipes = dict(stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                 stderr=asyncio.subprocess.PIPE, env=env)
    # API 脚本不经过 shell：超时时 kill 的才是它本身，不会留一个还在计费的子进程
    proc = await (asyncio.create_subprocess_exec(*api[0], **pipes) if api
                  else asyncio.create_subprocess_shell(cmd, **pipes))
    try:
        out, err = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout)
    except asyncio.TimeoutError:
        await _kill(proc)
        raise RuntimeError(f"{label} 超时（{timeout}s）")
    if proc.returncode != 0:
        msg = judge_settings.scrub((err or out).decode("utf-8", "ignore"))[-500:]
        # 登录失效单独成类：它是"去点一下登录"就能解决的状态问题，不该和
        # "模型输出跑偏"混在同一段红字里，前端要据此给按钮。
        # 只对本机 claude CLI 生效（0016）：自定义命令的 stderr 撞上 _AUTH_PAT
        # （比如自家网关打印 "Invalid API key"）会被误译成「本机未登录」，
        # 前端给出的「登录」按钮修不了它——自定义命令的失败按普通失败呈现
        if not custom and _AUTH_PAT.search(msg):
            raise JudgmentAuthError("判断层未登录或登录已失效: " + msg)
        raise RuntimeError(f"{label} 失败: " + msg)
    return out.decode("utf-8", "ignore")


def _parse_json(text: str) -> dict:
    text = re.sub(r"^```(json)?|```$", "", text.strip(), flags=re.M)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("输出中没有 JSON 对象")
    return json.loads(text[start:end + 1])


# 连续性基准注入的字段集（0017）：假设 + 事实类锚。other_income/other_income_note
# 与 seg1/seg2/seg1_share 曾缺席——8/31 补 other_income_note 的动机正是 AMZN 同日
# 同输入两次运行 other_income 漂 -33%，而连续性注入偏偏不带这个字段：判断层看不到
# 上次的值，纪律对它管不着，漂移从连续性通道原样漏回来。seg1_share 同理（SOTP 权重
# 每次独立重拍）。
# strategic_holdings（0033）同属事实类锚：账面值每季才变，不该每次独立重报
# ttm_revenue_override：上次的 g 是对着它定的，只给 g 不给它，g 会被乘到另一个基准上
_PREV_CORE_KEYS = ("date", "adj_ni", "net_cash", "fwd_shares",
                   "ttm_revenue_override", "ttm_revenue_note",
                   "other_income", "other_income_note",
                   "seg1", "seg2", "seg1_share", "scenarios", "rationale",
                   "strategic_holdings", "pe_regime", "pe_regime_note")


def _prev_core(prev: dict) -> dict:
    """上次运行 config -> 注入 prompt 的连续性基准子集。按键存在过滤：
    financials 配置没有 other_income/seg*，null 冒充『上次的假设』只会误导。"""
    return {k: prev[k] for k in _PREV_CORE_KEYS if k in prev}


def _prev_stale_reason(prev: dict, *, ticker: str, mode: str, latest_report: str,
                       price: float, adr_multiple: float,
                       judge: str | None = None) -> str | None:
    """上次运行的 config 还能不能当连续性基准 -> 失效原因|None。纯函数。

    ADR 折算口径那条（2026-09-30）：fwd_shares/net_cash 等是 ADR 等效口径的数，折算
    比例一变（#31/#32 改了 21 只 ADR 的比例，JOYY 22→20；以后 HDB 的 FY26 XBRL 进来
    也会 1.5→3），上次的 fwd_shares 就差同样的倍数——连续性纪律「无新证据不改数」
    会把它原样锚住。"""
    sem = (5 if mode == "standard" else 4)  # 与 cfg 构造点同一映射（test_prompt_injection 钉住）
    if prev.get("ticker") != ticker:
        return "标的不符"
    if prev.get("semantics_version", 1) != sem:
        return f"语义版本 v{prev.get('semantics_version', 1)} != v{sem}"
    # 换了模型还沿用上次的数，得到的是新模型给旧模型背书。
    # 2026-12-25 之前的留档没记模型，那时的默认就是本机 opus
    old_judge = prev.get("judge") or "cli:opus"
    if judge and old_judge != judge:
        return f"换了判断层模型（上次 {old_judge}，本次 {judge}）"
    if prev.get("manifest_latest") and latest_report and prev["manifest_latest"] != latest_report:
        return f"出现新报告期 {latest_report}（上次基于 {prev['manifest_latest']}）"
    if prev.get("price") and abs(price / prev["price"] - 1) > 0.15:
        return f"现价较上次变动 {price / prev['price'] - 1:+.0%}（>15%）"
    old = prev.get("adr_multiple", 1.0)
    if abs(old / adr_multiple - 1) > 0.01:
        return (f"ADR 折算口径变了（上次 1 ADR = {_adr_ratio_label(old)} 股，本次 "
                f"{_adr_ratio_label(adr_multiple)} 股）——上次的 fwd_shares 等 ADR 等效口径的数不能沿用")
    return None


def _persist_prev_config(ticker: str, cfg: dict, reds: list, latest_report) -> None:
    """连续性锚持久化（v2）：只有 gate-clean（无 red 红旗）的 config 才能成为下次
    运行的基准——带病假设冻结成锚会让偏差跨运行复利（方差可见，偏差不可见）。
    原子写：避免任务中断留下半个 JSON 毒化后续所有运行。

    2026-09-06 起 financials 同样持久化：load 路径（连续性失效触发器）本就按
    mode 支持 fin 语义，写路径却挂着 mode=="standard" 门禁——fin 的自动连续性
    结构上是 no-op，每次运行独立重采样，正是连续性机制要消灭的漂移源。
    financials 今日没有 red 类诊断，gate-clean 即 reds 为空，两模式同一表达式；
    跨版本复用由 load 侧的语义检查兜底（fin v3）。"""
    if reds or os.environ.get("VALUATION_NO_CONTINUITY"):
        return
    PREV_DIR.mkdir(exist_ok=True)
    _tmp = PREV_DIR / f".{ticker}.json.tmp"
    _tmp.write_text(json.dumps(dict(cfg, manifest_latest=latest_report),
                               ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(_tmp, PREV_DIR / f"{ticker}.json")


def _gap_reasons(ttm: dict, missing) -> str:
    """缺的几项 TTM 各自为什么缺（口径不一致、停报…），取数那步已经写在 error 里，原样带给用户。"""
    why = [f"{k}：{e}" for k in missing if (e := (ttm.get(k) or {}).get("error"))]
    return "。" + "；".join(why) if why else ""


def _note(job: dict, msg: str) -> None:
    """记一条「这次哪里打了折扣」，页面在结果下面显示。一次可能不止一条，不能互相覆盖。"""
    job["detail"] = "；".join(x for x in (job.get("detail"), msg) if x)


def _review_prompt(prompt: str, judgment: dict, reds: list) -> str:
    """引擎判红后请模型改一次假设用的提示。"""
    return (prompt + "\n\n# 你上一次的输出（在此基础上最小修改，其余字段保持原值）\n"
            + json.dumps(judgment, ensure_ascii=False)
            + "\n\n# 估值引擎对上述假设的经济合理性红旗\n- "
            + "\n- ".join(reds)
            + "\n\n只调整导致红旗的假设（DCF 增速路径/margins/wacc-tg/倍数/战略持股申报），"
              "其余保持原值，重新只输出完整 JSON。若你坚持某项红旗假设，"
              "必须在 notes 里给出财报原文依据（红旗会随报告展示）。"
              "改完是否回到界内由引擎重算，你看不到结果：notes 里不要写红旗已解决、已回到范围内。")


def _periodic_end(rows: list[dict]) -> str:
    """最新一份定期报告讲的那一期的期末。8-K 的 reportDate 是公布日；外国公司的 6-K 也常填提交日，
    那种看不出它讲到哪一季，不算。"""
    def dated(r):
        form = r.get("form") or ""
        return not form.startswith("8-K") and (not form.startswith("6-K") or edgar.covers_quarter(r))
    return max((r.get("reportDate") or "" for r in rows if dated(r)), default="")


REBASE_LAG = 45      # 最新财报比 FACTS 的 TTM 新这么多天（隔了至少一季）就要重算营收基准


def _rebase_reason(ttm_end: str | None, periodic_end: str, stale_days: int, pending: bool) -> str:
    """FACTS 的 TTM 营收已经不是最近十二个月、必须由判断层按财报原文前滚 -> 原因代号，不用时返回空串。

    外国公司的 6-K 多数不带 XBRL：TSM 2026-12 的 TTM 还是 FY2025，前瞻窗口却从 2026-10 算起，
    「未来十二个月增速」乘在旧财年上，中间三个季度的增长就丢了。"""
    if pending:
        return "pending"
    if stale_days > 550:
        return "stale"
    return "lag" if ttm_end and periodic_end and _days_between(ttm_end, periodic_end) > REBASE_LAG else ""


async def _pipeline(job: dict, ticker: str, email: str, choice: dict | None = None) -> None:
    wd = Path(job["dir"])
    today = date.today().isoformat()

    # 判断层登录探测放在第一步：④ 之前的取数/下载要跑好几分钟，登录失效却要等到
    # ⑤ 才暴露——用户白等一轮，SEC 也白请求一轮。探测只在能确凿判定未登录时拦。
    # VALUATION_JUDGMENT_CMD 下整个预检跳过（0016）：判断层不经本机 claude CLI，
    # 本机凭证过期与任务无关——照跑会让一份陈旧的 .credentials.json 拦死所有任务
    job["step"] = "preflight"
    judge_settings.pin(choice)
    judge = judge_settings.label()
    if judge_settings.problem():
        raise RuntimeError(judge_settings.problem())
    if _uses_cli():
        _auth = _auth_state()
        if not _auth["ok"]:
            raise JudgmentAuthError(f"判断层未登录（{_auth['reason']}）")

    job["step"] = "facts"
    await _run([PY, str(VAL / "fetch_facts.py"), ticker, str(wd / "facts.json"), email], wd)
    facts = json.loads((wd / "facts.json").read_text(encoding="utf-8"))
    mode = facts.get("mode", "standard")
    # 数据不全时在花 LLM 调用之前失败，给出可读的原因（engine.py 只会抛 TypeError/KeyError）
    ttm = facts.get("ttm", {})
    # need 必须与 engine.py 对应分支实际读取的 ttm 键一致（金融股分支还读 pretax_income）
    need = (("revenue", "pretax_income", "net_income") if mode == "financials"
            else ("revenue", "op_income", "net_income", "cfo", "capex"))
    missing = [k for k in need if (ttm.get(k) or {}).get("value") is None]
    if mode == "financials" and not facts.get("equity_instant"):
        missing.append("股东权益（TBV 原料）")
    # 外国发行人常只有年度股数（20-F 无季度 XBRL），退回年度序列；季度序列停更时同样
    shares_series = _diluted_share_series(facts)
    if missing or not shares_series:
        raise RuntimeError(
            f"XBRL 数据不完整（缺 TTM: {', '.join(missing) or '—'}"
            f"{'；缺稀释股本' if not shares_series else ''}），无法估值{_gap_reasons(ttm, missing)}")

    job["step"] = "price"
    def _price():
        import yfinance as yf
        fi = yf.Ticker(ticker).fast_info
        return float(fi["lastPrice"]), float(fi["marketCap"])
    # yfinance 无超时：Yahoo 卡住会永久占死唯一的任务槽（_running 不复位）
    try:
        price, mcap = await asyncio.wait_for(asyncio.to_thread(_price), timeout=60)
    except asyncio.TimeoutError:
        raise RuntimeError("Yahoo 60 秒没有回应，稍后再试") from None
    except Exception as e:  # noqa: BLE001 —— yfinance 什么都可能抛，原文多半看不懂
        raise RuntimeError(f"从 Yahoo 取不到 {ticker} 的现价和市值（{type(e).__name__}: {e!s:.120}）") from e
    info = await edgar.company_info(ticker, email)
    shares_ord = list(shares_series.values())[-1] / 1e6  # 普通股口径（百万股）
    shares_asof = list(shares_series)[-1]
    # 股数比财务数据早一年以上：拆股/送股/回购都可能发生在中间，raw 不能拿来认分数
    shares_lag = (_days_between(shares_asof, facts["data_latest"])
                  if facts.get("data_latest") else 0)
    # ADR 换算见 _adr_calibration：整数/半数比例 snap，20-F 发行人另认简单分数，
    # (0.5,2) 内的其余值是股数口径噪声而非 ADR，回退 1.0 并把失配比例带进 caliber
    # 与引擎全局黄旗；超出真实 ADR 量级（XBRL 股数量纲错）直接抛错——紧跟取价，
    # 下载 filings、抽章节、判断层都还没开始
    adr_multiple, adr_mismatch = _adr_calibration(
        price, mcap, shares_ord, files_20f=_files_20f(info["latest"]),
        shares_current=shares_lag <= _SHARES_STALE_DAYS)

    job["step"] = "filings"
    groups = [edgar.QUARTER_FORMS, edgar.ANNUAL_FORMS]
    # include_pending_8k：业绩已公布但 10-Q 未交时（大科技隔 0-2 天,银行/中盘
    # 2-6 周）,把 8-K 的 EX-99.1 新闻稿带给判断层；10-Q 一交,状态自动消失
    data, _ = await edgar.build_zip_latest(ticker, email, groups, 1,
                                           include_pending_8k=True)
    (wd / "filings.zip").write_bytes(data)
    fdir = wd / "filings"
    with zipfile.ZipFile(wd / "filings.zip") as zf:
        zf.extractall(fdir)
    htms = sorted(str(p) for p in fdir.iterdir() if p.suffix.lower() in (".htm", ".html"))
    manifest = (fdir / "manifest.csv").read_text(encoding="utf-8")
    # ADR 标定的第二个证人：年报封面 Section 12(b) 载明的比例（年报已在 filings 里，
    # 不另发请求）。认得出就与 raw 对拍，封面比例定案；认不出沿用上面的纯数字结果。
    # 两证人对不上又分不清哪边错时 _adr_cover_check 抛错——仍在判断层之前
    adr_cover = adr_basis_note = None
    annual = _annual_report_file(manifest)
    if annual and (fdir / annual).exists():
        try:
            parsed = parse_ads_ratio(cover_text((fdir / annual).read_text(
                encoding="utf-8", errors="replace")), ticker)
        except Exception as e:  # noqa: BLE001 —— 解析器的 bug 不许杀任务，退回纯数字结果
            parsed = None
            _note(job, f"年报封面的 ADS 比例没认出来（{e!r:.80}），改用市值反推")
        if parsed and _ADR_RATIO_MIN <= parsed[0] <= _ADR_RATIO_MAX:
            adr_cover = parsed[0]
            adr_multiple, adr_mismatch, adr_basis_note = _adr_cover_check(
                _adr_raw(price, mcap, shares_ord), adr_cover, shares_asof=shares_asof,
                shares_lag=shares_lag, data_latest=facts.get("data_latest"), quote=parsed[1])
    # ADR 等效股数：mcap ≈ price × shares。不取整到百万：NVR 只有 278 万股，取整会让每股差 7%
    shares = round(shares_ord / adr_multiple, 4)
    filed = list(csv.DictReader(io.StringIO(manifest)))
    latest_report = max((r.get("reportDate") or "" for r in filed), default="")
    pending_8k = next((r for r in filed if r["form"].startswith("8-K")), None)
    # 前瞻期推导必须用**定期报告**的报告期，混进公布日会把 NTM 窗口整体推错
    periodic_end = _periodic_end(filed)
    # 财年末取最新一期年度报表的期末日（standard/financials 都用 revenue_annual）
    fy_end = max(facts.get("revenue_annual") or {}, default="")
    # PENDING_10Q 时 ttm_revenue_override 会把 TTM 前滚一个季度，窗口跟着滚
    FWD = (fwd_window(periodic_end, fy_end, rolled_quarters=1 if pending_8k else 0)
           if periodic_end else None)
    # 期后 filing 索引（v4）：submissions 服务器本来就取过（company_info /
    # build_zip_latest），这里只再取一次清单、不下载文档。索引是辅助线索，
    # 任何失败降级为显式的"索引不可用"——绝不连累估值任务
    filing_idx, post_docs, recent = "", [], None
    if periodic_end:
        try:
            recent = await edgar.recent_filings(ticker, email)
            filing_idx = _postperiod_filing_index(recent, periodic_end)
        except Exception as e:  # noqa: BLE001 —— 线索取不到要说清原因，但不许杀任务
            filing_idx = (f"期后 filing 索引不可用（{type(e).__name__}: {e}），"
                          "按 MANIFEST 与 SECTIONS 摘录判断")
    if recent:
        try:
            post_docs = await asyncio.wait_for(
                postperiod_service.fetch(recent, int(info["cik"]), periodic_end, email), timeout=120)
        except Exception as e:  # noqa: BLE001 —— 同上：说清原因，不杀任务
            filing_idx += f"\n  （正文下载失败：{type(e).__name__}，只有索引）"
    # 分部申报（0023）：judgment 此前凭 SECTIONS 正文自拍 seg1_share，而它 >=0.85
    # 就会把 SOTP 腿踢出综合——注入发行人自己的分部营收结构当对照物。与 filing 索引
    # 同规格的降级：取不到就是 None（判断层照旧按 SECTIONS 判断、校验层不判罚），
    # 绝不连累估值任务。超时兜底：SEC 卡住不能拖死唯一的任务槽
    seg_facts = None
    try:
        seg_facts = _segment_facts(await asyncio.wait_for(
            asyncio.to_thread(build_segments, ticker, email, info["cik"], 3),
            timeout=240))
    except Exception as e:  # noqa: BLE001 —— 对照物缺失只降级为"不查"，不杀任务
        _note(job, f"没取到公司申报的分部数据（{e!r:.80}），主分部占比没有核对")

    job["step"] = "sections"
    # 全文另存一份给引擎核对战略持股金额的出处（摘录不全：2026-11-02 那批 7 笔持股只有
    # 3 笔的金额在摘录里，全文里 7 笔都有）
    await _run([PY, str(VAL / "extract_sections.py"), "--text-out", str(wd / "filings_text.json"),
                str(wd / "sections.json"), *htms], wd)
    sections = (wd / "sections.json").read_text(encoding="utf-8")
    # 期后 8-K 全文也进核对用的文本：期后追加投资的金额常常只写在那里
    late = {f"{ticker}_8-K_{d['date']}_post{i}": d["full"] for i, d in enumerate(post_docs)
            if d.get("full") and d["form"].startswith("8-K")}
    if late:
        _txt = wd / "filings_text.json"
        _txt.write_text(json.dumps(json.loads(_txt.read_text(encoding="utf-8")) | late,
                                   ensure_ascii=False), encoding="utf-8")

    job["step"] = "judgment"
    prompt_file = ("judgment_prompt_financials.md" if mode == "financials"
                   else "judgment_prompt.md")
    base_prompt = (VAL / prompt_file).read_text(encoding="utf-8")
    caliber = _share_caliber(adr_multiple, adr_mismatch, shares_asof, shares_lag,
                             facts.get("data_latest"), cover=adr_cover,
                             basis_note=adr_basis_note)
    if facts.get("currency", "USD") != "USD":
        caliber += (f"\n口径说明：申报货币 {facts['currency']}，FACTS 已按现汇 "
                    f"{facts.get('fx_to_usd', 1):.5f} 折算美元（恒定汇率）；"
                    "历史增长率不受影响，绝对值以美元理解。")
    # 营业利润推导回退（0021）：发行人停报 OperatingIncomeLoss、TTM 由
    # rev−cogs−rnd−sga 推得——判断层必须知道这个数不是申报值
    if (ttm.get("op_income") or {}).get("derived"):
        caliber += ("\n口径说明：TTM 营业利润为推导值（rev−cogs−rnd−sga，发行人已停报 "
                    "OperatingIncomeLoss），可能含未单列的摊销/重组项——"
                    "opm 假设须与 SECTIONS 利润表原文核对后再定。")
    # financials 模式的营收口径是 RevenuesNetOfInterestExpense（净息后总净收入），
    # 照抄 standard 的"营收"会让判断层去取利息总收入或非 GAAP 的"调整后净收入"
    fin = mode == "financials"
    rev_term = "TTM 总净收入（净利息收入+非息收入）" if fin else "TTM 营收"
    stale_days = 0
    if facts.get("data_latest"):
        stale_days = (date.today() - date.fromisoformat(facts["data_latest"])).days
        caliber += (f"\nXBRL 结构化数据最新期末为 {facts['data_latest']}；"
                    "若 SECTIONS 财报原文里有更新的季度数字，以原文为准做前瞻判断。")
    rev_end = ttm_end(ttm["revenue"]) or facts.get("data_latest")
    rebase = _rebase_reason(rev_end, periodic_end, stale_days, bool(pending_8k))
    if rebase in ("stale", "lag"):
        newer = f"，最新财报已到 {periodic_end}" if periodic_end > (rev_end or "") else "，数据已严重滞后"
        caliber += (f"\n⚠ FACTS 的 TTM 只到 {rev_end}{newer}：你必须按财报原文把 {rev_term} 滚到最新一期，"
                    "输出 ttm_revenue_override（$M）与 ttm_revenue_note"
                    "（公式=旧 TTM − 去年同期累计 + 今年累计，营收数看 channel=\"income\" 的摘录，写明每个数的出处"
                    + (f"；原文是 {facts['currency']}，按上面的汇率折成美元" if facts.get("currency", "USD") != "USD" else "")
                    + "），并把所有 g 锚定在该基准上——缺失会被拒绝重试。")
    undated = max((r.get("filingDate") or "" for r in filed
                   if r["form"] == "6-K" and not edgar.covers_quarter(r)), default="")
    if undated > periodic_end and not rebase:
        # 阿斯利康这类 6-K 的报告期填的是提交日，程序不知道它讲到哪一季，前瞻期只能跟着 TTM 走
        caliber += (f"\n⚠ {undated} 提交的 6-K 没有写明报告期，前瞻期仍从 {periodic_end or rev_end} 之后算起。"
                    "它若含更新一季的业绩，g 要按这个前瞻期给，并在 notes 里写明营收基准落后了几个季度。")
        _note(job, f"{undated} 提交的 6-K 没写明报告期，营收基准和前瞻期用的还是 {periodic_end or rev_end} 那一期")
    # mode 门禁已移除（2026-07-30）：PENDING_10Q 窗口正是为"10-Q 滞后业绩公布
    # 2-6 周"设计的，而那类发行人（银行/券商/fintech）全部走 financials——
    # 此前 financials 检测到 pending_8k 却拿不到指令，静默按上一季度基准估值
    if pending_8k:
        caliber += (
            f"\n⚠ PENDING_10Q：该公司 {pending_8k['filingDate']} 已公布业绩"
            "（SECTIONS 含其 8-K EX-99.1 新闻稿摘录，**未经审计、可能混非 GAAP"
            "口径**），但 10-Q 尚未提交——FACTS 的 XBRL/TTM 不含最新季度。你必须：\n"
            + (f"1) 前瞻判断（g/nm/信贷质量/指引）以新闻稿里的最新季度 **GAAP** 数字为准；\n"
               if fin else
               "1) 前瞻判断（g/opm/指引）以新闻稿里的最新季度 **GAAP** 数字为准；\n")
            + f"2) 用新闻稿计算真实 {rev_term}并输出 ttm_revenue_override（$M）与"
              " ttm_revenue_note（公式=旧TTM − 去年同季 + 本季，写明数字出处）"
              "——缺失会被拒绝重试；"
            + ("口径须与 FACTS 的总净收入一致：净利息收入（**已扣利息支出**）+ 非息收入，"
               "不是利息总收入，也不是新闻稿标题常用的『调整后净收入』/EBITDA 等非 GAAP 汇总；"
               "新闻稿若只突出非 GAAP 或分部数字，取 GAAP 利润表页的合计行；\n" if fin else "\n")
            + (f"3) 除{rev_term}基准外，勿把新闻稿数字与旧 XBRL 混算其他比率"
               "（TBV/ROTE 仍以 XBRL 时点的股东权益为准）；非 GAAP 数字仅作定性参考。"
               if fin else
               "3) 除营收基准外，勿把新闻稿数字与旧 XBRL 混算其他比率；"
               "非 GAAP 数字仅作定性参考。"))
    # 假设连续性（v2 起默认开启，2026-07-22）：无新证据不得改数、改数必须留痕，
    # 把运行间采样噪声（NVDA 实测三次 bear 综合 $29-$77）转化为可审计的假设变更记录。
    # 来源优先级：VALUATION_PREV_CONFIG 显式指定 > prev_configs/{ticker}.json 自动持久化。
    # VALUATION_NO_CONTINUITY=1 可整体关闭。失效触发器（自动作废 prev，本次独立重建）：
    #   1) 语义版本不符（v1 的倍数假设在 v2 联动约束下不可复用）
    #   2) 出现更新的报告期（新财报=新证据，禁止锚死在旧假设上——连续性最危险的
    #      失效模式就是财报后按构造低反应）
    #   3) 现价较上次运行变动 >15%（市场环境已变，倍数/wacc 假设需重估）
    #   4) ADR 折算口径变了（见 _prev_stale_reason）
    prev_section = ""
    if not os.environ.get("VALUATION_NO_CONTINUITY"):
        prev_path = os.environ.get("VALUATION_PREV_CONFIG") or str(PREV_DIR / f"{ticker}.json")
        if Path(prev_path).exists():
            try:
                prev = json.loads(Path(prev_path).read_text(encoding="utf-8"))
                stale = _prev_stale_reason(prev, ticker=ticker, mode=mode,
                                           latest_report=latest_report, price=price,
                                           judge=judge, adr_multiple=adr_multiple)
                if stale:
                    prev_section = (f"\n\n# 假设连续性说明\n上次运行（{prev.get('date')}）的假设"
                                    f"已失效：{stale}。本次独立重建全部假设。")
                else:
                    prev_core = _prev_core(prev)
                    prev_section = (
                        "\n\n# 上一次运行的假设（连续性基准）\n"
                        "连续性纪律：下面是上次运行的假设与理由。本次只在材料中出现**新证据**"
                        "（新财报数字、新指引、新风险披露）时才修改对应假设，并在 notes 里逐条说明"
                        "『相对上次的变更 + 依据的新证据』；没有新证据的假设保持上次原值。"
                        "事实类字段（adj_ni/net_cash）仍按本次最新财报独立计算，不受此约束。\n"
                        + json.dumps(prev_core, ensure_ascii=False, indent=1))
            except (ValueError, OSError, TypeError, KeyError):
                # 设计意图：基准文件任何读取/类型问题都降级为"忽略连续性"，绝不杀任务
                # （VALUATION_PREV_CONFIG 支持用户手工指定/编辑的文件）
                pass
    # 前瞻期是服务器算好的事实，不由判断层选——但必须显式告诉它窗口是哪一段，
    # 否则 g/opm/fwd_shares 会各自锚在不同的"下一财年"上（AMZN 实测三次裂成两种口径）。
    # g 分母在强制 override 场景切到 override（见 _fwd_meta docstring），和上面的注入、
    # 下面的拒收看的都是 rebase
    if rebase and mode == "standard":
        # override 会把营收基准前滚，而 TTM cfo/capex 还停在旧 XBRL 窗口（0019）：
        # 偏离 >10% 时校验层不再拿陈旧 FCF 率当 margins 锚，谷底下限与上界（0022 C2）
        # 都改锚历史中位——提前写进口径说明，判断层被拒时才知道锚为什么换了。
        # 自愿 override（rebase 为空时）在 prompt 期不可知，其换锚说明走拒绝文案
        # （margins 拒绝行点名上界/谷底锚，见 _validate_judgment），retry 仍是知情的
        caliber += ("\n口径说明：TTM 现金流（cfo/capex）口径滞后于 ttm_revenue_override"
                    "——override 偏离 FACTS 的 TTM 营收 >10% 时，margins 谷底下限"
                    "与上界（1.2×）自动改锚历史年度 FCF 利润率中位（见 FCF 利润率表）。")
    fwd_meta = _fwd_meta(FWD, force_override=bool(rebase))
    # 历史带锚注入（standard=NTM PE / financials=P/TBV，含 thin/缺席两种
    # 「本次无历史锚」告知）——文案构造抽成 _band_meta 纯函数，缺席分支可单测
    band_meta = _band_meta(mode, facts)
    # Rule of 40（fetch_facts 计算）：营收增速+利润率，「高倍数值不值得给」的对照
    # 标尺——分数高支撑倍数带上沿，分数低而倍数高 = 增速在烧钱换。给判断层做
    # pe/g 组合合理性的参照，不是硬规则（校验层不执法）。
    ro40_meta = ""
    _r40 = facts.get("rule_of_40") or {}
    if mode == "standard" and (_r40.get("score_op") is not None
                               or _r40.get("score_fcf") is not None):
        ro40_meta = (
            "\nRule of 40（TTM）：营收增速 " + f"{_r40.get('rev_g_ttm', 0):+.1%}"
            + (f" + 营业利润率 {_r40.get('opm_ttm', 0):.1%} = {_r40['score_op']:.0f} 分"
               if _r40.get("score_op") is not None else "（营业利润无数据，OP 口径缺）")
            + (f"；FCF 口径 {_r40['score_fcf']:.0f} 分" if _r40.get("score_fcf") is not None else "")
            + (f"（剔 SBC 后 {_r40['score_fcf_ex_sbc']:.0f} 分，SBC 占营收 "
               f"{_r40['sbc_margin_ttm']:.1%}）" if _r40.get("score_fcf_ex_sbc") is not None else "")
            + (f"\n  ⚠ 口径注意：{_r40['caliber_note']}" if _r40.get("caliber_note") else "")
            + "\n  ← 软件/平台类 >40 算优秀。用作 pe/g 组合合理性的对照：分数低于 40"
              " 而你给的目标倍数落在历史带上沿时，rationale.pe 里要说清为什么。")
    # 期后 filing 索引紧跟 MANIFEST：它回答的是检查清单 #3「报告期之后发生了什么」，
    # 与 MANIFEST（报告期内的财报）正好衔接
    filing_meta = ""
    if filing_idx:
        filing_meta = (
            f"# 报告期后 filing 索引（服务器实查 EDGAR：报告期 {periodic_end} 之后"
            "提交的 424B*/S-*/8-K/SC 13*/SCHEDULE 13*/10-*）\n"
            f"{filing_idx}\n"
            "  ← post_period_capital_events 的核对以此为线索（增发/发债→424B/8-K "
            "Item 1.01/3.02，回购/分红宣告→8-K Item 8.01 或新闻稿）；"
            "索引只是线索，金额与性质仍须回到原文\n\n"
            + postperiod_service.section(post_docs))
    prompt = (f"{base_prompt}\n\n# 服务器注入的元数据（不要输出这些字段）\n"
              f"ticker={ticker} name={info['name']} date={today} price={price:.2f} "
              f"mcap={mcap/1e6:,.0f}M$ shares={shares:.6g}M股{fwd_meta}{band_meta}{ro40_meta}{caliber}\n\n"
              f"# FACTS（SEC XBRL）\n{_compact_facts(facts)}\n\n"
              f"# MANIFEST（本次分析的财报文件）\n{manifest}\n\n"
              f"{filing_meta}"
              # 分部对照（0023）紧邻 SECTIONS：判断层做 seg1/seg2/seg1_share 时
              # 两边要能对照着看——发行人的 XBRL 申报 vs 财报正文的分部表
              + (_segment_lines(seg_facts) if mode == "standard" else "")
              + f"# SECTIONS（财报关键章节摘录 JSON）\n{sections}{prev_section}\n")
    # v2 一致性规则的事实输入：情景 EPS 用的营收基准与 TTM FCF 利润率
    rev0_m = ttm["revenue"]["value"] / 1e6
    fcfm = None
    if mode == "standard":
        fcfm = (ttm["cfo"]["value"] - ttm["capex"]["value"]) / ttm["revenue"]["value"]
    # 负/近零 TTM FCF 时 margins 谷底/上界护栏的备用锚：历史年度 FCF 利润率中位。
    # 实现抽到 _hist_fcfm_median（0022 C4）——check_configs 回归工具与产线同源。
    hist_fcfm = _hist_fcfm_median(facts)

    def _check(j: dict) -> None:
        """判断层输出的全部硬校验，首轮和复审共用——两边各写一份时漏改过。"""
        _validate_judgment(j, mode,
                           rev0=float(j.get("ttm_revenue_override") or rev0_m),
                           # override 偏离旧 TTM >10% 时现金流锚已过期，
                           # 传 None 让谷底下限落回历史中位（0019）
                           fcf_margin=_fcfm_for_validation(fcfm, j.get("ttm_revenue_override"), rev0_m),
                           band=facts.get("pe_band"),
                           hist_fcf_margin=hist_fcfm,
                           seg_facts=seg_facts)      # 分部对照闸（0023）
        check_scale(j, shares=(shares, mcap / price / 1e6), ttm_rev=rev0_m,
                    fx=facts.get("fx_to_usd") or 1.0)
        # FACTS 的 TTM 不是最近十二个月时，没有原文重锚会让全部情景锚在旧营收上。
        # 条件和上面往 prompt 里写要求的是同一个 rebase：不许出现「没要求却拒收」
        if rebase and not j.get("ttm_revenue_override"):
            raise ValueError(
                ("PENDING_10Q：业绩新闻稿已在 SECTIONS，" if rebase == "pending"
                 else f"XBRL 数据滞后（TTM 只到 {rev_end}）：")
                + f"必须按财报原文提供 ttm_revenue_override（{rev_term} $M）与 ttm_revenue_note")

    judgment = None
    last_err = ""
    last_raw = ""
    for attempt in range(2):
        # v2：retry 必须带上次完整输出——只回传错误文本会让每轮变成独立重采样，
        # 模型看不到自己上次给了什么就谈不上"最小修改"，漂移会从 retry 通道漏回来
        if not last_err:
            p = prompt
        else:
            p = (prompt + "\n\n# 你上一次的输出（在此基础上最小修改，其余字段保持原值）\n"
                 + last_raw
                 + f"\n\n# 上次输出被拒绝，原因\n{last_err}\n只修正违规字段后重新输出完整 JSON。")
        raw = await _claude(p)
        try:
            judgment = _parse_json(raw)
            _check(judgment)
            break
        except (ValueError, json.JSONDecodeError, TypeError, KeyError,
                ZeroDivisionError) as e:
            # TypeError/KeyError/ZeroDivisionError：LLM 把数字写成字符串、scenarios
            # 不是对象、fwd_shares=0 等畸形输出，同样应该带着原因重试而不是让任务崩掉
            last_err = repr(e)
            last_raw = raw
            judgment = None
    if judgment is None:
        raise RuntimeError(f"判断层输出两次校验失败：{last_err}")

    # semantics_version=4（2026-09-06）：v3 的 PE 锚之上，服务器前置注入十年
    # FCF 利润率锚表、OI&E 组件+税前−营业利润残差行、期后 filing 索引——终值
    # margins 与 other_income 的锚从"判断层徒手拼"变成"服务器实算注入"，锚的
    # 来源改变 = 语义改变，与 v2→v3 的隔离理由同构（v3 =纳入判断层 PE 锚，
    # 2026-08-14）。锚前样本与锚后样本混在趋势视图里聚合会把语义变化读成基本面
    # 修正，必须靠版本号隔开。仅描述 standard 模式（financials 走 fin v3：跨情景
    # 排序 + 亏损协议，见 _validate_judgment_financials 与 engine fin 分支注释）。
    # manifest_latest 直接进 cfg：bundle 里的 config_假设留档.json 与自动锚同源，
    # 显式 VALUATION_PREV_CONFIG 指向 bundle config 时报告期失效触发器才有指纹可查
    def _build_cfg(j: dict) -> dict:
        """判断层输出 + 服务器注入的事实 -> engine 的 config。

        必须是**唯一**的 cfg 构造点：此前首轮与经济复审重试各写了一份等价的
        dict(...)，2026-08-06 给首轮加 fwd_label 注入时漏了重试那份，走复审
        路径的运行直接 KeyError 崩在 engine.py:250（AMZN 实测 3 次中 1 次）。
        """
        c = dict(j, ticker=ticker, name=info["name"], date=today,
                 price=round(price, 2), mcap=round(mcap / 1e6), shares=shares,
                 mode=mode, adr_multiple=adr_multiple,
                 currency=facts.get("currency", "USD"),
                 semantics_version=5 if mode == "standard" else 4,
                 manifest_latest=latest_report, judge=judge, report_end=periodic_end or None,
                 # PENDING_10Q 标记进 cfg：engine 据此把 vintage 归档键前滚到 8-K
                 # 覆盖的季度（fwd_window 已 +3 个月），否则这次运行会归进旧
                 # report_end 的格子，趋势视图把"最新业绩下的估值"错当旧季度样本
                 pending_10q=bool(pending_8k))
        # 发行人分部营收集中度（0023）：引擎据此对 seg1_share 的利润集中度声明
        # 打全局黄旗。同 share_count_mismatch 的摆法——只在拿到对照物时写键
        if seg_facts:
            c["segment_revenue_share"] = round(seg_facts["top_share"], 4)
            c["segment_count"] = seg_facts["n"]
        # ADR 标定回退（0018）留下的股数口径失配：引擎据此打全局黄旗。只在失配时
        # 写键——不给历史 config 无端加一个恒 null 字段
        if adr_mismatch is not None:
            c["share_count_mismatch"] = round(adr_mismatch, 4)
        # 年报封面与 XBRL 股数的口径断层（拆股倍数 / XBRL 股数陈旧）：同上，引擎打全局黄旗
        if adr_basis_note:
            c["share_basis_note"] = adr_basis_note
        # fwd_label 是可由 report_end 纯日期推导的事实，与 price/shares 同类：
        # 在此**覆盖**判断层的输出，让"选错财年"这个失败模式从构造上不存在。
        # 判断层若仍输出了该字段，静默被盖掉即可——prompt 已明确要求不要输出。
        # 兜底分支不可省：字段已从判断层 schema 移除，服务器再不给就没人给了，
        # engine 无条件读 cfg["fwd_label"]，缺失即崩。
        if FWD:
            c["fwd_label"] = FWD["label"]
            c["fwd_window"] = {k: FWD[k] for k in ("start", "end", "straddle", "aligned")}
        else:
            c["fwd_label"] = "NTM（起点未知：manifest 无定期报告期）"
        return c

    cfg = _build_cfg(judgment)
    # ---- v2 经济合理性复审：engine 干跑一次，red 红旗（假设可修复类）打回判断层
    # 至多一次；复审仍越界则带红旗出报告（fail loud，不 fail hard——红旗区会显示）。
    # 总 claude 调用 <= 3（schema retry 1 + 经济复审 1）。诊断只读 engine 输出的
    # valuation.json，服务层绝不自行重算 DCF 量。
    for gate_attempt in range(2):
        (wd / f"config_attempt{gate_attempt}.json").write_text(
            json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        (wd / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=1),
                                        encoding="utf-8")
        job["step"] = "engine"
        # sections.json 作为第五个参数传给引擎（0025）：此前摘录只喂 prompt，
        # 引擎看不到原文，于是 accounting_estimate_changes 这类必填字段只能查
        # 形状、无法与披露对账（写 [] 永远能过）。参数可选，老调用点不受影响。
        await _run([PY, str(VAL / "engine.py"), str(wd / "config.json"), str(wd / "facts.json"),
                    str(wd / "valuation.json"), str(fdir / "manifest.csv"),
                    str(wd / "sections.json"), str(wd / "filings_text.json")], wd)
        val = json.loads((wd / "valuation.json").read_text(encoding="utf-8"))
        # 全局通道（0015）一并计入：按构造它今天只有 yellow（vintage/带滞后都是
        # 数据事实），但 red 统计漏一个通道 = 未来某个全局 red 会静默放行连续性锚
        reds = ([f"[全局] {msg}" for lv, msg in val.get("warnings_global") or []
                 if lv == "red"]
                + [f"[{sc}] {msg}" for sc in ("bear", "base", "bull")
                   for lv, msg in (val["scenarios"].get(sc) or {}).get("warnings", [])
                   if lv == "red"])
        if not reds or gate_attempt == 1 or mode != "standard":
            if reds:
                _note(job, f"还有 {len(reds)} 项红旗没解决，对应情景的数字要打折看（见报告摘要）")
            break
        job["step"] = "review"
        try:
            revised = _parse_json(await _claude(_review_prompt(prompt, judgment, reds)))
            _check(revised)
            judgment = revised
            cfg = _build_cfg(judgment)
        except (ValueError, json.JSONDecodeError, TypeError, KeyError,
                ZeroDivisionError, RuntimeError) as e:
            # 复审输出不合格：保留原假设出报告，红旗如实展示——绝不静默吞掉
            _note(job, f"引擎查出红旗后请模型改了一次，改出来的没通过校验（{e!r:.120}），"
                       "报告用的是原来的假设，红旗还在")
            break

    job["step"] = "report"
    xlsx = wd / f"{ticker}_valuation_{today}.xlsx"
    await _run([PY, str(VAL / "build_report.py"), str(wd / "valuation.json"), str(xlsx)], wd)

    job["step"] = "verify"
    await _run([PY, str(VAL / "verify_report.py"), str(wd / "valuation.json"), str(xlsx)], wd, 600)

    # 连续性锚持久化：gate 与写盘见 _persist_prev_config（2026-09-06 起 financials
    # 一并持久化——此前写路径挂 mode 门禁，fin 的自动连续性结构上是 no-op）。
    # 必须在复核之后：复核没过的假设存成基准，重跑会被要求沿用同一组数，接着失败
    _persist_prev_config(ticker, cfg, reds, latest_report)

    job["step"] = "bundle"
    bundle = wd / f"{ticker}_valuation_bundle_{today}.zip"
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in fdir.iterdir():
            zf.write(p, p.name)
        zf.write(xlsx, xlsx.name)
        zf.write(wd / "config.json", "config_假设留档.json")
        # compare.py 的输入就是 valuation.json——不打包它，跨期对比就没有可分发的输入
        zf.write(wd / "valuation.json", "valuation.json")
    val = json.loads((wd / "valuation.json").read_text(encoding="utf-8"))

    # vintage 归档（trend.py 的数据源）：按**报告期**存快照，同一报告期的多次运行
    # 追加为多个样本——组内离散就是判断层噪声的直接估计，趋势视图靠它把"新财报导致
    # 的变化"和"运行间抖动"分开。与 PREV_DIR 不同的是带红旗的运行这里照存（打
    # gate_clean 标记，读取侧默认排除）：直接丢弃会让样本有偏，坏假设往往偏向同一侧。
    # 归档失败绝不能连累已经跑完的报告——包在 try 里，只在 detail 留痕。
    try:
        if str(VAL) not in sys.path:
            sys.path.insert(0, str(VAL))
        import vintages
        vintages.record(val, gate_clean=not reds)
    except Exception as e:  # noqa: BLE001
        _note(job, f"这次的结果没能存进历史对比（{e!r:.120}），报告不受影响")

    # trading_range 走独立字段而非塞进 summary：前端 Object.entries(summary) 按
    # "情景名 $blend（upside%）"渲染，混入结构不同的键会渲染出 undefined。
    # 区间缺席时 trading_range_note 说明原因（见 _trading_range_payload）
    _trp, _trn = _trading_range_payload(mode, facts, val)
    job.update(status="done", step="done", result=str(bundle),
               summary={k: dict(blend=v["blend"], upside=v["upside"])
                        for k, v in val["scenarios"].items()},
               trading_range=_trp, trading_range_note=_trn)


async def _run_job(job_id: str, ticker: str, email: str, choice: dict | None = None) -> None:
    global _running
    job = _jobs[job_id]
    try:
        await _pipeline(job, ticker, email, choice)
    except Exception as e:  # noqa: BLE001 —— 任何一步失败都要报给前端
        # 有的异常没有文字（TimeoutError），只剩类型名也比空白强
        job.update(status="failed", error=f"[{STEP_LABELS.get(job.get('step'), job.get('step'))}] "
                                          f"{str(e) or type(e).__name__}")
        # error_kind 让前端能给出「登录」按钮而不是只显示一段无从下手的红字
        if isinstance(e, JudgmentAuthError):
            job["error_kind"] = "auth"
    finally:
        _running = False
        valuation_online.release()


@router.post("/api/valuation")
async def create_valuation(req: ValuationRequest, request: Request):
    global _running
    judge_settings.may_use(request)
    ticker = req.ticker.strip().upper()
    if not re.match(r"^[A-Z.\-]{1,10}$", ticker):
        raise edgar.EdgarError(400, "股票代码格式不对")
    online = valuation_online.enabled()
    choice = judge_settings.from_visitor(req.provider, req.model, req.api_key) if online else None
    who = valuation_online.owner(choice) if online else ""
    if _running:
        # 刷新过页面的，再点一次就接着看原来那个，不用等它跑完
        jid, job = next(((i, j) for i, j in _jobs.items() if j.get("status") == "running"), (None, {}))
        if jid and job.get("ticker") == ticker and job.get("owner", "") == who:
            return {"job_id": jid, "resumed": True}
        raise edgar.EdgarError(409, f"{job.get('ticker') or '另一只股票'} 的估值还在跑，请等它完成")
    if online:
        done = None if req.again else valuation_online.finished_today(_jobs, ticker, who)
        if done:
            return {"job_id": done, "earlier": time.strftime("%H:%M", time.localtime(_jobs[done]["created"]))}
    email = edgar.contact_email()
    _cleanup_jobs()
    if online:
        valuation_online.hold()
    job_id = uuid.uuid4().hex[:12]
    wd = JOBS / f"{ticker}_{job_id}"
    try:
        wd.mkdir(parents=True, exist_ok=True)
    except OSError:
        valuation_online.release()
        raise
    _jobs[job_id] = dict(status="running", step="facts", ticker=ticker, dir=str(wd),
                         created=time.time(), owner=who)
    _running = True
    task = asyncio.get_running_loop().create_task(_run_job(job_id, ticker, email, choice))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return {"job_id": job_id}


@router.get("/api/valuation/auth")
async def valuation_auth():
    """判断层登录状态。前端在弹出登录窗口后轮询它，登录完成即可重试。"""
    # 自定义命令模式（0016）：判断层不经本机 claude CLI，本机凭证状态与任务无关。
    # 不给 cli/can_popup——「登录」按钮在这个模式下什么也修不了
    if os.environ.get("VALUATION_JUDGMENT_CMD"):
        return {"ok": True, "reason": "判断层=自定义命令（VALUATION_JUDGMENT_CMD），无需本机登录",
                "cli": None, "can_popup": False}
    if not _uses_cli():
        return {"ok": not judge_settings.problem(),
                "reason": judge_settings.problem() or f"判断层={judge_settings.label()}",
                "cli": None, "can_popup": False}
    st = _auth_state()
    try:
        st["cli"] = _find_claude()
    except RuntimeError as e:
        st = {"ok": False, "reason": str(e), "cli": None}
    st["can_popup"] = bool(st.get("cli")) and _login_argv() is not None
    return st


@router.post("/api/valuation/login")
async def valuation_login(request: Request):
    """在本机弹出一个交互式终端跑 `claude /login`。

    只能这样做：`claude -p` 是无头模式，登录本身是交互流程（要开浏览器做 OAuth
    并回填），没法在无头子进程里完成。所以"弹窗登录"= 起一个真终端窗口交给用户，
    登录完成后前端轮询 /api/valuation/auth 转绿即可重试。
    命令写死，不接受任何请求参数。
    """
    judge_settings.local_only(request)
    argv = _login_argv()
    if argv is None:
        raise edgar.EdgarError(
            501, "本平台无法自动弹出终端，请手动开一个终端运行： claude /login")
    try:
        # 不等它结束：这个终端窗口会一直开着直到用户登录完
        await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    except OSError as e:
        raise edgar.EdgarError(500, f"启动登录终端失败：{e}") from e
    return {"started": True,
            "hint": "已弹出终端窗口，在其中完成登录后回到本页点「重试」"}


@router.get("/api/valuation/{job_id}")
async def valuation_status(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        raise edgar.EdgarError(404, "任务不存在")
    return {k: v for k, v in job.items() if k not in ("dir", "created", "owner")} | {
        "step_label": STEP_LABELS.get(job["step"], job["step"])}


@router.get("/api/valuation/{job_id}/result")
async def valuation_result(job_id: str):
    job = _jobs.get(job_id)
    if not job or job.get("status") != "done":
        raise edgar.EdgarError(404, "报告尚未生成")
    path = Path(job["result"])
    return FileResponse(path, media_type="application/zip", filename=path.name)
