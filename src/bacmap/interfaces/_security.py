"""接口层共享安全响应头（Web/MCP HTTP）。

CSP 面向"自包含、零外联"（ADR-16）：只允许同源资源；脚本/样式不外链；
禁止被 iframe 嵌入、禁止 ``<base>`` 篡改、表单只提交到本机。
"""

from __future__ import annotations

import hmac
import logging
import posixpath
import re
from typing import Any
from urllib.parse import urlsplit

_logger = logging.getLogger(__name__)
_SAFE_FRAME_ORIGIN_RE = re.compile(
    r"^(?:https?://)?(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(?::[0-9]{1,5})?$"
)


def consteq(a: str, b: str) -> bool:
    """常量时间字符串比较（非 ASCII 输入编码失败按不匹配处理，而非 500）。

    ``hmac.compare_digest`` 对 str 要求 ASCII-only：表单/头部提交含非 ASCII
    值时会抛 TypeError → 未捕获 500。这里统一走 UTF-8 bytes 比较。
    """
    try:
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except UnicodeEncodeError:
        return False

CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    # Vue 3 控制台使用少量一次性 style 属性（间距/尺寸）；脚本仍禁止内联与 eval。
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    # v1.10.24：SPA 用 <base href="/console/"> 解析懒加载资源路径——
    # 允许同源 base（DSH 代理改写为 /bacmap/console/ 后仍同源）。
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

_SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
    (b"content-security-policy", CSP.encode("latin-1")),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-opener-policy", b"same-origin"),
]


def _sanitize_frame_sources(sources: list[str]) -> list[str]:
    """Keep only strict ASCII http(s) origins (prevent CSP/CRLF injection & encode crashes)."""
    clean: list[str] = []
    seen: set[str] = set()
    for raw in sources:
        if not isinstance(raw, str):
            continue
        token = raw.strip().rstrip("/")
        if not token or not token.isascii():
            _logger.warning("ignoring non-ASCII/empty CSP frame-src entry: %r", raw)
            continue
        if any(
            ord(ch) < 32 or ord(ch) == 127 or ch in " \t;,'\"\\"
            for ch in token
        ):
            _logger.warning("ignoring unsafe CSP frame-src entry: %r", raw)
            continue
        if not _SAFE_FRAME_ORIGIN_RE.fullmatch(token):
            _logger.warning("ignoring invalid CSP frame-src origin: %r", raw)
            continue
        try:
            parts = urlsplit(token if "://" in token else f"http://{token}")
            port = parts.port
        except ValueError:
            _logger.warning("ignoring malformed CSP frame-src origin: %r", raw)
            continue
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
            or (port is not None and not (1 <= port <= 65535))
        ):
            _logger.warning("ignoring invalid CSP frame-src origin: %r", raw)
            continue
        if token not in seen:
            seen.add(token)
            clean.append(token)
    return clean


def _csp_with_frame_sources(sources: list[str]) -> str:
    """default-src 'self' 下跨源 iframe 会被拦——追加 frame-src 白名单。"""
    safe_sources = _sanitize_frame_sources(sources)
    if not safe_sources:
        return CSP
    return CSP + f"; frame-src 'self' {' '.join(safe_sources)}"


def _apply(headers: list[tuple[bytes, bytes]]) -> None:
    """附加安全头（已存在同名者不重复添加）。"""
    present = {h[0].lower() for h in headers}
    for name, value in _SECURITY_HEADERS:
        if name not in present:
            headers.append((name, value))


def _normalize_asgi_path(path: str) -> str:
    if not path or not path.startswith("/") or "\\" in path or "\x00" in path:
        return ""
    norm = posixpath.normpath(path)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    return norm


def _matches_sameorigin_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    """Match configured path prefixes on normalized ``/`` segment boundaries."""
    norm_path = _normalize_asgi_path(path)
    if not norm_path:
        return False
    for prefix in prefixes:
        if not prefix:
            continue
        if prefix == "/":
            return True
        norm_prefix = _normalize_asgi_path(prefix)
        if not norm_prefix:
            continue
        if norm_path == norm_prefix or norm_path.startswith(norm_prefix + "/"):
            return True
    return False


class SecurityHeadersMiddleware:
    """纯 ASGI：为所有 HTTP 响应附加安全头（含鉴权 401）。

    ``extra_frame_sources``（v1.10.24）：显式放行进 CSP ``frame-src`` 的
    origin（bacmap 页面里嵌入本机智能体 UI 用；缺省为空 = 沿用
    default-src 'self' 的最严格行为）。

    ``sameorigin_prefixes``：匹配的路径前缀改用同源可嵌策略
    （``frame-ancestors 'self'`` + ``X-Frame-Options: SAMEORIGIN``）——
    应用自有 Jinja 工具页被控制台 iframe 嵌入用（如 /research、/gvixb）。
    页面内显式设置同名头时以页面为准（只补缺失）。
    """

    def __init__(
        self,
        app: Any,
        extra_frame_sources: list[str] | None = None,
        sameorigin_prefixes: tuple[str, ...] = (),
    ) -> None:
        self._app = app
        sources = [s for s in (extra_frame_sources or []) if s]
        csp = _csp_with_frame_sources(sources)
        self._headers: list[tuple[bytes, bytes]] = [
            (b"content-security-policy", csp.encode("latin-1")),
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
            (b"cross-origin-opener-policy", b"same-origin"),
        ]
        self._sameorigin_prefixes = tuple(sameorigin_prefixes)
        if self._sameorigin_prefixes:
            so_csp = csp.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
            self._headers_sameorigin: list[tuple[bytes, bytes]] = [
                (b"content-security-policy", so_csp.encode("latin-1")),
                (b"x-content-type-options", b"nosniff"),
                (b"x-frame-options", b"SAMEORIGIN"),
                (b"referrer-policy", b"no-referrer"),
                (b"cross-origin-opener-policy", b"same-origin"),
            ]
        else:
            self._headers_sameorigin = self._headers

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        path = scope.get("path", "")
        active = (
            self._headers_sameorigin
            if _matches_sameorigin_prefix(path, self._sameorigin_prefixes)
            else self._headers
        )

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or ())
                present = {h[0].lower() for h in headers}
                for name, value in active:
                    if name not in present:
                        headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self._app(scope, receive, send_wrapper)
