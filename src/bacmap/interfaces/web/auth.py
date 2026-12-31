"""Web 浏览器端鉴权（cookie 会话 + CSRF）与 Bearer 兼容（ADR-14；§10 v1.4.15）。

- ``BACMAP_WEB_AUTH=bearer``（默认，向后兼容）：仅 ``Authorization: Bearer``（API 客户端）；
- ``BACMAP_WEB_AUTH=personal``（v1.10.54）：个人模式，访问密钥（scrypt 哈希）登录，
  内置 ``owner``（admin）会话；
- ``BACMAP_WEB_AUTH=cookie``：浏览器可登录（``/login``）→ 签名会话 cookie；每次状态变更
  POST 需 CSRF 同步令牌（``csrf`` 表单字段 == ``bacmap_csrf`` cookie）+ Origin/Referer 校验。
- 会话 cookie：``HttpOnly; SameSite=Strict; Path=/``，值为 ``sid.exp.sig``（HMAC-SHA256），
  无状态、无需服务端会话表；登录即换新 sid（防会话固定）。``BACMAP_WEB_COOKIE_SECURE=1``
  在 TLS 部署下加 ``Secure``。签名密钥取 ``BACMAP_WEB_SECRET``，缺省由 token 派生。
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from urllib.parse import quote, urlparse

from starlette.requests import Request

from bacmap.interfaces._security import consteq
from bacmap.store.users import Role, User, UserService

_logger = logging.getLogger(__name__)

SESSION_COOKIE = "bacmap_session"
CSRF_COOKIE = "bacmap_csrf"
SESSION_TTL_S = 12 * 3600
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
LOGIN_WINDOW_S = 300.0
LOGIN_MAX_FAILURES = 10
LOGIN_MAX_KEYS = 4096

# 控制台登录页（Vue SPA 路由）：未登录的浏览器导航 303 到这里；登录/状态接口
# 必须免鉴权，否则登录页自身拿不到状态（v1.10.28）。
LOGIN_PATH = "/console/login"
PUBLIC_PATHS = frozenset(
    {
        "/login",
        LOGIN_PATH,
        "/api/v1/auth/status",
        "/api/v1/auth/login",
        "/api/v1/auth/logout",
        # 控制台静态伞文件：登录页也要能加载（否则首屏主题脚本 401 失效）
        "/console/theme-init.js",
        "/console/favicon.svg",
    }
)


@dataclass(frozen=True)
class Principal:
    """已认证主体（账号模式）；``auth_method`` 为 session/api_token/legacy_admin。"""

    user_id: str
    username: str
    role: Role
    display_name: str = ""
    auth_method: str = "session"
    session_hash: str = ""

    @property
    def label(self) -> str:
        return self.display_name or self.username

    @property
    def is_admin(self) -> bool:
        return self.role is Role.ADMIN

    @property
    def can_manage_data(self) -> bool:
        return self.role in (Role.ADMIN, Role.ANALYST, Role.RESEARCHER)


def principal_of(request: Request) -> Principal | None:
    """从 ASGI state 读取主体；未启用账号模式/旧令牌模式返回 None。"""
    value = getattr(request.state, "principal", None)
    return value if isinstance(value, Principal) else None


def user_to_principal(user: User, *, auth_method: str = "session",
                     session_hash: str = "") -> Principal:
    return Principal(
        user_id=user.user_id,
        username=user.username,
        role=user.role,
        display_name=user.display_name,
        auth_method=auth_method,
        session_hash=session_hash,
    )


def revoke_principal_session(
    request: Request, principal: Principal | None = None
) -> None:
    """撤销当前主体的服务端会话（账号/个人模式的 cookie 会话）。

    cookie 模式是无状态签名会话，没有 ``session_hash``/会话表，直接跳过。
    """
    principal = principal if principal is not None else principal_of(request)
    if principal is None or not principal.session_hash:
        return
    factory = getattr(request.app.state, "users_factory", None)
    if factory is None:
        return
    with factory() as users:
        users.revoke_session(principal.session_hash)


class LoginThrottle:
    """Thread-safe, bounded TTL login-failure counter.

    Failures expire after ``window_s``; pruning scans all keys so a flood of
    random usernames cannot grow memory without bound. ``max_keys`` is a hard
    cap on tracked keys.
    """

    def __init__(
        self,
        *,
        window_s: float = LOGIN_WINDOW_S,
        max_failures: int = LOGIN_MAX_FAILURES,
        max_keys: int = LOGIN_MAX_KEYS,
        max_keys_per_ip: int = 64,
    ) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, list[float]] = {}
        self._window_s = window_s
        self._max_failures = max_failures
        self._max_keys = max_keys
        self._max_keys_per_ip = max(1, min(max_keys_per_ip, max_keys))
        self._last_prune = 0.0

    @staticmethod
    def _ip_of(key: str) -> str:
        return key.rsplit("|", 1)[1] if "|" in key else ""

    @property
    def entries(self) -> dict[str, list[float]]:
        return self._entries

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._window_s
        stale = [
            key
            for key, stamps in self._entries.items()
            if not any(stamp > cutoff for stamp in stamps)
        ]
        for key in stale:
            self._entries.pop(key, None)
        self._last_prune = now

    def _recent_locked(self, key: str, now: float) -> list[float]:
        recent = [
            stamp
            for stamp in self._entries.get(key, [])
            if now - stamp < self._window_s
        ]
        if recent:
            self._entries[key] = recent
        else:
            self._entries.pop(key, None)
        return recent

    def _evict_unblocked_locked(self, now: float, *, ip: str | None = None) -> bool:
        victim: str | None = None
        victim_rank: tuple[int, float] | None = None
        for k, stamps in self._entries.items():
            if ip is not None and self._ip_of(k) != ip:
                continue
            recent = [s for s in stamps if now - s < self._window_s]
            if len(recent) >= self._max_failures:
                continue
            rank = (len(recent), max(recent) if recent else 0.0)
            if victim_rank is None or rank < victim_rank:
                victim = k
                victim_rank = rank
        if victim is None:
            return False
        self._entries.pop(victim, None)
        return True

    def _prepare_insert_locked(self, key: str, now: float) -> bool:
        pruned = False
        if now - self._last_prune >= 1.0 or len(self._entries) >= self._max_keys:
            self._prune_locked(now)
            pruned = True
        if key in self._entries:
            return True
        ip = self._ip_of(key)
        if ip:
            ip_count = sum(1 for k in self._entries if self._ip_of(k) == ip)
            if ip_count >= self._max_keys_per_ip and not pruned:
                self._prune_locked(now)
                ip_count = sum(1 for k in self._entries if self._ip_of(k) == ip)
            if ip_count >= self._max_keys_per_ip:
                # Never evict an active failure counter for the same IP:
                # evicting an unblocked (max_failures - 1) key lets a single IP
                # reset lockout by spraying dummy usernames.
                return False
        if len(self._entries) >= self._max_keys:
            return self._evict_unblocked_locked(now)
        return True

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if now - self._last_prune >= 1.0 or len(self._entries) >= self._max_keys:
                self._prune_locked(now)
            recent = self._recent_locked(key, now)
            return len(recent) >= self._max_failures

    def try_begin(self, key: str) -> bool:
        """Atomically check the window and book one attempt before credential work.

        The booked timestamp is retained on failure and cleared on success; this
        closes the race where N concurrent wrong-password requests all pass a
        separate ``blocked()`` check before any failure is recorded.
        Never evicts an actively blocked key; fails closed if the table is full
        of blocked keys.
        """
        now = time.monotonic()
        with self._lock:
            if not self._prepare_insert_locked(key, now):
                return False
            recent = self._recent_locked(key, now)
            if len(recent) >= self._max_failures:
                return False
            self._entries.setdefault(key, []).append(now)
            return True

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            if not self._prepare_insert_locked(key, now):
                return
            self._entries.setdefault(key, []).append(now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()
            self._last_prune = 0.0


LOGIN_THROTTLE = LoginThrottle()


def login_failure_key(request: Request, username: str) -> str:
    ip = request.client.host if request.client else ""
    return f"{username.strip().lower()}|{ip}"


def login_is_blocked(key: str) -> bool:
    return LOGIN_THROTTLE.blocked(key)


def login_try_begin(key: str) -> bool:
    """Atomically reserve one login attempt for ``key`` (see ``LoginThrottle``)."""
    return LOGIN_THROTTLE.try_begin(key)


def record_login_failure(key: str) -> None:
    LOGIN_THROTTLE.record_failure(key)


def clear_login_failures(key: str) -> None:
    LOGIN_THROTTLE.clear(key)

# 回环绑定（文档化的免鉴权单机形态；ADR-16 默认只绑本机）
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})
_WILDCARD_BINDS = frozenset({"", "0.0.0.0", "::"})  # noqa: S104 — 仅用于识别通配绑定
ALLOWED_HOSTS_ENV = "BACMAP_WEB_ALLOWED_HOSTS"


def require_auth_when_exposed(
    host: str, token: str | None, *, prog: str = "bacmap start web"
) -> None:
    """非回环绑定且未配置 token 时拒绝启动（对齐 MCP HTTP 的 fail-fast，ADR-14/16）。

    ``BACMAP_DEBUG=1`` 或 ``[debug] enabled=true`` 时放行（开发模式），但会打印醒目警告。
    回环免鉴权是文档化的单机形态；非回环一旦放开，任务提交/审批签名就
    暴露给整个网段——漏配 token 不应静默降级为无鉴权（v1.4.13 巡检后收紧）。
    """
    from bacmap.config import debug_mode, debug_warning

    if debug_mode():
        _logger.warning(debug_warning(prog))
        return
    mode = (os.environ.get("BACMAP_WEB_AUTH") or "").strip().lower()
    if token or mode in {"accounts", "personal"} or host in _LOOPBACK_HOSTS:
        return
    from bacmap.interfaces.i18n import T

    raise SystemExit(
        T(
            f"[{prog}] refusing to start: bound to non-loopback address {host!r} "
            "without an auth token.\n"
            f"Set BACMAP_WEB_TOKEN (or the env var named by --token-env) and restart, "
            "or bind a loopback address (--host 127.0.0.1).",
            f"[{prog}] 拒绝启动：绑定非本机地址 {host!r} 但未设置鉴权 token。\n"
            "请设置 BACMAP_WEB_TOKEN（或 --token-env 指定的环境变量）后重启，"
            "或改绑回环地址（--host 127.0.0.1）。",
        )
    )


def _sign(secret: str, sid: str, exp: int) -> str:
    return hmac.new(secret.encode(), f"{sid}.{exp}".encode(), sha256).hexdigest()


def issue_session(secret: str, ttl: int = SESSION_TTL_S) -> str:
    """签发会话 cookie 值 ``sid.exp.sig``（登录时调用，登录即换新 sid）。"""
    sid = secrets.token_urlsafe(24)
    exp = int(time.time()) + ttl
    return f"{sid}.{exp}.{_sign(secret, sid, exp)}"


def verify_session(secret: str, value: str) -> bool:
    """校验签名与过期时间（常量时间比较签名）。"""
    parts = (value or "").split(".")
    if len(parts) != 3:
        return False
    sid, exp_s, sig = parts
    if not sid:
        return False
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    return consteq(sig, _sign(secret, sid, exp))


@dataclass(frozen=True)
class WebAuthConfig:
    enabled: bool
    mode: str  # "bearer" | "cookie" | "accounts" | "personal"
    token: str
    secret: str
    cookie_secure: bool
    ttl_s: int = SESSION_TTL_S
    accounts: bool = False
    personal: bool = False

    @classmethod
    def from_env(
        cls, token: str | None, env: Mapping[str, str] | None = None
    ) -> WebAuthConfig:
        env = os.environ if env is None else env
        from bacmap.config import debug_mode

        if debug_mode():
            # 开发模式：完全免鉴权/免 CSRF。中间件不会挂载，Web 页面直接可访问。
            return cls(
                enabled=False,
                mode="bearer",
                token="",
                secret="",
                cookie_secure=False,
            )
        tok = token or ""
        mode = (env.get("BACMAP_WEB_AUTH") or "bearer").strip().lower()
        if mode not in ("bearer", "cookie", "accounts", "personal"):
            # 静默回退会掩盖配置错误（如 cookie 拼错落回 bearer，浏览器 401 难排查）。
            _logger.warning(
                "invalid BACMAP_WEB_AUTH=%r (expected 'bearer', 'cookie', 'accounts'"
                " or 'personal'); falling back to 'bearer'",
                mode,
            )
            mode = "bearer"
        secret = env.get("BACMAP_WEB_SECRET") or ""
        if not secret:
            secret = sha256(f"bacmap-web:{tok}".encode()).hexdigest() if tok else ""
        return cls(
            enabled=bool(tok) or mode in {"accounts", "personal"},
            mode=mode,
            token=tok,
            secret=secret,
            cookie_secure=env.get("BACMAP_WEB_COOKIE_SECURE") == "1",
            accounts=mode == "accounts",
            personal=mode == "personal",
        )

    def bearer_ok(self, provided: str) -> bool:
        # provided 来自 latin-1 解码的请求头，重新编码即还原线字节；
        # expected 走 UTF-8——token 含非 latin-1 字符不再编码崩溃 → 500。
        if not self.token:
            return False
        return hmac.compare_digest(
            provided.encode("latin-1"), f"Bearer {self.token}".encode()
        )

    def cookie_ok(self, value: str) -> bool:
        return bool(self.secret) and verify_session(self.secret, value)

    def session_cookie_kwargs(self) -> dict[str, Any]:
        return {
            "httponly": True,
            "samesite": "strict",
            "secure": self.cookie_secure,
            "path": "/",
            "max_age": self.ttl_s,
        }

    def csrf_cookie_kwargs(self) -> dict[str, Any]:
        # CSRF cookie 需被页面读取填入表单，故 non-HttpOnly；SameSite=Strict 防跨站。
        return {
            "httponly": False,
            "samesite": "strict",
            "secure": self.cookie_secure,
            "path": "/",
        }


def request_authenticated(request: Request, cfg: WebAuthConfig) -> bool:
    """请求是否已通过鉴权（账号主体 / Bearer 头 / cookie 会话）。"""
    if principal_of(request) is not None:
        return True
    header = request.headers.get("authorization", "")
    if header and cfg.bearer_ok(header):
        return True
    if cfg.mode == "cookie":
        return cfg.cookie_ok(request.cookies.get(SESSION_COOKIE, ""))
    return False


def make_stream_revalidator(
    request: Request, expected: Principal | None
) -> Callable[[], bool]:
    """Build a thread-safe revalidation callback for long-lived SSE streams.

    The callback re-resolves the connection's original credential from a
    snapshot (never from mutable request state) and verifies that the account,
    session/token and role are still valid.  A disabled account, revoked
    session/API token, password reset, logout or role change makes it return
    ``False`` so the caller can close the stream before delivering more data.
    """
    cfg: WebAuthConfig = request.app.state.web_auth
    factory = getattr(request.app.state, "users_factory", None)
    header = request.headers.get("authorization", "")
    cookie = request.cookies.get(SESSION_COOKIE, "")

    def valid() -> bool:
        if not cfg.enabled:
            return True
        if expected is None:
            if header and cfg.bearer_ok(header):
                return True
            if cfg.mode == "cookie":
                return cfg.cookie_ok(cookie)
            return False
        if expected.auth_method == "legacy_admin":
            return bool(header) and cfg.bearer_ok(header)
        if expected.auth_method == "api_token":
            if not header.lower().startswith("bearer ") or factory is None:
                return False
            token = header[7:].strip()
            if not token:
                return False
            with factory() as users:
                user = users.resolve_api_token(token)
            return bool(
                user is not None
                and user.user_id == expected.user_id
                and user.username == expected.username
                and user.role is expected.role
            )
        if expected.auth_method == "session":
            if not cookie or factory is None:
                return False
            with factory() as users:
                resolved = users.resolve_session(cookie)
            if resolved is None:
                return False
            user, session_hash = resolved
            return bool(
                session_hash == expected.session_hash
                and user.user_id == expected.user_id
                and user.username == expected.username
                and user.role is expected.role
            )
        return False

    return valid


def operator_label(cfg: WebAuthConfig, principal: Principal | None = None) -> str:
    """操作员标识：账号模式显示用户名；旧令牌模式显示令牌指纹（不泄露令牌本体）。"""
    if principal is not None:
        return principal.label
    if not cfg.token:
        return ""
    return "operator-" + sha256(cfg.token.encode()).hexdigest()[:8]


def _headers(scope: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in scope.get("headers", []):
        out[key.decode("latin-1").lower()] = value.decode("latin-1")
    return out


def _cookies(scope: dict[str, Any]) -> dict[str, str]:
    from starlette.requests import cookie_parser

    cookie_parts = [
        value.decode("latin-1")
        for key, value in scope.get("headers", [])
        if key.lower() == b"cookie"
    ]
    if not cookie_parts:
        return {}
    try:
        return cookie_parser("; ".join(cookie_parts))
    except Exception:
        return {}


_UNAUTHORIZED_HTML = """<!doctype html><html lang="zh"><meta charset="utf-8">
<title>401 · bacmap</title>
<body style="font-family:system-ui,-apple-system,sans-serif;max-width:44em;
margin:3em auto;padding:0 1em;line-height:1.6">
<h1>401 · 需要认证</h1>
<p>当前 Web 控制台为 <b>bearer 模式</b>（仅 <code>Authorization: Bearer</code>）。
浏览器请任选：</p>
<ul>
  <li>设置 <code>BACMAP_WEB_AUTH=cookie</code> 后重启，再访问
      <a href="/login">/login</a> 登录；</li>
  <li>或用 API 方式：<code>curl -H "Authorization: Bearer &lt;token&gt;" …</code>。</li>
</ul>
<p><a href="/login">/login</a> · <a href="/">返回首页</a></p>
</body></html>""".encode()


# 普通用户不可进入的管理/全库视图（服务端硬边界；前端隐藏只是体验）。
# 注意：``/api/v1/events`` 自步级实时推送起**不在**此清单——事件路由内部
# 对 Role.USER 按"仅自己提交的任务"过滤（见 api._event_routes 的 ownership
# 过滤），普通用户需要订阅自己任务的步级进度；其余全库视图维持硬拒绝。
_USER_DENIED_PREFIXES = (
    "/api/v1/research",
    "/api/v1/runs",
    "/api/v1/gom",
    "/api/v1/gvixb",
    "/api/v1/stats",
    "/api/v1/records",
    "/api/v1/users",
    "/gvixb",
    "/research",
    "/legacy",
)


class WebAuthMiddleware:
    """浏览器(cookie) + API(Bearer) 双通道鉴权；``accounts`` 模式走账号会话/令牌。"""

    def __init__(
        self,
        app: Any,
        cfg: WebAuthConfig,
        *,
        users_factory: Any = None,
    ) -> None:
        if not cfg.enabled:
            raise ValueError("WebAuthMiddleware 需要非空 token 或 accounts 模式")
        self._app = app
        self._cfg = cfg
        self._users_factory = users_factory

    def _extract_credential(self, scope: dict[str, Any]) -> tuple[str, str]:
        header = _headers(scope).get("authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip(), "api_token"
        if self._cfg.accounts or self._cfg.personal:
            return _cookies(scope).get(SESSION_COOKIE, ""), "session"
        return "", ""

    def _resolve_principal_credential(self, token: str, method: str) -> Principal | None:
        if self._users_factory is None or not token:
            return None
        users: UserService = self._users_factory()
        try:
            if method == "api_token":
                user = users.resolve_api_token(token)
                return user_to_principal(user, auth_method="api_token") if user else None
            resolved = users.resolve_session(token)
            if resolved is None:
                return None
            user, session_hash = resolved
            return user_to_principal(
                user, auth_method="session", session_hash=session_hash
            )
        finally:
            users.close()

    def _resolve_principal(self, scope: dict[str, Any]) -> Principal | None:
        """解析账号主体；账号服务不可用时返回 None（请求随后 401）。"""
        token, method = self._extract_credential(scope)
        return self._resolve_principal_credential(token, method)

    def _authenticated(self, scope: dict[str, Any]) -> bool:
        header = _headers(scope).get("authorization", "")
        if header and self._cfg.bearer_ok(header):
            # 旧部署令牌在 accounts 模式下作为服务账号（全部权限），
            # 便于脚本/监控继续工作；普通用户应使用个人 API 令牌。
            scope.setdefault("state", {})["principal"] = Principal(
                user_id="system",
                username=operator_label(self._cfg),
                role=Role.ADMIN,
                display_name="deployment token",
                auth_method="legacy_admin",
            )
            return True
        if self._cfg.accounts or self._cfg.personal:
            principal = self._resolve_principal(scope)
            if principal is not None:
                state = scope.setdefault("state", {})
                state["principal"] = principal
                return True
            return False
        if self._cfg.mode == "cookie":
            return self._cfg.cookie_ok(_cookies(scope).get(SESSION_COOKIE, ""))
        return False

    async def _authenticate_async(self, scope: dict[str, Any]) -> bool:
        """ASGI-safe auth: offload SQLite account/session lookups to worker thread."""
        header = _headers(scope).get("authorization", "")
        if header and self._cfg.bearer_ok(header):
            scope.setdefault("state", {})["principal"] = Principal(
                user_id="system",
                username=operator_label(self._cfg),
                role=Role.ADMIN,
                display_name="deployment token",
                auth_method="legacy_admin",
            )
            return True
        if self._cfg.accounts or self._cfg.personal:
            token, method = self._extract_credential(scope)
            if not token:
                return False
            principal = await asyncio.to_thread(
                self._resolve_principal_credential, token, method
            )
            if principal is not None:
                scope.setdefault("state", {})["principal"] = principal
                return True
            return False
        if self._cfg.mode == "cookie":
            return self._cfg.cookie_ok(_cookies(scope).get(SESSION_COOKIE, ""))
        return False

    @staticmethod
    def _accepts_html(scope: dict[str, Any]) -> bool:
        return "text/html" in _headers(scope).get("accept", "")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = str(scope.get("method", "GET")).upper()
        # 主题清单/CSS 是本地静态资源；登录页的首屏主题脚本也要能加载。
        # 安装/删除不走这个匿名分支，仍由路由层 THEME_MANAGE 权限保护。
        theme_asset = (
            (path == "/api/v1/themes" or path.startswith("/api/v1/themes/"))
            and method in SAFE_METHODS
        )
        if path in PUBLIC_PATHS or theme_asset or path.startswith(
            ("/static/", "/console/assets/")
        ):
            # /auth/status 是公开路径，但仍需要解析已有会话以返回角色/用户名
            #（只放行请求，不等于匿名）。
            if (self._cfg.accounts or self._cfg.personal) and path in (
                "/api/v1/auth/status", "/api/v1/auth/logout"
            ):
                await self._authenticate_async(scope)
            await self._app(scope, receive, send)
            return
        if await self._authenticate_async(scope):
            principal = scope.get("state", {}).get("principal")
            if (
                isinstance(principal, Principal)
                and principal.role is Role.USER
                and any(path.startswith(p) for p in _USER_DENIED_PREFIXES)
            ):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"application/json; charset=utf-8")
                        ],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b'{"code":"forbidden","error":"permission denied"}',
                    }
                )
                return
            await self._app(scope, receive, send)
            return
        method = str(scope.get("method", "GET")).upper()
        # 只有 cookie 模式存在"浏览器登录"：HTML 导航 303 到 /login。
        # bearer 模式若也跳转，会与 /login 的"非 cookie 模式回首页"形成重定向死循环
        #（v1.4.15 引入的缺陷，v1.4.25 修复）。
        if (
            method in SAFE_METHODS
            and self._accepts_html(scope)
            and self._cfg.mode in ("cookie", "accounts", "personal")
        ):
            location = LOGIN_PATH + "?next=" + quote(path, safe="/")
            await send(
                {
                    "type": "http.response.start",
                    "status": 303,
                    "headers": [
                        (b"location", location.encode("latin-1")),
                        (b"content-type", b"text/plain; charset=utf-8"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b"redirecting to /login"})
            return
        if path == "/api/v1" or path.startswith("/api/v1/"):
            # 版本化 JSON API：未认证也返回统一 JSON 信封，而不是纯文本。
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": (
                        b'{"code":"unauthorized",'
                        b'"error":"authentication required"}'
                    ),
                }
            )
            return
        if self._accepts_html(scope):
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"text/html; charset=utf-8"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": _UNAUTHORIZED_HTML})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"www-authenticate", b"Bearer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"unauthorized"})


def _valid_port(raw_port: str) -> bool:
    if not raw_port or not raw_port.isascii() or not raw_port.isdigit():
        return False
    port = int(raw_port)
    return 1 <= port <= 65535


def normalize_host(value: str) -> str:
    """Host 头/绑定地址 → 小写主机名（严格校验方括号 IPv6 与端口；非法返回空串）。"""
    import ipaddress

    v = value.strip().lower()
    if not v:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "@/\\?#" for ch in v):
        return ""
    if v.startswith("["):
        end = v.find("]")
        if end == -1:
            return ""
        inner = v[1:end]
        rest = v[end + 1 :]
        if rest and (not rest.startswith(":") or not _valid_port(rest[1:])):
            return ""
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            return ""
        return inner
    if v.count(":") > 1:
        # Bare IPv6 address (e.g., bind_host="::1" or "::")
        try:
            ipaddress.IPv6Address(v)
        except ValueError:
            return ""
        return v
    if v.count(":") == 1:
        host_part, port_part = v.split(":", 1)
        if not host_part or not _valid_port(port_part):
            return ""
        v = host_part
    return v.rstrip(".")


def _canonical_netloc(raw_netloc: str, scheme: str) -> str:
    """Normalize host[:port] by lowercasing and stripping default :80/:443."""
    import ipaddress

    s = raw_netloc.strip().lower()
    if not s or any(ch.isspace() or ch in "@/\\?#" for ch in s):
        return ""
    default_port = "443" if scheme == "https" else ("80" if scheme == "http" else "")
    if s.startswith("["):
        end = s.find("]")
        if end == -1:
            return ""
        inner = s[1:end]
        rest = s[end + 1 :]
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            return ""
        if not rest:
            return f"[{inner}]"
        if not rest.startswith(":") or not _valid_port(rest[1:]):
            return ""
        port = rest[1:]
        return f"[{inner}]" if port == default_port else f"[{inner}]:{port}"
    if s.count(":") == 1:
        host_part, port_part = s.split(":", 1)
        if not host_part or not _valid_port(port_part):
            return ""
        host_part = host_part.rstrip(".")
        return host_part if port_part == default_port else f"{host_part}:{port_part}"
    if ":" in s:
        return ""
    return s.rstrip(".")


def is_same_origin(request: Request) -> bool:
    """Verify request Origin/Referer & Sec-Fetch-Site match Host (default-port aware)."""
    site = request.headers.get("sec-fetch-site", "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return False
    source = request.headers.get("origin", "") or request.headers.get("referer", "")
    if not source:
        return True
    parsed = urlparse(source)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    src_norm = _canonical_netloc(parsed.netloc, parsed.scheme)
    host_norm = _canonical_netloc(request.headers.get("host", ""), parsed.scheme)
    return bool(src_norm) and bool(host_norm) and src_norm == host_norm


def web_allowed_hosts(
    bind_host: str, *, allow_any: bool, env: Mapping[str, str] | None = None
) -> frozenset[str] | None:
    """Web 控制台 Host 白名单（防 DNS rebinding）；``None`` = 不校验。

    回环名 + 绑定地址（通配绑定时加本机主机名）+ ``BACMAP_WEB_ALLOWED_HOSTS``
    （逗号分隔，反向代理/局域网域名用）。``*`` 仅在已启用鉴权时生效：无鉴权
    的控制台关掉 Host 校验等于把数据交给任意网页。
    """
    env = os.environ if env is None else env
    hosts = set(_LOOPBACK_HOSTS)
    bind = normalize_host(bind_host)
    if bind in _WILDCARD_BINDS:
        hosts.update(normalize_host(n) for n in (socket.gethostname(), socket.getfqdn()))
    else:
        hosts.add(bind)
    for item in (env.get(ALLOWED_HOSTS_ENV) or "").split(","):
        item = item.strip()
        if item == "*":
            if allow_any:
                return None
            _logger.warning(
                "%s='*' ignored: Web auth is disabled, Host checking stays on",
                ALLOWED_HOSTS_ENV,
            )
        elif item:
            hosts.add(normalize_host(item))
    hosts.discard("")
    return frozenset(hosts)


class HostAllowlistMiddleware:
    """纯 ASGI：Host 头不在白名单即 400（DNS rebinding 防护，对齐 MCP HTTP）。"""

    def __init__(self, app: Any, allowed_hosts: frozenset[str]) -> None:
        self._app = app
        self._allowed = allowed_hosts

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        hosts = [
            value.decode("latin-1")
            for key, value in scope.get("headers", [])
            if key.lower() == b"host"
        ]
        host = normalize_host(hosts[0]) if len(hosts) == 1 else ""
        if host and host in self._allowed:
            await self._app(scope, receive, send)
            return
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 400,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")],
            }
        )
        await send({"type": "http.response.body", "body": b"invalid host header"})


def _cross_site_browser_request(request: Request) -> bool:
    """无鉴权模式下识别浏览器跨站请求（Sec-Fetch-Site → 自定义头 → Origin/Referer）。

    自定义 ``X-CSRF-Token`` 头跨源必须过 CORS 预检（本应用不开 CORS），带它即
    同源或非浏览器客户端；``Origin: null``（no-referrer/沙箱 iframe）视为跨站。
    """
    site = request.headers.get("sec-fetch-site", "").strip().lower()
    if site:
        return site not in ("same-origin", "none")
    if "x-csrf-token" in request.headers:
        return False
    source = request.headers.get("origin", "") or request.headers.get("referer", "")
    if not source:
        return False
    return not is_same_origin(request)


def verify_csrf(request: Request, form_csrf: str) -> bool:
    """状态变更 POST 的 CSRF 校验：无鉴权时拒绝浏览器跨站请求；bearer 模式放行
    （无 cookie）；cookie 模式需同步令牌一致 + Origin/Referer 同源。"""
    cfg: WebAuthConfig = request.app.state.web_auth
    if not cfg.enabled:
        return not _cross_site_browser_request(request)
    if cfg.mode not in ("cookie", "accounts", "personal"):
        return True
    # Bearer 令牌（账号 API token 或部署级令牌）不依赖 cookie，不受 CSRF
    # 同步令牌约束；cookie 会话请求仍必须校验 CSRF。
    principal = principal_of(request)
    if principal is not None and principal.auth_method in ("api_token", "legacy_admin"):
        return True
    if not is_same_origin(request):
        return False
    cookie = request.cookies.get(CSRF_COOKIE, "")
    return bool(cookie) and consteq(cookie, form_csrf or "")


def require_csrf(request: Request) -> None:
    """Reject state-changing requests without a valid CSRF token (ADR-14)."""
    from fastapi import HTTPException

    if not verify_csrf(request, request.headers.get("x-csrf-token", "")):
        raise HTTPException(403, "CSRF check failed")


def safe_next(target: str, default: str = "/") -> str:
    """只允许站内路径（防开放重定向）。

    浏览器会把 ``/\\evil.com`` 规范化为协议相对 URL（等同 ``//evil.com``），
    只检查 ``//`` 前缀仍可被绕过（v1.9.2 巡检）；控制字符还会污染 Location 头。
    """
    if not target.startswith("/") or target.startswith("//"):
        return default
    if "\\" in target or any(ch in target for ch in "\r\n\0"):
        return default
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return default
    return target
