"""版本化 JSON API ``/api/v1``（v1.5.2，ADR-14 补充）。

与 HTML 页面共用同一套鉴权中间件（bearer / cookie）；cookie 模式下的状态变更请求须带
``X-CSRF-Token``（与 ``bacmap_csrf`` cookie 一致）且同源。错误统一为
``{"code": "validation_error|not_found|conflict", "error": "..."}``。

该 API 是可信界面（持有 Web 令牌即操作员），不得把令牌交给外部 Harness——Harness 只走
MCP（ADR-21）。事件流 SSE 支持 ``Last-Event-ID`` 续传；事件不是真相，断线后以查询恢复。

子模块划分（保持同包 ``bacmap.interfaces.web``，本模块为薄编排门面与兼容 re-export）：
- ``_api_common``：Pydantic 请求体、登录限流包装、审计与分页边界辅助；
- ``_api_auth_users``：登录/登出/鉴权状态与管理员账号/API 令牌管理；
- ``_api_meta``：能力清单、样本目录、物种汇总、概览统计与全站检索；
- ``_api_selection``：分析数据库/面板配置、gside/gmlst 状态与后台安装任务；
- ``_api_tasks_plans``：任务、记录、版本化计划与事件/SSE 流；
- ``_api_identity_evidence``：specimen/isolate 身份模型、运行/GOM 证据与 SNV 预警。
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from bacmap.application.errors import ApplicationError
from bacmap.application.plans import PlanService
from bacmap.interfaces.views import (
    isolate_detail,
    sample_detail,
    sample_rows,
    specimen_detail,
)
from bacmap.interfaces.web._api_auth_users import _auth_routes, _user_routes
from bacmap.interfaces.web._api_common import (
    _API_ERROR_CODES,
    _LOGIN_MAX_FAILURES,
    _LOGIN_MAX_KEYS,
    _LOGIN_WINDOW_S,
    _SQLITE_INT64_MAX,
    _SSE_MAX_S,
    _STATUS,
    API_VERSION,
    ApprovalBody,
    ConfirmBody,
    LoginBody,
    RecordBody,
    RejectBody,
    SelectionUpdateBody,
    SpecimenAssignBody,
    SpecimenDeleteBody,
    TaskSubmitBody,
    TokenCreateBody,
    UserCreateBody,
    UserDisabledBody,
    UserPasswordBody,
    UserRoleBody,
    _api_error_code,
    _audit,
    _clamp_int64,
    _clamp_int64_req,
    _clear_login_failures,
    _gvixb_sample_links,
    _is_api_path,
    _limit,
    _login_blocked,
    _login_failures,
    _login_key,
    _login_try_begin,
    _offset,
    _personal_login,
    _record_login_failure,
    _reject_bool_int,
    _require_csrf,
    _user_payload,
)
from bacmap.interfaces.web._api_identity_evidence import (
    _evidence_routes,
    _identity_routes,
    _snv_routes,
)
from bacmap.interfaces.web._api_meta import _meta_routes
from bacmap.interfaces.web._api_selection import _selection_routes
from bacmap.interfaces.web._api_tasks_plans import (
    _chat_message_visible,
    _event_routes,
    _plan_routes,
    _record_routes,
    _row_to_event_dict,
    _task_routes,
)
from bacmap.interfaces.web.api_research import register_research_routes
from bacmap.interfaces.web.curate import build_curate_routes
from bacmap.interfaces.web.imports import build_import_routes
from bacmap.interfaces.web.sample_sheets import build_sample_sheet_routes
from bacmap.interfaces.web.wetlab import build_wetlab_routes
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tasks.events import EventLog

logger = logging.getLogger(__name__)
_SSE_POLL_S = 1.0

__all__ = [
    "API_VERSION",
    "_API_ERROR_CODES",
    "_LOGIN_MAX_FAILURES",
    "_LOGIN_MAX_KEYS",
    "_LOGIN_WINDOW_S",
    "_SQLITE_INT64_MAX",
    "_SSE_MAX_S",
    "_SSE_POLL_S",
    "_STATUS",
    "ApprovalBody",
    "ConfirmBody",
    "LoginBody",
    "RecordBody",
    "RejectBody",
    "SelectionUpdateBody",
    "SpecimenAssignBody",
    "SpecimenDeleteBody",
    "TaskSubmitBody",
    "TokenCreateBody",
    "UserCreateBody",
    "UserDisabledBody",
    "UserPasswordBody",
    "UserRoleBody",
    "_api_error_code",
    "_audit",
    "_auth_routes",
    "_chat_message_visible",
    "_clamp_int64",
    "_clamp_int64_req",
    "_clear_login_failures",
    "_event_routes",
    "_evidence_routes",
    "_gvixb_sample_links",
    "_identity_routes",
    "_is_api_path",
    "_limit",
    "_login_blocked",
    "_login_failures",
    "_login_key",
    "_login_try_begin",
    "_meta_routes",
    "_offset",
    "_personal_login",
    "_plan_routes",
    "_record_login_failure",
    "_record_routes",
    "_reject_bool_int",
    "_require_csrf",
    "_row_to_event_dict",
    "_selection_routes",
    "_snv_routes",
    "_task_routes",
    "_user_payload",
    "_user_routes",
    "build_api_routes",
    "isolate_detail",
    "sample_detail",
    "sample_rows",
    "specimen_detail",
]


def build_api_routes(app: FastAPI, engine: DbosTaskEngine) -> None:
    router = APIRouter(prefix="/api/v1")

    @app.exception_handler(ApplicationError)
    def _app_error(request: Request, exc: ApplicationError) -> JSONResponse:
        return JSONResponse(exc.to_dict(), status_code=_STATUS.get(exc.code.value, 400))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        if _is_api_path(request):
            detail = exc.detail
            error = (
                detail
                if isinstance(detail, str)
                else json.dumps(jsonable_encoder(detail), ensure_ascii=False)
            )
            return JSONResponse(
                {"code": _api_error_code(exc.status_code), "error": error},
                status_code=exc.status_code,
                headers=exc.headers,
            )
        return JSONResponse(
            {"detail": jsonable_encoder(exc.detail)},
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = exc.errors()
        if not _is_api_path(request):
            return JSONResponse(
                {"detail": jsonable_encoder(errors)}, status_code=422
            )
        messages: list[str] = []
        for item in errors[:10]:
            location = ".".join(str(part) for part in item.get("loc", ())) or "body"
            messages.append(f"{location}: {item.get('msg', 'invalid')}")
        return JSONResponse(
            {
                "code": "validation_error",
                "error": "Invalid request"
                + (": " + "; ".join(messages) if messages else ""),
            },
            status_code=422,
        )

    _meta_routes(
        router,
        engine,
        sample_rows_fn=lambda eng: sample_rows(eng),
        sample_detail_fn=lambda home, sid: sample_detail(home, sid),
    )
    _auth_routes(router)
    _user_routes(router)
    _selection_routes(router, engine)
    _task_routes(router, engine)
    _record_routes(router, engine)
    _plan_routes(router, PlanService(engine, engine.db))
    _event_routes(
        router,
        engine,
        EventLog(engine.db),
        sse_poll_s_fn=lambda: _SSE_POLL_S,
    )
    _evidence_routes(router, engine)
    _snv_routes(router, engine)
    from bacmap.interfaces.web.trace import build_trace_routes

    build_trace_routes(router, engine)
    from bacmap.interfaces.web.pipelines import build_pipeline_routes

    build_pipeline_routes(router, engine)
    _identity_routes(
        router,
        engine,
        specimen_detail_fn=lambda home, sid: specimen_detail(home, sid),
        isolate_detail_fn=lambda home, iid: isolate_detail(home, iid),
    )
    build_import_routes(router, engine)
    build_sample_sheet_routes(router, engine)
    build_wetlab_routes(router, engine)
    build_curate_routes(router, engine)
    from bacmap.interfaces.web.chat import build_chat_routes

    build_chat_routes(router, engine)
    from bacmap.interfaces.web.themes import build_theme_routes

    build_theme_routes(router, engine)
    register_research_routes(router, engine)
    app.include_router(router)
