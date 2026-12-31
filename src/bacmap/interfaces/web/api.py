"""版本化 JSON API ``/api/v1``（v1.5.2，ADR-14 补充）。

与 HTML 页面共用同一套鉴权中间件（bearer / cookie）；cookie 模式下的状态变更请求须带
``X-CSRF-Token``（与 ``bacmap_csrf`` cookie 一致）且同源。错误统一为
``{"code": "validation_error|not_found|conflict", "error": "..."}``。

该 API 是可信界面（持有 Web 令牌即操作员），不得把令牌交给外部 Harness——Harness 只走
MCP（ADR-21）。事件流 SSE 支持 ``Last-Event-ID`` 续传；事件不是真相，断线后以查询恢复。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import time
from collections.abc import AsyncIterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from bacmap.application.errors import ApplicationError, Conflict, NotFound
from bacmap.application.plans import PlanService
from bacmap.core.tool_selection import SelectionError, ToolSelection, is_legacy_path
from bacmap.core.tool_selection_validate import DbCatalogEntry, build_options
from bacmap.interfaces.gvixb import (
    GvixbLink,
    gom_visualizations,
    latest_annotation_link,
    latest_genome_link,
    run_visualizations,
)
from bacmap.interfaces.stats_summary import gather_stats
from bacmap.interfaces.views import (
    compare_run_records,
    count_gom_objects,
    count_isolates,
    count_runs,
    count_samples,
    count_specimens,
    gom_object,
    isolate_detail,
    isolate_rows,
    list_gom_objects,
    list_runs,
    overview_data,
    run_detail,
    sample_detail,
    sample_page,
    sample_rows,
    search_page,
    specimen_detail,
    specimen_rows,
)
from bacmap.interfaces.web.api_research import register_research_routes
from bacmap.interfaces.web.auth import (
    CSRF_COOKIE,
    LOGIN_MAX_FAILURES,
    LOGIN_MAX_KEYS,
    LOGIN_THROTTLE,
    LOGIN_WINDOW_S,
    SESSION_COOKIE,
    Principal,
    clear_login_failures,
    login_failure_key,
    login_is_blocked,
    login_try_begin,
    make_stream_revalidator,
    principal_of,
    record_login_failure,
    require_csrf,
    revoke_principal_session,
)
from bacmap.interfaces.web.curate import build_curate_routes
from bacmap.interfaces.web.imports import build_import_routes
from bacmap.interfaces.web.payloads import (
    approval_payload,
    ensure_safe_species_db_selectors,
    fields_from_text,
    submit_task_payload,
)
from bacmap.interfaces.web.rbac import (
    Permission,
    actor,
    has_permission,
    require_any,
    require_permission,
    scoped_owner,
)
from bacmap.interfaces.web.sample_sheets import build_sample_sheet_routes
from bacmap.interfaces.web.wetlab import build_wetlab_routes
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.spec import TaskId, TaskType
from bacmap.tools.spec import DataClass

logger = logging.getLogger(__name__)

API_VERSION = "1"
_STATUS = {"validation_error": 400, "not_found": 404, "conflict": 409}
_SSE_POLL_S = 1.0
_SSE_MAX_S = 300
# 保留旧模块级名字供调用/测试；真实存储是 auth.LoginThrottle（线程安全+有界 TTL）。
_LOGIN_WINDOW_S = LOGIN_WINDOW_S
_LOGIN_MAX_FAILURES = LOGIN_MAX_FAILURES
_LOGIN_MAX_KEYS = LOGIN_MAX_KEYS
_login_failures = LOGIN_THROTTLE.entries


def _login_key(request: Request, username: str) -> str:
    return login_failure_key(request, username)


def _login_blocked(key: str) -> bool:
    return login_is_blocked(key)


def _login_try_begin(key: str) -> bool:
    return login_try_begin(key)


def _record_login_failure(key: str) -> None:
    record_login_failure(key)


def _clear_login_failures(key: str) -> None:
    clear_login_failures(key)


def _reject_bool_int(value: Any, *, field_name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must not be a boolean")
    return value


class ConfirmBody(BaseModel):
    version: int
    plan_hash: str = Field(min_length=12, max_length=64)
    # 仅旧模式兼容；accounts 模式下服务端用登录主体覆盖。
    confirmer: str = Field(default="web", max_length=64)

    @field_validator("version", mode="before")
    @classmethod
    def _reject_bool_version(cls, value: Any) -> Any:
        return _reject_bool_int(value, field_name="version")


class RejectBody(BaseModel):
    version: int
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("version", mode="before")
    @classmethod
    def _reject_bool_version(cls, value: Any) -> Any:
        return _reject_bool_int(value, field_name="version")


class TaskSubmitBody(BaseModel):
    task_type: str
    samples: list[str] | str = ""
    scope: dict[str, Any] | str | None = None
    panel_databases: list[str] | None = None
    species_mode: str | None = None
    species_escalation: bool | None = None
    species_mode_max: str | None = None
    species_db: list[str] | str | None = None
    taxonomy_validation: bool | None = None
    pipeline: str | None = None
    skip_steps: list[str] | None = None
    tool_params: dict[str, Any] | None = None
    input_assumptions: list[str] | None = None


class SelectionUpdateBody(BaseModel):
    panels: dict[str, list[str]] | None = None
    species: dict[str, list[str]] | None = None


class ApprovalBody(BaseModel):
    # 仅旧模式兼容；accounts 模式下由服务端登录主体覆盖，不信任客户端自填。
    approver: str = Field(default="web", max_length=64)
    decision: Literal["approve", "reject"]
    signature: str = Field(min_length=1, max_length=256)
    comment: str | None = None


class RecordBody(BaseModel):
    strain_id: str = ""
    sample_id: str = ""
    fields: dict[str, str] | str = ""
    category: str = ""
    test_name: str = ""
    result: str = ""
    unit: str = ""
    title: str = ""
    identifier: str = ""
    content: str = ""
    entry_id: int | str = ""

    @field_validator("entry_id", mode="before")
    @classmethod
    def _reject_bool_entry_id(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("entry_id must be an integer or numeric string")
        return value


class SpecimenDeleteBody(BaseModel):
    force: bool = False


class SpecimenAssignBody(BaseModel):
    specimen_id: str = Field(min_length=1, max_length=128)
    isolates: list[str] = Field(default_factory=list)
    datasets: list[str] = Field(default_factory=list)
    owner_user_id: str | None = Field(default=None, max_length=64)


class LoginBody(BaseModel):
    token: str = Field(default="", max_length=512)
    username: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=256)
    next: str = "/console/"


class UserCreateBody(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=256)
    role: Literal["admin", "analyst", "researcher", "user"] = "user"
    display_name: str = ""


class UserRoleBody(BaseModel):
    role: Literal["admin", "analyst", "researcher", "user"]


class UserDisabledBody(BaseModel):
    disabled: bool


class UserPasswordBody(BaseModel):
    password: str = Field(min_length=8, max_length=256)


class TokenCreateBody(BaseModel):
    name: str = ""
    expires_days: int = Field(default=0, ge=0, le=3650)

    @field_validator("expires_days", mode="before")
    @classmethod
    def _reject_bool_expires_days(cls, value: Any) -> Any:
        return _reject_bool_int(value, field_name="expires_days")


def _require_csrf(request: Request) -> None:
    require_csrf(request)


def _personal_login(
    request: Request,
    body: LoginBody,
    cfg: Any,
    response: JSONResponse,
) -> None:
    """个人模式登录：访问密钥哈希校验 → 内置 owner 会话（v1.10.54）。"""
    from bacmap.store.personal import (
        PERSONAL_USERNAME,
        load_personal,
        verify_access_key,
    )

    engine = getattr(request.app.state, "engine", None)
    factory = getattr(request.app.state, "users_factory", None)
    if engine is None or factory is None:
        raise HTTPException(503, "personal auth service is not configured")
    key = _login_key(request, "personal")
    if _login_blocked(key):
        raise HTTPException(429, "too many failed logins; try again later")
    access = load_personal(Path(engine.home))
    if access is None:
        raise HTTPException(
            503,
            "personal mode is not initialized; run `bacmap personal init`",
        )
    if not _login_try_begin(key):
        raise HTTPException(429, "too many failed logins; try again later")
    supplied = body.token or body.password
    if not verify_access_key(Path(engine.home), supplied):
        raise HTTPException(401, "invalid access key")
    with factory() as users:
        user = users.get_by_username(access.username or PERSONAL_USERNAME)
        if user is None:
            raise HTTPException(
                503,
                "personal owner account is missing; run `bacmap personal init --rotate`",
            )
        users.purge_expired_sessions()
        try:
            token = users.create_session(
                user.user_id,
                ttl_s=cfg.ttl_s,
                client_ip=request.client.host if request.client else "",
                user_agent=request.headers.get("user-agent", ""),
            )
        except ValueError as exc:
            raise HTTPException(401, str(exc)) from exc
        _clear_login_failures(key)
        from bacmap.tasks.events import EventType as _ET

        _audit(request, _ET.AUTH_LOGIN, actor_name=user.username)
        response.set_cookie(SESSION_COOKIE, token, **cfg.session_cookie_kwargs())


_SQLITE_INT64_MAX = (1 << 63) - 1


def _limit(raw: int, ceiling: int = 200) -> int:
    return max(1, min(raw, ceiling))


def _offset(raw: int) -> int:
    return max(0, min(int(raw), _SQLITE_INT64_MAX))


def _clamp_int64_req(raw: int) -> int:
    if raw < -_SQLITE_INT64_MAX - 1:
        return -_SQLITE_INT64_MAX - 1
    if raw > _SQLITE_INT64_MAX:
        return _SQLITE_INT64_MAX
    return int(raw)


def _clamp_int64(raw: int | None) -> int | None:
    if raw is None:
        return None
    return _clamp_int64_req(raw)


def _gvixb_sample_links(engine: DbosTaskEngine, sample_id: str) -> list[GvixbLink]:
    """样本"最新结果"的 gvixb 入口（latest scope，与 run scope 严格分离）。

    无对应产物时返回空列表；latest scope 拒绝越界时同样视为无入口
    （路径越界是安全拒绝，不是 500）。
    """
    links: list[GvixbLink] = []
    for factory in (latest_genome_link, latest_annotation_link):
        try:
            link = factory(engine, sample_id)
        except PermissionError:
            continue
        if link is not None:
            links.append(link)
    return links


def _is_api_path(request: Request) -> bool:
    path = request.url.path
    return path == "/api/v1" or path.startswith("/api/v1/")


_API_ERROR_CODES = {
    400: "validation_error",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    410: "gone",
    413: "payload_too_large",
    422: "validation_error",
    429: "too_many_requests",
    500: "internal_error",
    502: "bad_gateway",
    503: "service_unavailable",
}


def _api_error_code(status: int) -> str:
    return _API_ERROR_CODES.get(status, f"http_{status}")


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
                "error": "Invalid request" + (
                    ": " + "; ".join(messages) if messages else ""
                ),
            },
            status_code=422,
        )

    _meta_routes(router, engine)
    _auth_routes(router)
    _user_routes(router)
    _selection_routes(router, engine)
    _task_routes(router, engine)
    _record_routes(router, engine)
    _plan_routes(router, PlanService(engine, engine.db))
    _event_routes(router, engine, EventLog(engine.db))
    _evidence_routes(router, engine)
    _snv_routes(router, engine)
    from bacmap.interfaces.web.trace import build_trace_routes

    build_trace_routes(router, engine)
    from bacmap.interfaces.web.pipelines import build_pipeline_routes

    build_pipeline_routes(router, engine)
    _identity_routes(router, engine)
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


def _auth_routes(router: APIRouter) -> None:  # noqa: C901 — 登录/状态/登出内聚
    """登录/状态/登出：accounts 模式走本地账号，其余模式保持单令牌兼容。"""

    @router.get("/auth/status")
    def auth_status(request: Request) -> dict[str, Any]:
        from bacmap.interfaces.web.auth import LOGIN_PATH
        from bacmap.interfaces.web.auth import operator_label as _operator_label
        from bacmap.interfaces.web.auth import (
            request_authenticated as _request_authenticated,
        )

        cfg = request.app.state.web_auth
        principal = principal_of(request)
        base: dict[str, Any] = {
            "enabled": cfg.enabled,
            "mode": cfg.mode if cfg.enabled else "disabled",
            "authenticated": True if not cfg.enabled else _request_authenticated(request, cfg),
            "operator": "",
            "login_url": "",
            "role": "",
            "username": "",
            "display_name": "",
            "accounts_ready": False,
            "personal_ready": False,
            "permissions": [],
        }
        if not cfg.enabled:
            return base
        base["login_url"] = (
            LOGIN_PATH if cfg.mode in ("cookie", "accounts", "personal") else ""
        )
        if cfg.accounts:
            factory = getattr(request.app.state, "users_factory", None)
            if factory is not None:
                with factory() as users:
                    base["accounts_ready"] = users.has_users()
        if cfg.personal:
            from bacmap.store.personal import personal_ready

            engine = getattr(request.app.state, "engine", None)
            if engine is not None:
                base["personal_ready"] = personal_ready(Path(engine.home))
        if base["authenticated"]:
            base["operator"] = _operator_label(cfg, principal)
        if principal is not None:
            from bacmap.interfaces.web.rbac import permissions_for

            base.update(
                {
                    "role": principal.role.value,
                    "username": principal.username,
                    "display_name": principal.display_name,
                    "permissions": sorted(p.value for p in permissions_for(principal.role)),
                }
            )
        return base

    @router.post("/auth/login")
    def auth_login(request: Request, body: LoginBody) -> Response:
        import secrets

        from bacmap.interfaces._security import consteq
        from bacmap.interfaces.web.auth import is_same_origin, issue_session, safe_next

        cfg = request.app.state.web_auth
        if not cfg.enabled:
            raise HTTPException(409, "browser login is not enabled")
        if not is_same_origin(request):
            raise HTTPException(403, "cross-origin login rejected")
        target = safe_next(body.next, default="/console/")
        response = JSONResponse({"ok": True, "next": target})
        if cfg.personal:
            _personal_login(request, body, cfg, response)
        elif cfg.accounts:
            factory = getattr(request.app.state, "users_factory", None)
            if factory is None:
                raise HTTPException(503, "account service is not configured")
            key = _login_key(request, body.username)
            if _login_blocked(key):
                raise HTTPException(429, "too many failed logins; try again later")
            with factory() as users:
                if not users.has_users():
                    raise HTTPException(
                        503,
                        "no accounts configured; run `bacmap user create --role admin`",
                    )
                if not _login_try_begin(key):
                    raise HTTPException(
                        429, "too many failed logins; try again later"
                    )
                user = users.authenticate(body.username, body.password)
                if user is None:
                    raise HTTPException(401, "invalid username or password")
                users.purge_expired_sessions()
                try:
                    token = users.create_session(
                        user.user_id,
                        ttl_s=cfg.ttl_s,
                        client_ip=request.client.host if request.client else "",
                        user_agent=request.headers.get("user-agent", ""),
                    )
                except ValueError as exc:
                    raise HTTPException(401, str(exc)) from exc
                _clear_login_failures(key)
                from bacmap.tasks.events import EventType as _ET

                _audit(request, _ET.AUTH_LOGIN, actor_name=user.username)
                response.set_cookie(
                    SESSION_COOKIE, token, **cfg.session_cookie_kwargs()
                )
        else:
            if not (cfg.mode == "cookie"):
                raise HTTPException(409, "browser login is not enabled")
            key = _login_key(request, "cookie-token")
            if _login_blocked(key):
                raise HTTPException(429, "too many failed logins; try again later")
            if not _login_try_begin(key):
                raise HTTPException(429, "too many failed logins; try again later")
            if not consteq(body.token, cfg.token):
                raise HTTPException(401, "invalid token")
            _clear_login_failures(key)
            response.set_cookie(
                SESSION_COOKIE,
                issue_session(cfg.secret, cfg.ttl_s),
                **cfg.session_cookie_kwargs(),
            )
        response.set_cookie(
            CSRF_COOKIE, secrets.token_urlsafe(24), **cfg.csrf_cookie_kwargs()
        )
        return response

    @router.post("/auth/logout")
    def auth_logout(request: Request) -> Response:
        _require_csrf(request)
        principal = principal_of(request)
        if principal is not None:
            from bacmap.tasks.events import EventType as _ET

            _audit(request, _ET.AUTH_LOGOUT, actor_name=principal.username)
        revoke_principal_session(request, principal)
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(CSRF_COOKIE, path="/")
        return response


def _audit(
    request: Request,
    type_: Any,
    *,
    actor_name: str,
    payload: dict[str, Any] | None = None,
) -> None:
    """账号/登录审计写领域事件；审计失败不得影响登录本身。"""
    engine = getattr(request.app.state, "engine", None)
    if engine is None:
        return
    try:
        from bacmap.tasks.events import EventLog
        from bacmap.tools.spec import DataClass

        EventLog(Path(engine.db)).append(
            type_,
            actor=actor_name,
            payload=payload or {},
            data_class=DataClass.D2,
        )
    except Exception:  # 审计是旁路，不阻断登录/管理操作
        logger.warning("audit event append failed", exc_info=True)


def _user_payload(user: Any) -> dict[str, Any]:
    return {
        "user_id": user.user_id,
        "username": user.username,
        "role": user.role.value,
        "display_name": user.display_name,
        "disabled": user.disabled,
        "created_at": user.created_at,
        "updated_at": user.updated_at,
    }


def _user_routes(router: APIRouter) -> None:  # noqa: C901 — 路由族内聚
    """管理员用户管理（accounts 模式；旧令牌模式同样需要管理员主体）。"""

    def _users(request: Request) -> Any:
        factory = getattr(request.app.state, "users_factory", None)
        if factory is None:
            raise HTTPException(503, "account service is not configured")
        return factory()

    @router.get("/users")
    def list_users(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.USER_MANAGE)
        with _users(request) as users:
            return {"items": [_user_payload(u) for u in users.list_users()]}

    @router.post("/users")
    def create_user(request: Request, body: UserCreateBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.USER_MANAGE)
        with _users(request) as users:
            try:
                created = users.create(
                    body.username, body.password, body.role, body.display_name
                )
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        from bacmap.tasks.events import EventType as _ET

        _audit(
            request,
            _ET.USER_CREATED,
            actor_name=actor(request),
            payload={"username": created.username, "role": created.role.value},
        )
        return _user_payload(created)

    @router.patch("/users/{user_id}/role")
    def set_role(request: Request, user_id: str, body: UserRoleBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.USER_MANAGE)
        with _users(request) as users:
            try:
                updated = users.set_role(user_id, body.role)
            except KeyError as exc:
                raise NotFound("no such user") from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        from bacmap.tasks.events import EventType as _ET

        _audit(
            request,
            _ET.USER_UPDATED,
            actor_name=actor(request),
            payload={"username": updated.username, "role": updated.role.value},
        )
        return _user_payload(updated)

    @router.patch("/users/{user_id}/disabled")
    def set_disabled(
        request: Request, user_id: str, body: UserDisabledBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.USER_MANAGE)
        with _users(request) as users:
            try:
                updated = users.set_disabled(user_id, body.disabled)
            except KeyError as exc:
                raise NotFound("no such user") from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        from bacmap.tasks.events import EventType as _ET

        _audit(
            request,
            _ET.USER_UPDATED,
            actor_name=actor(request),
            payload={"username": updated.username, "disabled": updated.disabled},
        )
        return _user_payload(updated)

    @router.post("/users/{user_id}/password")
    def reset_password(
        request: Request, user_id: str, body: UserPasswordBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.USER_MANAGE)
        with _users(request) as users:
            try:
                users.set_password(user_id, body.password)
            except KeyError as exc:
                raise NotFound("no such user") from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        from bacmap.tasks.events import EventType as _ET

        _audit(
            request,
            _ET.USER_UPDATED,
            actor_name=actor(request),
            payload={"user_id": user_id, "password_reset": True},
        )
        return {"ok": True}

    @router.get("/users/{user_id}/tokens")
    def list_tokens(request: Request, user_id: str) -> dict[str, Any]:
        require_permission(request, Permission.USER_MANAGE)
        with _users(request) as users:
            return {"items": users.list_api_tokens(user_id)}

    @router.post("/users/{user_id}/tokens")
    def create_token(
        request: Request, user_id: str, body: TokenCreateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.USER_MANAGE)
        with _users(request) as users:
            try:
                token = users.create_api_token(
                    user_id, body.name, expires_days=body.expires_days
                )
            except KeyError as exc:
                raise NotFound("no such user") from exc
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        return {"token": token, "warning": "shown once; store it securely"}

    @router.delete("/users/{user_id}/tokens/{token_id}")
    def revoke_token(request: Request, user_id: str, token_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.USER_MANAGE)
        with _users(request) as users:
            if not users.revoke_api_token(user_id, token_id):
                raise NotFound("no such token")
        return {"ok": True}


def _meta_routes(router: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901 — 路由族内聚
    @router.get("/capabilities")
    def capabilities(request: Request) -> dict[str, Any]:
        # v1.10.24：智能体对话嵌入清单（[[web.agent_embed]] 配置驱动）。
        from bacmap.interfaces.web.agent_embed import embeds_payload

        embeds = getattr(request.app.state, "agent_embeds", [])
        from bacmap.interfaces.web.chat import chat_capabilities_for_request
        from bacmap.research.reference_lookup import literature_online_available

        principal = principal_of(request)
        # 嵌入 URL 可能含本地智能体访问令牌（?token=...），只对旧模式/本地
        # 主体或全库读/系统管理角色返回；普通账号一律不下发。
        embeds_visible = (
            principal is None
            or has_permission(principal, Permission.SYSTEM_READ)
            or has_permission(principal, Permission.DATA_READ_ALL)
        )
        chat = chat_capabilities_for_request(request, engine)
        if principal is not None and not has_permission(
            principal, Permission.DATA_READ_ALL
        ):
            backends = [
                item
                for item in chat.get("backends", [])
                if item.get("kind") != "external"
            ]
            allowed_ids = [str(item.get("id") or "") for item in backends]
            default_backend = str(chat.get("default_backend") or "")
            if default_backend not in allowed_ids:
                default_backend = (
                    "builtin"
                    if "builtin" in allowed_ids
                    else (allowed_ids[0] if allowed_ids else "")
                )
            chat = {
                **chat,
                "backends": backends,
                "default_backend": default_backend,
            }
        literature_online = literature_online_available(home=engine.home)
        return {
            "api_version": API_VERSION,
            "bacmap_version": pkg_version("bacmap"),
            "agent_embeds": embeds_payload(embeds) if embeds_visible else [],
            "chat": chat,
            "literature_online": literature_online,
            # 与 application/plans.py 的 PlannableTask 全集一致（MCP
            # bacmap_capabilities 同源）——此前写死两类会让外部编排方低估能力面。
            "plannable_task_types": [
                "analyze", "reanalyze", "curate", "mine", "write", "research",
            ],
            "features": [
                "plans",
                "tasks",
                "tasks.submit",
                "tasks.approve",
                "events.poll",
                "events.sse",
                "samples.cursor",
                "overview",
                "stats",
                "search",
                "records",
                *(["chat"] if chat.get("enabled") else []),
                *(["literature.online"] if literature_online else []),
            ],
        }

    def _indexed_cursor_page(
        index: Any,
        *,
        cursor: str,
        limit: int,
        query: str,
        species: str,
        serotype: str,
        mlst_st: str,
        amr_gene: str,
        qc_status: str,
        owner_user_id: str | None,
    ) -> tuple[list[dict[str, Any]], int, str | None]:
        # Single owner-sync + indexed B-tree range scan (g.strain_id > cursor)
        # instead of looping offset=0/500/1000... and attaching genes to discarded rows.
        index.sync_owners_from_data_db()
        where, params = index._sample_filters(
            query=query,
            species=species,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
            qc_status=qc_status,
            owner_user_id=owner_user_id,
        )
        total_row = index._conn.execute(
            f"SELECT COUNT(*) FROM strain_genotype_index g{where}",  # noqa: S608 — fixed static clauses from _sample_filters
            params,
        ).fetchone()
        total = int(total_row[0]) if total_row else 0
        cursor_where = f"{where} AND g.strain_id > ?" if where else " WHERE g.strain_id > ?"
        rows = index._conn.execute(
            "SELECT g.* FROM strain_genotype_index g"  # noqa: S608 — fixed static clauses from _sample_filters
            f"{cursor_where} ORDER BY g.strain_id ASC LIMIT ?",
            (*params, cursor, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        page = [index._sample_dict(row) for row in rows[:limit]]
        index._attach_genes(page)
        next_cursor = str(page[-1]["sample_id"]) if page and has_more else None
        return page, total, next_cursor

    def _filter_unindexed_samples(
        rows: list[dict[str, Any]],
        *,
        norm_qc: str,
        q: str,
        species: str,
        serotype: str,
        mlst_st: str,
        amr_gene: str,
    ) -> list[dict[str, Any]]:
        if norm_qc:
            rows = [
                row
                for row in rows
                if (
                    norm_qc == "unchecked"
                    and (not row.get("qc_status") or row.get("qc_status") == "unchecked")
                )
                or row.get("qc_status") == norm_qc
            ]
        if species.strip():
            from bacmap.core.species_codes import UNK as _UNK
            from bacmap.core.species_codes import species_code

            sp_target = species.strip().lower()
            sp_code = species_code(species.strip())
            rows = [
                row
                for row in rows
                if str(row.get("verdict") or "").strip().lower() == sp_target
                or (
                    sp_code != _UNK
                    and species_code(str(row.get("verdict") or "")) == sp_code
                )
            ]
        if q.strip() or serotype.strip() or mlst_st.strip() or amr_gene.strip():
            from bacmap.interfaces.views import search_rows

            norm_st = mlst_st.strip().upper()
            if norm_st and not norm_st.startswith("ST"):
                norm_st = "ST" + norm_st
            rows = search_rows(
                rows,
                query=q,
                serotype=serotype,
                mlst_st=norm_st,
                amr_gene=amr_gene,
            )
        return rows

    def _unindexed_samples_response(
        *,
        owner: str | None,
        cursor: str | None,
        limit: int,
        lim: int,
        offset: int | None,
        sort: str,
        order: str,
        norm_qc: str,
        q: str,
        species: str,
        serotype: str,
        mlst_st: str,
        amr_gene: str,
    ) -> dict[str, Any]:
        from bacmap.interfaces.views import SAMPLE_SORT_FIELDS, sort_samples

        if sort in ("species", "analysis_date"):
            # 索引未回填时前端仍可能选中物种/时间列：退回样本 ID 排序。
            sort = "sample_id"
        if sort not in SAMPLE_SORT_FIELDS:
            raise HTTPException(400, f"unknown sort field: {sort}")
        descending = order == "desc"
        if owner is not None:
            return {
                "items": [],
                "next_cursor": None,
                "total": 0,
                "offset": _offset(offset or 0),
                "limit": lim,
                "indexed": False,
            }
        has_filters = bool(
            q.strip()
            or norm_qc
            or species.strip()
            or serotype.strip()
            or mlst_st.strip()
            or amr_gene.strip()
        )
        if sort == "sample_id" and not descending and offset is None and not has_filters:
            total = count_samples(engine.home)
            items, next_cursor = sample_page(engine.home, cursor, _limit(limit))
            return {
                "items": items,
                "next_cursor": next_cursor,
                "total": total,
                "limit": _limit(limit),
                "indexed": False,
            }
        rows = sort_samples(sample_rows(engine), sort, descending)
        rows = _filter_unindexed_samples(
            rows,
            norm_qc=norm_qc,
            q=q,
            species=species,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
        )
        total = len(rows)
        if cursor is not None and offset is None and sort == "sample_id" and not descending:
            after_cursor = [r for r in rows if str(r.get("sample_id") or "") > cursor]
            page_items = after_cursor[:lim]
            next_cursor = (
                str(page_items[-1]["sample_id"])
                if page_items and len(after_cursor) > lim
                else None
            )
            return {
                "items": page_items,
                "next_cursor": next_cursor,
                "total": total,
                "offset": 0,
                "limit": lim,
                "indexed": False,
            }
        start = _offset(offset or 0)
        return {
            "items": rows[start : start + lim],
            "next_cursor": None,
            "total": total,
            "offset": start,
            "limit": lim,
            "indexed": False,
        }

    @router.get("/samples")
    def list_samples(
        request: Request,
        cursor: str | None = None,
        limit: int = 50,
        offset: int | None = None,
        sort: str = "sample_id",
        order: str = "asc",
        q: str = "",
        species: str = "",
        serotype: str = "",
        mlst_st: str = "",
        amr_gene: str = "",
        qc_status: str = "",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        if order not in ("asc", "desc"):
            raise HTTPException(400, f"unknown order: {order}")
        norm_qc = qc_status.strip().lower()
        if qc_status and norm_qc not in {"green", "yellow", "red", "unchecked"}:
            raise HTTPException(400, f"unknown qc_status: {qc_status}")
        lim = _limit(limit, 500)
        # 有索引时走 SQL（10 万级仍毫秒级）；索引尚未回填的旧数据根回退文件扫描。
        from bacmap.store.strain_index import StrainGenotypeIndex

        gom_db = Path(engine.home) / "gom.sqlite"
        if gom_db.is_file():
            try:
                with StrainGenotypeIndex(gom_db) as index:
                    indexed = index.count_indexed()
                    if indexed:
                        if cursor is not None:
                            if sort not in index._SORT_FIELDS:
                                raise ValueError(f"unknown sort field: {sort}")
                            items, total, next_cursor = _indexed_cursor_page(
                                index,
                                cursor=cursor,
                                limit=lim,
                                query=q,
                                species=species,
                                serotype=serotype,
                                mlst_st=mlst_st,
                                amr_gene=amr_gene,
                                qc_status=qc_status,
                                owner_user_id=owner,
                            )
                            return {
                                "items": items,
                                "next_cursor": next_cursor,
                                "total": total,
                                "offset": 0,
                                "limit": lim,
                                "indexed": True,
                            }
                        off = _offset(offset or 0)
                        items, total = index.sample_page(
                            query=q,
                            species=species,
                            serotype=serotype,
                            mlst_st=mlst_st,
                            amr_gene=amr_gene,
                            qc_status=qc_status,
                            owner_user_id=owner,
                            offset=off,
                            limit=lim,
                            sort=sort,
                            order=order,
                        )
                        return {
                            "items": items,
                            "next_cursor": None,
                            "total": total,
                            "offset": off,
                            "limit": lim,
                            "indexed": True,
                        }
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        # ---- 旧数据根回退（无索引）：普通用户只看到 owner 过滤后的空集 ----
        return _unindexed_samples_response(
            owner=owner,
            cursor=cursor,
            limit=limit,
            lim=lim,
            offset=offset,
            sort=sort,
            order=order,
            norm_qc=norm_qc,
            q=q,
            species=species,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
        )

    @router.get("/species")
    def species_summary(request: Request) -> dict[str, Any]:
        """物种维度聚合（物种页）；普通用户只看自己的结果。"""
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        from bacmap.store.strain_index import StrainGenotypeIndex

        gom_db = Path(engine.home) / "gom.sqlite"
        if not gom_db.is_file():
            return {"items": [], "indexed": False}
        with StrainGenotypeIndex(gom_db) as index:
            return {
                "items": index.species_summary(owner_user_id=owner),
                "indexed": bool(index.count_indexed()),
            }

    @router.get("/samples/{sample_id}")
    def get_sample(request: Request, sample_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        from bacmap.interfaces.web.rbac import can_access_owner
        from bacmap.store.catalog import sample_owner

        # 先做轻量 owner 授权再解析 summary/报告；普通用户对他人/不存在样
        # 本统一 404，且不触发任何解析 I/O。
        owner = sample_owner(engine.home, sample_id) or None
        if principal_of(request) is not None and not can_access_owner(request, owner):
            raise NotFound(f"no such sample: {sample_id}")
        data = sample_detail(engine.home, sample_id)
        if data is None:
            raise NotFound(f"no such sample: {sample_id}")
        if not can_access_owner(request, owner):
            raise NotFound(f"no such sample: {sample_id}")
        principal = principal_of(request)
        if principal is None or has_permission(principal, Permission.DATA_READ_ALL):
            data["gvixb"] = _gvixb_sample_links(engine, sample_id)
        else:
            data["gvixb"] = []
        return data

    @router.get("/overview")
    def overview(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.SYSTEM_READ)
        return overview_data(engine)

    @router.get("/stats")
    def stats(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        return gather_stats(engine.home)

    @router.get("/search")
    def search(
        request: Request,
        q: str = "",
        serotype: str = "",
        mlst_st: str = "",
        amr_gene: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        from bacmap.store.strain_index import StrainGenotypeIndex

        off = _offset(offset)
        gom_db = Path(engine.home) / "gom.sqlite"
        if gom_db.is_file():
            with StrainGenotypeIndex(gom_db) as index:
                if index.count_indexed():
                    items, total = index.sample_page(
                        query=q,
                        serotype=serotype,
                        mlst_st=mlst_st,
                        amr_gene=amr_gene,
                        owner_user_id=owner,
                        offset=off,
                        limit=_limit(limit, 500),
                    )
                    return {
                        "items": items,
                        "total": total,
                        "offset": off,
                        "limit": _limit(limit, 500),
                    }
        if owner is not None:
            return {
                "items": [],
                "total": 0,
                "offset": off,
                "limit": _limit(limit, 500),
            }
        items, total = search_page(
            sample_rows(engine),
            query=q,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
            offset=off,
            limit=_limit(limit, 500),
        )
        return {
            "items": items,
            "total": total,
            "offset": off,
            "limit": _limit(limit, 500),
        }


def _selection_routes(router: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901
    """分析数据库选择：用户读选项；管理员写默认值/安装缺失库（v1.10.72）。"""

    from bacmap.interfaces.web.databases import DatabaseInstallService

    installs = DatabaseInstallService(Path(engine.home))

    def _tool_jobs(tool: str) -> list[dict[str, object]]:
        return [job for job in installs.jobs() if job.get("tool") == tool]

    def _gside_payload() -> dict[str, Any]:
        from bacmap.tools.tool_catalog import fetch_gside_catalog

        raw = fetch_gside_catalog()
        raw_layers = raw.get("layers")
        layers: dict[str, Any] = raw_layers if isinstance(raw_layers, dict) else {}
        raw_modes = raw.get("modes")
        modes: dict[str, Any] = raw_modes if isinstance(raw_modes, dict) else {}
        rows: list[dict[str, Any]] = []
        for mode, raw_entries in modes.items():
            # gside 的 `all` 是 ani+mash 的组合安装快捷方式，不是独立数据库。
            if str(mode).strip().lower() == "all":
                continue
            entries = raw_entries if isinstance(raw_entries, list) else []
            raw_info = layers.get(mode)
            info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "default")
                is_default = bool(entry.get("default")) or name == "default"
                rows.append(
                    {
                        "mode": str(mode),
                        "name": name,
                        "database": str(mode) if is_default else f"{mode}:{name}",
                        "selector": f"{mode}:{name}",
                        "default": is_default,
                        "ready": bool(entry.get("ready")),
                        "path": str(entry.get("path") or ""),
                        "description": str(info.get("description") or ""),
                        "size": str(info.get("size") or ""),
                        "inputs": str(info.get("inputs") or ""),
                        # 上游 gside 的 setup 只安装每层 default；命名库是本地
                        # 自定义库（bundled/custom source），不能从 catalog 下载。
                        "installable": is_default,
                    }
                )
        rows.sort(key=lambda row: (row["mode"], 0 if row["default"] else 1, row["name"]))
        return {
            "available": bool(raw),
            "databases": rows,
            "installs": _tool_jobs("gside"),
        }

    def _gmlst_payload() -> dict[str, Any]:
        from bacmap.tools.tool_catalog import fetch_gmlst_schemes

        catalog = fetch_gmlst_schemes()
        rows = [
            entry.model_dump(mode="json")
            for _, entry in sorted(catalog.items())
        ]
        return {
            "available": bool(catalog),
            "schemes": rows,
            "downloaded": sum(1 for row in rows if row.get("downloaded")),
            "installs": _tool_jobs("gmlst"),
        }

    def _panel_section(
        selection: ToolSelection, catalog: Mapping[str, DbCatalogEntry]
    ) -> dict[str, Any]:
        from bacmap.core.analysis.database_panels import (
            DEFAULT_PANELS,
            PANEL_DATABASES,
            PANEL_GROUP_LABELS,
            PANEL_GROUPS,
        )

        panel_options: list[dict[str, Any]] = []
        for group, databases in PANEL_GROUPS.items():
            for database in databases:
                entry = catalog.get(database)
                panel_options.append(
                    {
                        "name": database,
                        "category": group,
                        "category_label": PANEL_GROUP_LABELS[group],
                        "description": getattr(entry, "description", "") if entry else "",
                        "installed": bool(getattr(entry, "installed", False)) if entry else False,
                        "available": entry is not None,
                    }
                )
        return {
            "panels": selection.panel_groups(),
            "panel_defaults": {k: list(v) for k, v in DEFAULT_PANELS.items()},
            "panel_groups": {
                group: {
                    "label": PANEL_GROUP_LABELS[group],
                    "databases": list(databases),
                }
                for group, databases in PANEL_GROUPS.items()
            },
            "panel_options": panel_options,
            "all_panel_databases": list(PANEL_DATABASES),
        }

    def _load_selection_and_catalog() -> tuple[
        ToolSelection, dict[str, DbCatalogEntry], Path | None
    ]:
        from bacmap.core.tool_selection import load_selection, resolve_selection_path
        from bacmap.tools.tool_catalog import fetch_gspec_catalog

        selection = load_selection(home=engine.home)
        catalog = fetch_gspec_catalog()
        resolved = resolve_selection_path(home=engine.home)
        return selection, catalog, resolved

    def _build_payload(
        selection: ToolSelection,
        catalog: Mapping[str, DbCatalogEntry],
        resolved: Path | None,
        *,
        include_admin: bool = True,
    ) -> dict[str, Any]:
        panel_section = _panel_section(selection, catalog)
        if not include_admin:
            return panel_section
        # options_payload() would re-read the overlay and re-run `gspec db list`
        # a second time per request; build from the catalog/selection fetched once.
        options = build_options(
            selection,
            catalog=catalog,
            gmlst_catalog=None,
            species=None,
            selection_path=str(resolved or ""),
            legacy_selection=is_legacy_path(resolved),
        ).model_dump(by_alias=True, mode="json")
        return {
            **options,
            **panel_section,
            "installs": installs.jobs(),
            "selection_path": str(
                resolved or (Path(engine.home) / "config" / "tool_selection.yaml")
            ),
        }

    def _payload(*, include_admin: bool = True) -> dict[str, Any]:
        selection, catalog, resolved = _load_selection_and_catalog()
        return _build_payload(selection, catalog, resolved, include_admin=include_admin)

    @router.get("/selection/options")
    def selection_options(request: Request) -> dict[str, Any]:
        principal = require_permission(request, Permission.TASK_SUBMIT)
        admin = principal is None or has_permission(principal, Permission.SYSTEM_MANAGE)
        return _payload(include_admin=admin)

    @router.put("/selection")
    def update_selection(request: Request, body: SelectionUpdateBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        from bacmap.core.analysis.database_panels import (
            PANEL_DATABASES,
        )
        from bacmap.core.pathogen_registry import load_registry
        from bacmap.core.tool_selection import (
            DEFAULT_SELECTION_REL,
            GspecSelection,
            SpeciesSelection,
            default_gspec_databases,
            resolve_selection_path,
            write_selection,
        )

        selection, catalog, resolved_before = _load_selection_and_catalog()
        known = set(catalog) if catalog else set()

        if body.panels is not None:
            flat = [item for values in body.panels.values() for item in values]
            bad = [item for item in flat if item not in PANEL_DATABASES]
            if bad:
                raise HTTPException(400, f"未知/非面板数据库: {', '.join(sorted(set(bad)))}")
            try:
                from bacmap.core.tool_selection import PanelSelection as _Panel

                selection = selection.model_copy(
                    update={"panels": _Panel(**body.panels)}
                )
            except ValueError as exc:
                raise HTTPException(400, f"面板配置无效: {exc}") from exc

        if body.species is not None:
            registry = load_registry()
            species = dict(selection.species)
            for code, raw_databases in body.species.items():
                key = str(code).strip().upper()
                if key != "UNK" and key not in registry.pathogens:
                    raise HTTPException(400, f"未知物种码: {key}")
                databases = list(
                    dict.fromkeys(
                        str(item).strip()
                        for item in raw_databases
                        if str(item).strip()
                    )
                )
                bad = [
                    item
                    for item in databases
                    if item not in PANEL_DATABASES and known and item not in known
                ]
                if bad:
                    raise HTTPException(400, f"未知数据库: {', '.join(sorted(set(bad)))}")
                panel_hits = [item for item in databases if item in PANEL_DATABASES]
                if panel_hits:
                    raise HTTPException(
                        400,
                        "通用毒力/耐药/质粒库请在 panels 中设置，不要放进物种特异库: "
                        + ", ".join(panel_hits),
                    )
                current = species.get(key) or SpeciesSelection()
                defaults = default_gspec_databases(key, registry=registry)
                gspec = (
                    None
                    if databases == defaults
                    else GspecSelection(mode="replace", databases=databases)
                )
                updated = current.model_copy(update={"gspec": gspec})
                if updated.gspec is None and updated.gmlst is None:
                    species.pop(key, None)
                else:
                    species[key] = updated
            selection = selection.model_copy(update={"species": species})

        target = resolved_before or (Path(engine.home) / DEFAULT_SELECTION_REL)
        try:
            write_selection(selection, target)
        except (SelectionError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        # Overlay path may have just been created; keep the already-fetched
        # selection/catalog instead of spawning gspec a second time.
        resolved_after = resolve_selection_path(home=engine.home) or target
        return _build_payload(selection, catalog, resolved_after)

    @router.get("/selection/installs")
    def selection_installs(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.SYSTEM_MANAGE)
        return {"installs": installs.jobs()}

    @router.post("/selection/installs/dismiss-failed")
    def dismiss_failed_installs(
        request: Request,
        name: str = "",
        tool: str = "",
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        tool_map: dict[str, Literal["gspec", "gside", "gmlst"]] = {
            "gspec": "gspec",
            "gside": "gside",
            "gmlst": "gmlst",
        }
        clean_tool: Literal["gspec", "gside", "gmlst"] | None = None
        if tool.strip():
            mapped = tool_map.get(tool.strip().lower())
            if mapped is None:
                raise HTTPException(400, f"invalid database tool: {tool!r}")
            clean_tool = mapped
        clean_name = name.strip() or None
        dismissed = installs.dismiss_failed(name=clean_name, tool=clean_tool)
        return {"dismissed": dismissed, "installs": installs.jobs()}

    @router.post("/selection/databases/{name}/install", status_code=202)
    def install_database(request: Request, name: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        from bacmap.tools.tool_catalog import fetch_gspec_catalog

        catalog = fetch_gspec_catalog()
        if catalog and name not in catalog:
            raise HTTPException(404, f"unknown gspec database: {name}")
        entry = catalog.get(name)
        if entry is not None and entry.installed:
            raise HTTPException(409, f"database already installed: {name}")
        try:
            return installs.start(name)
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/selection/databases/{name}/update", status_code=202)
    def update_database(request: Request, name: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        from bacmap.tools.tool_catalog import fetch_gspec_catalog

        catalog = fetch_gspec_catalog()
        if catalog and name not in catalog:
            raise HTTPException(404, f"unknown gspec database: {name}")
        entry = catalog.get(name)
        if entry is not None and not entry.installed:
            raise HTTPException(409, f"database not installed: {name}")
        try:
            return installs.start(name, action="update")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/selection/status")
    def selection_status(request: Request) -> dict[str, Any]:
        """轻量轮询：外部 CLI 安装 gspec 库后，页面无需手动刷新即可看到状态。"""
        require_permission(request, Permission.SYSTEM_MANAGE)
        from bacmap.tools.tool_catalog import fetch_gspec_catalog

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_catalog = pool.submit(fetch_gspec_catalog)
            f_gside = pool.submit(_gside_payload)
            f_gmlst = pool.submit(_gmlst_payload)
            catalog = f_catalog.result()
            gside = f_gside.result()
            gmlst = f_gmlst.result()
        return {
            "catalog_available": bool(catalog),
            "databases": {
                name: {
                    "installed": bool(entry.installed),
                    "indexed": bool(entry.indexed),
                }
                for name, entry in catalog.items()
            },
            "gside": {row["database"]: row for row in gside["databases"]},
            "gmlst": {
                row["name"]: {
                    "downloaded": bool(row.get("downloaded")),
                    "scheme_type": row.get("scheme_type", ""),
                }
                for row in gmlst["schemes"]
            },
            "installs": installs.jobs(),
        }

    @router.get("/selection/gside")
    def selection_gside(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.SYSTEM_MANAGE)
        return _gside_payload()

    @router.post("/selection/gside/{layer}/install", status_code=202)
    def install_gside(request: Request, layer: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        payload = _gside_payload()
        names = {row["database"]: row for row in payload["databases"]}
        target = names.get(layer) or next(
            (
                row
                for row in payload["databases"]
                if row["mode"] == layer and row["default"]
            ),
            None,
        )
        if payload["available"] and target is None:
            raise HTTPException(404, f"unknown gside database: {layer}")
        if target is not None and not target["installable"]:
            raise HTTPException(
                400,
                f"gside database {layer} is a named/custom database; "
                "install it from a local source",
            )
        if target is not None and target["ready"]:
            raise HTTPException(409, f"gside database already ready: {layer}")
        install_layer = target["mode"] if target is not None else layer
        try:
            return installs.start(install_layer, "gside")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/selection/gside/{layer}/update", status_code=202)
    def update_gside(request: Request, layer: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        payload = _gside_payload()
        names = {row["database"]: row for row in payload["databases"]}
        target = names.get(layer) or next(
            (
                row
                for row in payload["databases"]
                if row["mode"] == layer and row["default"]
            ),
            None,
        )
        if payload["available"] and target is None:
            raise HTTPException(404, f"unknown gside database: {layer}")
        if target is not None and not target["installable"]:
            raise HTTPException(
                400,
                f"gside database {layer} is a named/custom database; "
                "update it from a local source",
            )
        if target is not None and not target["ready"]:
            raise HTTPException(409, f"gside database not installed: {layer}")
        update_layer = target["mode"] if target is not None else layer
        try:
            return installs.start(update_layer, "gside", action="update")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/selection/gmlst")
    def selection_gmlst(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.SYSTEM_MANAGE)
        return _gmlst_payload()

    @router.post("/selection/gmlst/{scheme}/install", status_code=202)
    def install_gmlst(request: Request, scheme: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        payload = _gmlst_payload()
        names = {row["name"]: row for row in payload["schemes"]}
        if payload["available"] and scheme not in names:
            raise HTTPException(404, f"unknown gmlst scheme: {scheme}")
        if names.get(scheme, {}).get("downloaded"):
            raise HTTPException(409, f"gmlst scheme already downloaded: {scheme}")
        try:
            return installs.start(scheme, "gmlst")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/selection/gmlst/{scheme}/update", status_code=202)
    def update_gmlst(request: Request, scheme: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        payload = _gmlst_payload()
        names = {row["name"]: row for row in payload["schemes"]}
        if payload["available"] and scheme not in names:
            raise HTTPException(404, f"unknown gmlst scheme: {scheme}")
        if names.get(scheme) is not None and not names[scheme].get("downloaded"):
            raise HTTPException(409, f"gmlst scheme not downloaded: {scheme}")
        try:
            return installs.start(scheme, "gmlst", action="update")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/selection/panels")
    def selection_panels(request: Request) -> dict[str, Any]:
        """提交分析时用的轻量选项：当前默认 + 可用面板库 + gside 可选库（不含宿主机路径）。"""
        require_permission(request, Permission.TASK_SUBMIT)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_payload = pool.submit(_payload, include_admin=False)
            f_gside = pool.submit(_gside_payload)
            payload = f_payload.result()
            gside = f_gside.result()
        gside_options = [
            {
                "mode": row["mode"],
                "name": row["name"],
                "selector": row["selector"],
                "database": row["database"],
                "default": row["default"],
                "ready": row["ready"],
                "description": row["description"],
            }
            for row in gside["databases"]
        ]
        return {
            "panels": payload["panels"],
            "panel_groups": payload["panel_groups"],
            "panel_options": payload["panel_options"],
            "gside_databases": gside_options,
        }


def _task_routes(router: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901 — 路由族内聚；拆分收益低于可读性损失
    def _task_or_404(task_id: str) -> dict[str, Any]:
        try:
            return engine.get_task(TaskId(task_id))
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc

    def _ensure_task_access(request: Request, task: dict[str, Any]) -> None:
        from bacmap.interfaces.web.auth import principal_of
        from bacmap.store.users import Role

        principal = principal_of(request)
        if principal is None or principal.role is not Role.USER:
            return
        if str(task.get("submitted_by") or "") != principal.username:
            raise NotFound(f"no such task: {task.get('task_id', '')}")

    @router.get("/tasks")
    def list_tasks(
        request: Request,
        limit: int = 50,
        offset: int = 0,
        task_type: str = "",
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        off = _offset(offset)
        try:
            items = engine.list_tasks(
                _limit(limit, 500),
                offset=off,
                task_type=task_type,
                submitted_by=owner,
                sort=sort,
                order=order,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "items": items,
            "total": engine.count_tasks(task_type=task_type, submitted_by=owner),
            "offset": off,
            "limit": _limit(limit, 500),
        }

    @router.post("/tasks")
    def create_task(request: Request, body: TaskSubmitBody) -> dict[str, Any]:
        _require_csrf(request)
        principal = require_permission(request, Permission.TASK_SUBMIT)
        tt, params = submit_task_payload(
            body.task_type,
            body.samples,
            body.scope,
            body.panel_databases,
            species_mode=body.species_mode,
            species_escalation=body.species_escalation,
            species_mode_max=body.species_mode_max,
            species_db=body.species_db,
            taxonomy_validation=body.taxonomy_validation,
            pipeline=body.pipeline,
            skip_steps=body.skip_steps,
            tool_params=body.tool_params,
            input_assumptions=body.input_assumptions,
        )
        allow_species_db_paths = principal is None or has_permission(
            principal, Permission.DATA_READ_ALL
        )
        ensure_safe_species_db_selectors(
            params.get("species_db") or (), allow_paths=allow_species_db_paths
        )
        if params.get("pipeline"):
            from bacmap.store.pipelines import resolve_pipeline

            try:
                _pdef, pval = resolve_pipeline(
                    engine.home, str(params["pipeline"]), allow_file_path=False
                )
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(400, f"未知或无效分析流程模板: {exc}") from exc
            if not pval.valid:
                raise HTTPException(
                    400, f"分析流程模板校验失败: {'; '.join(pval.errors)}"
                )
            params["pipeline"] = _pdef.name
        if principal is not None:
            from bacmap.store.catalog import sample_owners
            from bacmap.store.users import Role

            if principal.role is Role.USER and tt not in (
                TaskType.ANALYZE,
                TaskType.REANALYZE,
            ):
                raise HTTPException(403, f"role user cannot submit {tt.value} tasks")
            if principal.role is Role.USER:
                canonical_samples = params.get("samples")
                if isinstance(canonical_samples, list):
                    requested = [str(s).strip() for s in canonical_samples if str(s).strip()]
                else:
                    samples = body.samples
                    requested = (
                        [str(s).strip() for s in samples if str(s).strip()]
                        if isinstance(samples, list)
                        else [s for s in str(samples).replace(",", " ").split() if s]
                    )
                owners = sample_owners(engine.home, requested) if requested else {}
                denied = [
                    s for s in requested
                    if owners.get(s, "") != principal.username
                ]
                if denied:
                    raise HTTPException(
                        403,
                        "samples are not assigned to you: " + ", ".join(denied[:5]),
                    )
            # 目录直入时新建的样本/菌株归提交者；已存在数据的 owner 不会被覆盖。
            params["owner_user_id"] = principal.username
        actor_name = actor(request, "web")
        try:
            tid = engine.submit(tt, params, actor_name)
        except (ValueError, NotImplementedError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return engine.get_task(tid)

    @router.get("/tasks/{task_id}")
    def get_task(request: Request, task_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        task = _task_or_404(task_id)
        _ensure_task_access(request, task)
        return task

    @router.post("/tasks/{task_id}/approve")
    def approve_task(request: Request, task_id: str, body: ApprovalBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.TASK_APPROVE)
        principal = principal_of(request)
        task = _task_or_404(task_id)
        _ensure_task_access(request, task)
        approver = principal.username if principal is not None else body.approver
        try:
            engine.approve(
                TaskId(task_id),
                approval_payload(approver, body.decision, body.signature, body.comment),
            )
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        return engine.get_task(TaskId(task_id))

    @router.post("/tasks/{task_id}/cancel")
    def cancel_task(request: Request, task_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.TASK_CONTROL)
        _ensure_task_access(request, _task_or_404(task_id))
        try:
            engine.cancel(TaskId(task_id))
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        return engine.get_task(TaskId(task_id))

    @router.post("/tasks/{task_id}/pause")
    def pause_task(request: Request, task_id: str) -> dict[str, Any]:
        """v1.10.22：用户暂停（工作流在下一边界收场，snakemake 跑完当前规则）。"""
        _require_csrf(request)
        require_permission(request, Permission.TASK_CONTROL)
        _ensure_task_access(request, _task_or_404(task_id))
        try:
            engine.pause(TaskId(task_id))
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        return engine.get_task(TaskId(task_id))

    @router.post("/tasks/{task_id}/resume")
    def resume_task(request: Request, task_id: str) -> dict[str, Any]:
        """v1.10.22：恢复 paused/failed(interrupted) 任务（同 run 目录续跑）。"""
        _require_csrf(request)
        require_permission(request, Permission.TASK_CONTROL)
        _ensure_task_access(request, _task_or_404(task_id))
        try:
            engine.resume(TaskId(task_id))
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        return engine.get_task(TaskId(task_id))


def _record_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """记录类任务（metadata/lab/knowledge）的 JSON 入口。"""

    @router.get("/records")
    def list_records(
        request: Request,
        limit: int = 50,
        offset: int = 0,
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        """记录任务列表（数据记录页分页；任务层只读视图）。"""
        require_permission(request, Permission.RECORD_WRITE)
        off = _offset(offset)
        return {
            "items": engine.list_tasks(
                _limit(limit, 500),
                offset=off,
                task_type="record",
                sort=sort,
                order=order,
            ),
            "total": engine.count_tasks(task_type="record"),
            "offset": off,
            "limit": _limit(limit, 500),
        }

    @router.get("/records/schema")
    def record_schema(request: Request) -> dict[str, Any]:
        """记录表单的可写字段清单（前端就地校验，避免提交后才报 unknown field）。"""
        require_permission(request, Permission.RECORD_WRITE)
        from bacmap.store.strain_metadata import METADATA_FIELDS
        from bacmap.tasks.records import LabResultRecord

        # 化验结果的业务字段 = 模型字段去掉控制字段（kind/归属/审计）
        control = {"kind", "subject_type", "subject_id", "extra", "owner_user_id"}
        lab_fields = [name for name in LabResultRecord.model_fields if name not in control]
        return {
            "metadata": list(METADATA_FIELDS),
            "lab_result": lab_fields,
        }

    @router.post("/records/{kind}")
    def create_record(request: Request, kind: str, body: RecordBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        params: dict[str, Any]
        if kind == "metadata":
            params = {
                "kind": "metadata",
                "strain_id": body.strain_id.strip(),
                "sample_id": (body.sample_id.strip() or body.strain_id.strip()),
                "fields": fields_from_text(body.fields),
            }
        elif kind == "lab":
            params = {
                "kind": "lab_result",
                "strain_id": body.strain_id.strip(),
                "category": body.category.strip(),
                "test_name": body.test_name.strip(),
                "result": body.result.strip(),
                "unit": body.unit.strip(),
            }
        elif kind == "knowledge-import":
            params = {
                "kind": "knowledge_import",
                "title": body.title.strip(),
                "identifier": body.identifier.strip(),
                "content": body.content.strip(),
            }
        elif kind == "knowledge-approve":
            if isinstance(body.entry_id, bool):
                raise HTTPException(400, "entry_id 必须是整数")
            try:
                raw_eid = (
                    body.entry_id
                    if isinstance(body.entry_id, int)
                    else str(body.entry_id).strip()
                )
                eid = int(raw_eid)
            except ValueError as exc:
                raise HTTPException(400, "entry_id 必须是整数") from exc
            if eid < 1 or eid > _SQLITE_INT64_MAX:
                raise HTTPException(
                    400, f"entry_id 必须是 1 至 {_SQLITE_INT64_MAX} 之间的整数"
                )
            params = {"kind": "knowledge_approve", "entry_id": eid}
        else:
            raise HTTPException(404, "未知的记录类型")
        try:
            tid = engine.submit(TaskType.RECORD, params, actor(request, "web"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return engine.get_task(tid)


def _plan_routes(router: APIRouter, plans: PlanService) -> None:
    def _ensure_plan_access(request: Request, record: Any) -> None:
        from bacmap.interfaces.web.auth import principal_of
        from bacmap.store.users import Role

        principal = principal_of(request)
        if principal is None or principal.role is not Role.USER:
            return
        if str(record.created_by or "") != principal.username:
            raise NotFound("no such plan")

    @router.get("/plans")
    def list_plans(request: Request, limit: int = 20) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        return {
            "items": [
                p.model_dump(mode="json")
                for p in plans.list_plans(_limit(limit), created_by=owner)
            ]
        }

    @router.get("/plans/{plan_id}")
    def get_plan(request: Request, plan_id: str, version: int | None = None) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        record = plans.get(plan_id, _clamp_int64(version))
        _ensure_plan_access(request, record)
        return record.model_dump(mode="json")

    @router.post("/plans/{plan_id}/confirm")
    def confirm_plan(request: Request, plan_id: str, body: ConfirmBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.PLAN_CONFIRM)
        confirmer_label = body.confirmer.strip() or "web"
        actor_name = actor(request, f"api:{confirmer_label}")
        ver = _clamp_int64_req(body.version)
        return plans.confirm(plan_id, ver, body.plan_hash, actor_name).model_dump(
            mode="json"
        )

    @router.post("/plans/{plan_id}/reject")
    def reject_plan(request: Request, plan_id: str, body: RejectBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.PLAN_CONFIRM)
        actor_name = actor(request, "api")
        ver = _clamp_int64_req(body.version)
        return plans.reject(plan_id, ver, body.reason, actor_name).model_dump(
            mode="json"
        )


def _chat_message_visible(
    payload: Mapping[str, Any], principal: Principal | None
) -> bool:
    """``chat.message`` 事件仅对会话属主可见（严格每用户隔离，管理员亦不可越权）。"""
    owner = str(payload.get("owner_user_id") or "").strip()
    if principal is None:
        return owner in ("", "local")
    allowed = {principal.username, principal.user_id} - {""}
    if principal.auth_method == "legacy_admin":
        allowed |= {"", "local"}
    return owner in allowed


def _row_to_event_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_type = str(row["type"])
    event_type = "chat.message" if raw_type == "chat.message" else EventType(raw_type).value
    return {
        "seq": int(row["seq"]),
        "event_id": str(row["event_id"]),
        "type": event_type,
        "occurred_at": str(row["occurred_at"]),
        "actor": str(row["actor"]),
        "task_id": str(row["task_id"]) if row["task_id"] is not None else None,
        "plan_id": str(row["plan_id"]) if row["plan_id"] is not None else None,
        "data_class": int(DataClass(int(row["data_class"]))),
        "payload": json.loads(str(row["payload_json"] or "{}")),
    }


def _event_routes(  # noqa: C901 — 路由族内聚
    router: APIRouter, engine: DbosTaskEngine, events: EventLog
) -> None:
    """领域事件读取/SSE。

    多用户可见性（步级实时推送配套）：analyst/admin 与旧令牌模式可见全部非对话事件；
    ``Role.USER`` 只看到**自己提交的任务**的事件以及**归属自己会话的 ``chat.message``**；
    所有角色的 ``chat.message`` 事件均严格按会话属主隔离（管理员亦不可看到他人对话事件）。
    """

    def _scope_user(request: Request) -> tuple[str | None, Principal | None]:
        """返回 ``(按提交者过滤的用户名或 None, 当前主体)``。"""
        from bacmap.store.users import Role

        principal = require_any(request, Permission.DATA_READ_ALL, Permission.DATA_READ)
        if principal is not None and principal.role is Role.USER:
            return principal.username, principal
        return None, principal

    def _visible_events(
        after: int,
        limit: int,
        task_id: str | None,
        plan_id: str | None,
        username: str | None,
        principal: Principal | None,
    ) -> tuple[list[dict[str, Any]], int]:
        bounded = max(1, min(limit, 500))
        visible: list[dict[str, Any]] = []
        scan_cursor = after
        last_scanned = after
        batch_size = max(bounded, 100)
        # 在 SQL 层 LEFT JOIN tasks 过滤归属（避免 >500 任务截断），并放行
        # chat.message 进入属主二次过滤，确保 Role.USER 收到自身自动解读通知且
        # 绝不向任何其他用户（含管理员）泄露他人会话事件。
        with contextlib.closing(sqlite3.connect(str(engine.db), timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            while len(visible) < bounded:
                clauses = ["e.seq > ?", "e.data_class <= ?"]
                params: list[Any] = [scan_cursor, int(DataClass.D4)]
                if username is not None:
                    clauses.append(
                        "((e.type != 'chat.message' AND t.submitted_by = ?)"
                        " OR e.type = 'chat.message')"
                    )
                    params.append(username)
                if task_id is not None:
                    clauses.append("e.task_id = ?")
                    params.append(task_id)
                if plan_id is not None:
                    clauses.append("e.plan_id = ?")
                    params.append(plan_id)
                params.append(batch_size)
                join_sql = (
                    " LEFT JOIN tasks t ON t.task_id = e.task_id"
                    if username is not None
                    else ""
                )
                rows = conn.execute(
                    f"SELECT e.* FROM events e{join_sql}"  # noqa: S608 — placeholders only
                    " WHERE " + " AND ".join(clauses) + " ORDER BY e.seq LIMIT ?",
                    params,
                ).fetchall()
                if not rows:
                    break
                for row in rows:
                    seq = int(row["seq"])
                    scan_cursor = seq
                    last_scanned = seq
                    item = _row_to_event_dict(row)
                    if item["type"] == "chat.message":
                        payload = item["payload"]
                        if not isinstance(payload, dict) or not _chat_message_visible(
                            payload, principal
                        ):
                            continue
                    visible.append(item)
                    if len(visible) >= bounded:
                        break
                if len(rows) < batch_size:
                    break
        return visible, last_scanned

    _SQLITE_INT64_MAX = (1 << 63) - 1

    def _clamp_seq(raw: int) -> int:
        if raw < 0:
            return 0
        if raw > _SQLITE_INT64_MAX:
            return _SQLITE_INT64_MAX
        return raw

    def _parse_event_id(raw: str, fallback: int) -> int:
        if not raw or not (raw.isascii() and raw.isdigit()):
            return _clamp_seq(fallback)
        digits = raw.lstrip("0")
        if not digits:
            return 0
        if len(digits) > 19:
            return _SQLITE_INT64_MAX
        return _clamp_seq(int(digits))

    @router.get("/events")
    def list_events(
        request: Request,
        after: int = 0,
        limit: int = 100,
        task_id: str | None = None,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        after = _clamp_seq(after)
        scope_user, principal = _scope_user(request)
        max_seq = events.last_seq()
        items, last_scanned = _visible_events(
            after, limit, task_id, plan_id, scope_user, principal
        )
        if items:
            last_seq = int(items[-1]["seq"])
        elif last_scanned > after:
            last_seq = last_scanned
        elif scope_user is not None and max_seq > after:
            # 本页没有可见事件：把游标推到当前最新 seq，避免轮询反复重扫
            # 同一个被过滤的区间（after 保持不变会无限重查）。
            last_seq = max_seq
        else:
            last_seq = after
        return {
            "events": items,
            "last_seq": last_seq,
            # v1.10.30：SSE 起点必须是最新 seq，否则会重放全部历史事件。
            "max_seq": max_seq,
        }

    @router.get("/events/stream")
    def stream_events(request: Request, after: int = 0, timeout: int = _SSE_MAX_S) -> Any:
        scope_user, principal = _scope_user(request)
        revalidate = make_stream_revalidator(request, principal)
        header = request.headers.get("last-event-id", "").strip()
        cursor = _parse_event_id(header, after)
        deadline = time.monotonic() + max(0, min(timeout, _SSE_MAX_S))

        def _poll() -> tuple[int, list[dict[str, Any]], bool]:
            # 每次轮询前重新校验连接凭据（会话/API token/账号禁用/角色变更），
            # 失效立即终止流，不把入口鉴权结果冻结到整个长连接生命周期。
            if not revalidate():
                return cursor, [], False
            # 同步引擎/SQLite 调用必须放在 worker 线程：DBOS retrieve_workflow
            # 在事件循环内会 RuntimeError，且阻塞轮询会卡住所有并发请求。
            engine.count_states()
            max_seq = events.last_seq()
            batch, last_scanned = _visible_events(
                cursor, 200, None, None, scope_user, principal
            )
            if batch:
                next_cursor = int(batch[-1]["seq"])
            elif max_seq > cursor:
                next_cursor = max(last_scanned, max_seq)
            else:
                next_cursor = cursor
            return next_cursor, batch, True

        async def gen() -> AsyncIterator[str]:
            nonlocal cursor
            # 异步生成器：同步迭代器会被 starlette 放进线程池执行——每条 SSE
            # 连接在存活期内独占一个线程池线程（time.sleep 阻塞），并发连接
            # 可耗尽线程池拖垮所有同步端点。asyncio.sleep 让出循环不占线程；
            # 轮询/对账/读表通过 to_thread 进入线程池，不阻塞事件循环。
            while True:
                cursor, batch, still_valid = await asyncio.to_thread(_poll)
                if not still_valid:
                    return
                for e in batch:
                    data = json.dumps(e, ensure_ascii=False)
                    yield f"id: {e['seq']}\nevent: {e['type']}\ndata: {data}\n\n"
                if time.monotonic() >= deadline:
                    return
                yield ": keepalive\n\n"
                await asyncio.sleep(_SSE_POLL_S)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


def _identity_routes(router: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901
    """样本/菌株身份模型只读接口（v1.10.27，P2）。

    现有 ``/samples`` 仍是"测序数据（library）"的分析结果视图（历史路径）；
    本组新接口提供 specimen → isolate → library 的上层实体浏览。
    """

    @router.get("/specimens")
    def specimens(
        request: Request,
        limit: int = 200,
        offset: int = 0,
        q: str = "",
        sort: str = "specimen_id",
        order: str = "asc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        off = _offset(offset)
        return {
            "items": specimen_rows(
                engine.home,
                _limit(limit, 500),
                off,
                query=q,
                owner_user_id=owner,
                sort=sort,
                order=order,
            ),
            "total": count_specimens(engine.home, query=q, owner_user_id=owner),
            "offset": off,
            "limit": _limit(limit, 500),
        }

    @router.get("/specimens/{specimen_id}")
    def specimen(request: Request, specimen_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        from bacmap.interfaces.web.rbac import can_access_owner
        from bacmap.store.wetlab_targets import target_owner

        owner = target_owner(engine.home, "specimen", specimen_id) or None
        if principal_of(request) is not None and not can_access_owner(request, owner):
            raise NotFound(f"no such specimen: {specimen_id}")
        data = specimen_detail(engine.home, specimen_id)
        if data is None:
            raise NotFound(f"no such specimen: {specimen_id}")
        return data

    @router.get("/isolates")
    def isolates(
        request: Request,
        limit: int = 500,
        offset: int = 0,
        q: str = "",
        species: str = "",
        sort: str = "isolate_id",
        order: str = "asc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        off = _offset(offset)
        return {
            "items": isolate_rows(
                engine.home,
                _limit(limit, 2000),
                off,
                query=q,
                owner_user_id=owner,
                species=species,
                sort=sort,
                order=order,
            ),
            "total": count_isolates(
                engine.home, query=q, owner_user_id=owner, species=species
            ),
            "offset": off,
            "limit": _limit(limit, 2000),
        }

    @router.get("/isolates/{isolate_id}")
    def isolate(request: Request, isolate_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        from bacmap.interfaces.web.rbac import can_access_owner
        from bacmap.store.catalog import owner_for_isolate

        owner = owner_for_isolate(engine.home, isolate_id) or None
        if principal_of(request) is not None and not can_access_owner(request, owner):
            raise NotFound(f"no such isolate: {isolate_id}")
        data = isolate_detail(engine.home, isolate_id)
        if data is None:
            raise NotFound(f"no such isolate: {isolate_id}")
        return data

    @router.post("/isolates/{isolate_id}/delete")
    def delete_isolate_route(request: Request, isolate_id: str) -> dict[str, Any]:
        """安全删除空菌株（经 TaskType.RECORD 审计落库；无关联数据；CSRF）。"""
        _require_csrf(request)
        require_permission(request, Permission.DATA_DELETE)
        from bacmap.tasks.engine.dbos_engine import wait_record_task

        record_params: dict[str, Any] = {
            "kind": "isolate_delete",
            "isolate_id": isolate_id,
        }
        actor_name = actor(request)
        try:
            tid = engine.submit(TaskType.RECORD, record_params, actor_name)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        result = wait_record_task(engine, tid, record_params, actor_name)
        if str(result.get("status") or "") == "FAILED":
            raise HTTPException(409, str(result.get("message") or "isolate delete failed"))
        if not result.get("deleted"):
            raise NotFound(f"no such isolate: {isolate_id}")
        return {
            "deleted": True,
            "isolate_id": str(result.get("isolate_id") or isolate_id),
            "task_id": str(tid),
        }

    @router.post("/specimens/{specimen_id}/delete")
    def delete_specimen_route(
        request: Request,
        specimen_id: str,
        body: SpecimenDeleteBody | None = None,
    ) -> dict[str, Any]:
        """删除样本（可信界面写操作，经 TaskType.RECORD 审计落库，需 CSRF；仅 admin）。"""
        _require_csrf(request)
        require_permission(request, Permission.DATA_DELETE)
        from bacmap.tasks.engine.dbos_engine import wait_record_task

        record_params: dict[str, Any] = {
            "kind": "specimen_delete",
            "specimen_id": specimen_id,
            "force": bool(body and body.force),
        }
        actor_name = actor(request)
        try:
            tid = engine.submit(TaskType.RECORD, record_params, actor_name)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        result = wait_record_task(engine, tid, record_params, actor_name)
        if str(result.get("status") or "") == "FAILED":
            raise HTTPException(409, str(result.get("message") or "specimen delete failed"))
        if not result.get("deleted"):
            raise NotFound(f"no such specimen: {specimen_id}")
        payload = {
            k: v
            for k, v in result.items()
            if k not in ("status", "kind", "message", "affected_strain_ids")
        }
        payload["task_id"] = str(tid)
        return payload

    @router.post("/specimens/assign")
    def assign_specimen(request: Request, body: SpecimenAssignBody) -> dict[str, Any]:
        """把菌株/测序数据关联到样本（可信界面写操作，经 TaskType.RECORD 审计落库，需 CSRF）。"""
        _require_csrf(request)
        require_permission(request, Permission.SPECIMEN_WRITE)
        from bacmap.tasks.engine.dbos_engine import wait_record_task

        db = Path(engine.home) / "data" / "bacmap.sqlite"
        owner: str | None = None
        if body.owner_user_id is not None:
            # 归属变更等同管理数据：仅管理员（DATA_DELETE 仅 admin 持有），
            # 且必须解析到真实账号并落规范用户名（大小写/空/不存在一律拒绝）。
            require_permission(request, Permission.DATA_DELETE)
            raw_owner = body.owner_user_id.strip()
            if not raw_owner:
                raise HTTPException(400, "owner_user_id must not be empty")
            from bacmap.store.users import UserService

            with UserService(db) as users:
                account = users.get_by_username(raw_owner)
            if account is None:
                raise HTTPException(400, f"unknown account: {body.owner_user_id}")
            owner = account.username

        specimen_id = body.specimen_id.strip()
        if not specimen_id:
            raise HTTPException(400, "specimen_id must not be empty")
        if not body.datasets and not body.isolates:
            raise HTTPException(400, "give at least one isolate or dataset")

        record_params: dict[str, Any] = {
            "kind": "specimen_assign",
            "specimen_id": specimen_id,
            "isolates": list(body.isolates),
            "datasets": list(body.datasets),
            "owner_user_id": owner or "",
        }
        actor_name = actor(request)
        try:
            tid = engine.submit(TaskType.RECORD, record_params, actor_name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        result = wait_record_task(engine, tid, record_params, actor_name)
        if str(result.get("status") or "") == "FAILED":
            raise HTTPException(400, str(result.get("message") or "specimen assign failed"))

        if owner is not None:
            from bacmap.store.specimens import SpecimenService
            from bacmap.store.strain_index import StrainGenotypeIndex

            with SpecimenService(db) as specimens:
                if not specimens.set_owner(specimen_id, owner):
                    raise NotFound(f"no such specimen: {specimen_id}")
            gom_db = Path(engine.home) / "gom.sqlite"
            if gom_db.is_file():
                with StrainGenotypeIndex(gom_db) as index:
                    index.set_owner(owner, specimen_id=specimen_id)
        return {
            "specimen_id": specimen_id,
            "updated": int(result.get("updated", 0)),
            "missing": sorted(str(m) for m in (result.get("missing") or [])),
            "task_id": str(tid),
        }

    @router.get("/search/identity")
    def identity_search_route(
        request: Request,
        q: str = "",
        specimen_offset: int = 0,
        specimen_limit: int = 50,
        isolate_offset: int = 0,
        isolate_limit: int = 50,
    ) -> dict[str, Any]:
        """统一检索：样本与菌株分页（SQL 文本检索，不再全表扫描）。"""
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        so = _offset(specimen_offset)
        io = _offset(isolate_offset)
        sl = _limit(specimen_limit, 100)
        il = _limit(isolate_limit, 100)
        return {
            "specimens": specimen_rows(
                engine.home, sl, so, query=q, owner_user_id=owner
            ),
            "isolates": isolate_rows(
                engine.home, il, io, query=q, owner_user_id=owner
            ),
            "specimen_total": count_specimens(
                engine.home, query=q, owner_user_id=owner
            ),
            "isolate_total": count_isolates(
                engine.home, query=q, owner_user_id=owner
            ),
            "specimen_offset": so,
            "isolate_offset": io,
            "specimen_limit": sl,
            "isolate_limit": il,
        }


def _evidence_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """运行记录与 GOM 的只读接口（v1.7.1，ADR-18/13）。"""

    @router.get("/runs")
    def runs(
        request: Request,
        limit: int = 20,
        offset: int = 0,
        sort: str = "started_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        off = _offset(offset)
        return {
            "items": list_runs(engine.home, _limit(limit), offset=off, sort=sort, order=order),
            "total": count_runs(engine.home),
            "offset": off,
            "limit": _limit(limit),
        }

    @router.get("/runs/{run_id}")
    def run(request: Request, run_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        data = run_detail(engine.home, run_id)
        if data is None:
            raise NotFound(f"no such run: {run_id}")
        # gvixb 入口只列真实存在的产物；任务未成功/结果目录缺失时为空列表。
        data["gvixb_views"] = run_visualizations(engine, run_id)
        return data

    @router.post("/runs/{run_id}/purge")
    def purge_run_artifacts_route(
        request: Request, run_id: str, dry_run: bool = False
    ) -> dict[str, Any]:
        """清理运行物理产物（CSRF）：保留运行记录与 GOM；最新 run 拒绝。"""
        _require_csrf(request)
        require_permission(request, Permission.DATA_DELETE)
        from bacmap.store.runs import purge_run_artifacts

        try:
            return purge_run_artifacts(
                engine.home, run_id, actor=actor(request, "api"), dry_run=dry_run
            )
        except KeyError as exc:
            raise NotFound(f"no such run: {run_id}") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/runs/{run_id}/compare")
    def run_compare(request: Request, run_id: str, other: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        data = compare_run_records(engine.home, run_id, other)
        if data is None:
            raise NotFound("one of the runs does not exist")
        return data

    @router.get("/gom/objects")
    def gom_objects(
        request: Request,
        type: str | None = None,
        limit: int = 100,
        offset: int = 0,
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        off = _offset(offset)
        return {
            "items": list_gom_objects(
                engine.home, type, _limit(limit, 500), off, sort=sort, order=order
            ),
            "total": count_gom_objects(engine.home, type),
            "offset": off,
            "limit": _limit(limit, 500),
        }

    @router.get("/gom/objects/{object_id}")
    def gom_one(
        request: Request, object_id: str, version: int | None = None
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        data = gom_object(engine.home, object_id, _clamp_int64(version))
        if data is None:
            raise NotFound(f"no such GOM object: {object_id}")
        # 仅当对象载荷指向本次运行且产物存在时非空（sample_analysis / cohort 类）。
        data["gvixb_views"] = gom_visualizations(engine, data)
        return data


def _snv_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """CheckM2 + gside 门控 SKA2 增量 SNV 溯源与预警的只读接口。"""

    @router.get("/snv/alerts")
    def snv_alerts(
        request: Request,
        species: str | None = None,
        sample_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """查询 CheckM2+gside 门控 SKA2 增量 SNV 近缘聚集预警（只读）。"""
        require_permission(request, Permission.DATA_READ_ALL)
        from bacmap.store.snv_index import SnvIndexStore

        db = engine.home / "data" / "snv.sqlite"
        if not db.is_file():
            return {"items": [], "total": 0}
        items = SnvIndexStore(db).list_alerts(
            species_code=species,
            sample_id=sample_id,
            status=status,
            limit=_limit(limit, 500),
        )
        return {"items": items, "total": len(items)}

    @router.get("/snv/neighbors/{sample_id}")
    def snv_neighbors(
        request: Request,
        sample_id: str,
        max_snps: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """查询单株的 CheckM2/gside 门控状态、SNP Address 与同物种近缘 SNV 邻居（只读）。"""
        require_permission(request, Permission.DATA_READ_ALL)
        from bacmap.store.snv_index import SnvIndexStore

        db = engine.home / "data" / "snv.sqlite"
        if not db.is_file():
            raise NotFound(f"no SNV profile for sample: {sample_id}")
        store = SnvIndexStore(db)
        profile = store.get_profile(sample_id)
        if profile is None:
            raise NotFound(f"no SNV profile for sample: {sample_id}")
        neighbors = store.neighbors_of(
            sample_id, max_snps=_clamp_int64(max_snps), limit=_limit(limit, 500)
        )
        return {"profile": profile, "neighbors": neighbors}

