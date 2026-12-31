"""Shared Pydantic request bodies, auth/audit helpers, and pagination bounds for ``/api/v1``."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from bacmap.interfaces.gvixb import (
    GvixbLink,
    latest_annotation_link,
    latest_genome_link,
)
from bacmap.interfaces.web.auth import (
    LOGIN_MAX_FAILURES,
    LOGIN_MAX_KEYS,
    LOGIN_THROTTLE,
    LOGIN_WINDOW_S,
    SESSION_COOKIE,
    clear_login_failures,
    login_failure_key,
    login_is_blocked,
    login_try_begin,
    record_login_failure,
    require_csrf,
)
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

logger = logging.getLogger("bacmap.interfaces.web.api")

API_VERSION = "1"
_STATUS = {"validation_error": 400, "not_found": 404, "conflict": 409}
_SSE_MAX_S = 300
# 保留旧模块级名字供调用/测试；真实存储是 auth.LoginThrottle（线程安全+有界 TTL）。
_LOGIN_WINDOW_S = LOGIN_WINDOW_S
_LOGIN_MAX_FAILURES = LOGIN_MAX_FAILURES
_LOGIN_MAX_KEYS = LOGIN_MAX_KEYS
_login_failures = LOGIN_THROTTLE.entries
_SQLITE_INT64_MAX = (1 << 63) - 1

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


def _api_error_code(status: int) -> str:
    return _API_ERROR_CODES.get(status, f"http_{status}")
