"""Authentication and user-management routes for ``/api/v1``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from bacmap.application.errors import NotFound
from bacmap.interfaces.web._api_common import (
    LoginBody,
    TokenCreateBody,
    UserCreateBody,
    UserDisabledBody,
    UserPasswordBody,
    UserRoleBody,
    _audit,
    _clear_login_failures,
    _login_blocked,
    _login_key,
    _login_try_begin,
    _personal_login,
    _require_csrf,
    _user_payload,
)
from bacmap.interfaces.web.auth import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    principal_of,
    revoke_principal_session,
)
from bacmap.interfaces.web.rbac import Permission, actor, require_permission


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
            "authenticated": True
            if not cfg.enabled
            else _request_authenticated(request, cfg),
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
                    "permissions": sorted(
                        p.value for p in permissions_for(principal.role)
                    ),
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
