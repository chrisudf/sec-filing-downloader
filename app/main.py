"""FastAPI 入口：两个 API + 静态前端。"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.core import edgar
from app.core.body_limit import BodyLimit

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 手机推送的轮询：MOBILE_PUSH=1 才起，默认什么都不做（见 app/mobile/push.py）
    from app.mobile import alerts as mobile_alerts
    from app.mobile import history as mobile_history
    from app.mobile import push as mobile_push
    task = mobile_push.start()
    # 盘中提醒（价格提醒、现价进价值区）：MOBILE_PUSH=1 而且 MOBILE_ALERTS=1 才起（见 mobile_alerts）
    alerts = mobile_alerts.start()
    # 动态页的历史：scanner 每次覆盖 latest-*.json，这里每两分钟看一眼、留一份精简的（见 mobile_history）
    history = mobile_history.start()
    # 财报速看的轮询：MOBILE_EARNINGS=1 才起（见 app/mobile/earnings.py）
    from app.mobile import earnings as mobile_earnings
    earnings_task = mobile_earnings.start()
    try:
        yield
    finally:
        await mobile_earnings.stop(earnings_task)
        await mobile_push.stop(task)
        await mobile_alerts.stop(alerts)
        await mobile_history.stop(history)
        from app.mobile import stream as mobile_stream
        await mobile_stream.hub.stop()


app = FastAPI(title="SEC Filing Downloader", version="0.1.0", lifespan=lifespan)


class DownloadRequest(BaseModel):
    ticker: str
    report_types: list[str]  # "quarterly" 和/或 "annual"
    mode: str = "latest"  # "latest"=每类取最新 N 份；"range"=按季度区间
    latest_count: int = Field(default=1, ge=1, le=5)
    start_year: int | None = Field(default=None, ge=1994, le=2100)
    start_quarter: int | None = Field(default=None, ge=1, le=4)
    to_latest: bool = True
    end_year: int | None = Field(default=None, ge=1994, le=2100)
    end_quarter: int | None = Field(default=None, ge=1, le=4)


@app.exception_handler(edgar.EdgarError)
async def edgar_error_handler(_: Request, exc: edgar.EdgarError) -> JSONResponse:
    content = {"detail": exc.msg}
    if exc.code:
        content["code"] = exc.code
    return JSONResponse(status_code=exc.status, content=content)


@app.exception_handler(RequestValidationError)
async def bad_request_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    """参数不对回 422。和框架自带的一样，只是不把对方发来的值抄回去：里面有密码；NaN、孤立代理字符
    也写不进 JSON，会变成 500。"""
    return JSONResponse(status_code=422, content={"detail": [
        {k: e[k] for k in ("type", "loc", "msg") if k in e} for e in exc.errors()]})


@app.exception_handler(httpx.HTTPError)
async def upstream_error_handler(request: Request, exc: httpx.HTTPError) -> JSONResponse:
    """去 SEC 等上游的请求出错、又没有别处接住：回一句能看懂的，日志里留下原因。"""
    logging.getLogger("app").warning("上游请求失败 %s: %r", request.url.path, exc, exc_info=exc)
    return await edgar_error_handler(request, edgar.upstream_error(exc))


@app.get("/api/company/{ticker}")
async def company(ticker: str):
    return await edgar.company_info(ticker, edgar.contact_email())


@app.post("/api/download")
async def download(req: DownloadRequest) -> Response:
    email = edgar.contact_email()
    form_groups: list[tuple[str, ...]] = []
    short = ""
    if "quarterly" in req.report_types:
        form_groups.append(edgar.QUARTER_FORMS)
    if "annual" in req.report_types:
        form_groups.append(edgar.ANNUAL_FORMS)
    if not form_groups:
        raise edgar.EdgarError(400, "请至少选择一种下载类型")

    ticker = req.ticker.strip().upper()

    if req.mode == "latest":
        data, counts = await edgar.build_zip_latest(
            ticker, email, form_groups, req.latest_count
        )
        # 上市不久的公司凑不够：annual=1 = 年报只找到 1 份（响应头只能放英文）
        short = ",".join(f"{'quarterly' if g is edgar.QUARTER_FORMS else 'annual'}={n}"
                         for g, n in zip(form_groups, counts["found"]) if n < req.latest_count)
        filename = f"{ticker}_latest{req.latest_count}.zip"
    else:
        if req.start_year is None or req.start_quarter is None:
            raise edgar.EdgarError(400, "自定义范围模式需要提供开始年份和季度")
        forms = [f for group in form_groups for f in group]
        dstart = edgar.quarter_start(req.start_year, req.start_quarter)
        if req.to_latest or req.end_year is None:
            dend = date.today()
        else:
            dend = edgar.quarter_end(req.end_year, req.end_quarter or 4)
        if dend < dstart:
            raise edgar.EdgarError(400, "结束时间早于开始时间")
        data, counts = await edgar.build_zip(ticker, email, forms, dstart, dend)
        filename = f"{ticker}_filings_{dstart:%Y%m%d}-{dend:%Y%m%d}.zip"
    return Response(
        content=data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-File-Count": str(counts["files"]),
            "X-Filing-Count": str(counts["filings"]),
            "X-Skipped-Count": str(counts["skipped"]),
            "X-Short": short,
            "Access-Control-Expose-Headers": "X-File-Count, X-Filing-Count, X-Skipped-Count, X-Short",
        },
    )


# 估值太占内存时，线上可以用它关掉（线上和本机的差别见 app/services/valuation_online.py）。
# SEC_DISABLE_VALUATION=1 时不注册估值路由，首页据 /api/features 隐藏入口
VALUATION_ENABLED = os.environ.get("SEC_DISABLE_VALUATION", "").strip().lower() not in (
    "1", "true", "yes")


@app.get("/api/features")
async def features():
    return {"valuation": VALUATION_ENABLED, "max_files": edgar.MAX_FILES}


from app.services import financials_service  # noqa: E402 —— 需在静态挂载前注册路由
from app.services import backlog_service  # noqa: E402
from app.services import segments_service  # noqa: E402
from app.services import pe_rank_service  # noqa: E402
from app.services import insider_service  # noqa: E402
from app.services import offering_service  # noqa: E402
from app.services import ticker_card_service  # noqa: E402
from app.mobile import api as mobile_api  # noqa: E402
from app.mobile import legal as mobile_legal  # noqa: E402
from app.mobile import earnings as mobile_earnings  # noqa: E402

if VALUATION_ENABLED:
    from app.services import judge_settings, valuation_service  # noqa: E402
    # 先于估值路由：/api/valuation/{job_id} 会把 settings 当成任务号
    app.include_router(judge_settings.router)
    app.include_router(valuation_service.router)
app.include_router(financials_service.router)
app.include_router(segments_service.router)
app.include_router(backlog_service.router)
app.include_router(pe_rank_service.router)
app.include_router(insider_service.router)
app.include_router(offering_service.router)
app.include_router(ticker_card_service.router)
app.include_router(mobile_api.router)
app.include_router(mobile_legal.router)
app.include_router(mobile_earnings.router)

# 加在 CORS 之前（= 在它里层）：回 413 时跨域头照样有
app.add_middleware(BodyLimit)

# 手机 app 本身不受 CORS 限制；只有用浏览器调试 app 的网页版 (expo start --web) 时才需要。
# 逗号分隔的来源，默认不开。
_cors = [o.strip() for o in os.environ.get("MOBILE_CORS_ORIGINS", "").split(",") if o.strip()]
if _cors:
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(CORSMiddleware, allow_origins=_cors, allow_methods=["*"],
                       allow_headers=["Authorization", "Content-Type"])

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class RevalidatedStaticFiles(StaticFiles):
    """静态文件每次先向服务器核对再用（no-cache = 可以存，用前必须核对）。
    不写 Cache-Control 时浏览器按 Last-Modified 自己估有效期：部署后新 HTML 配旧 JS，
    要强制刷新才对（2026-12-17 watchlist 页）。没变的文件回 304，不重传。"""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/", RevalidatedStaticFiles(directory=str(STATIC_DIR), html=True), name="static")
