"""资源仲裁（ADR-17：本地模型与管线同机的内存协调，V7）。

heavy_step() 上下文管理器：进入前检查可用内存，低于阈值时 POST /unload
释放 Strata（常驻 ~45G），步骤结束后 POST /load 恢复（1–3 分钟）。
co_located=false 时直通（模型在独立主机）。
确定性功能优先于 LLM（C3）：卸载只影响 LLM 可用性，不影响管线正确性。
"""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import threading
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bacmap.agent.llm.endpoints import (
    _is_forbidden_target_ip,
    _is_loopback_host,
    _is_private_network_host,
    _is_single_label_host,
    _normalize_host,
    _parse_host,
)

logger = logging.getLogger(__name__)
_MAX_ADMIN_RESPONSE_BYTES = 64 * 1024


@dataclass
class _ArbiterState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    unloaded: bool = False
    active_steps: int = 0


_ARBITER_STATES_LOCK = threading.Lock()
_ARBITER_STATES: dict[tuple[str, str, int, str], _ArbiterState] = {}


def _canonical_admin_key(admin_url: str) -> tuple[str, str, int, str]:
    parts = urlsplit(admin_url)
    scheme = parts.scheme.lower()
    host = _normalize_host(parts.hostname or "")
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port, parts.path.rstrip("/"))


def _state_for(admin_url: str) -> _ArbiterState:
    key = _canonical_admin_key(admin_url)
    with _ARBITER_STATES_LOCK:
        state = _ARBITER_STATES.get(key)
        if state is None:
            state = _ArbiterState()
            _ARBITER_STATES[key] = state
        return state


def reset_arbiter_states() -> None:
    """Clear process-wide arbitration lease state (tests/configuration reloads)."""
    with _ARBITER_STATES_LOCK:
        _ARBITER_STATES.clear()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise ValueError(f"admin_url redirect ({code}) is not allowed: {newurl}")


def _validate_admin_url(url: str) -> str:
    raw = str(url or "").strip().rstrip("/")
    try:
        parts = urlsplit(raw)
        _port = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid admin_url: {url!r}") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError(f"admin_url must be an http(s) URL with host: {url!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("admin_url must not embed credentials")
    host = _normalize_host(parts.hostname)
    address = _parse_host(host)
    if _is_forbidden_target_ip(address):
        raise ValueError(
            "admin_url must not target link-local, unspecified, or multicast "
            f"address: {host!r}"
        )
    if not (
        _is_loopback_host(host)
        or _is_private_network_host(host)
        or _is_single_label_host(host)
    ):
        raise ValueError(f"admin_url must target loopback or private host: {host!r}")
    return raw


def available_memory_gb() -> float:
    """Linux MemAvailable（/proc/meminfo），失败时返回 inf（不触发仲裁）。"""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass
    return float("inf")


class StrataArbiter:
    """Strata 加载态仲裁器（管理端点：/unload、/load）。"""

    def __init__(
        self,
        admin_url: str = "http://127.0.0.1:8080",
        enabled: bool = True,
        min_free_gb: float = 24.0,
        load_timeout_s: int = 300,
    ) -> None:
        self._admin_url = _validate_admin_url(admin_url)
        self._enabled = enabled
        self._min_free_gb = min_free_gb
        self._load_timeout_s = load_timeout_s

    def _post(self, path: str, timeout: int = 60) -> dict[str, Any]:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirectHandler()
        )
        req = urllib.request.Request(  # noqa: S310 —— 已校验为回环/私网管理端点
            f"{self._admin_url}{path}", method="POST", data=b""
        )
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_ADMIN_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_ADMIN_RESPONSE_BYTES:
            raise ValueError(
                f"admin_url response exceeds {_MAX_ADMIN_RESPONSE_BYTES} bytes"
            )
        if not raw.strip():
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {"value": parsed}

    @contextlib.contextmanager
    def heavy_step(self) -> Iterator[None]:
        """内存密集步骤包裹器：不足则卸载模型，所有并发重步骤结束后再恢复。"""
        if not self._enabled:
            yield
            return
        state = _state_for(self._admin_url)
        held_lease = False
        with state.lock:
            if state.unloaded:
                state.active_steps += 1
                held_lease = True
            else:
                free_gb = available_memory_gb()
                if free_gb < self._min_free_gb:
                    logger.info(
                        "arbitration: free %.1fG < %.1fG — unloading Strata",
                        free_gb,
                        self._min_free_gb,
                    )
                    try:
                        self._post("/unload")
                    except (OSError, ValueError, http.client.HTTPException) as exc:
                        logger.warning("arbitration: unload failed (%s) — proceeding", exc)
                    else:
                        state.unloaded = True
                        state.active_steps = 1
                        held_lease = True
        if not held_lease:
            yield
            return
        try:
            yield
        finally:
            with state.lock:
                state.active_steps = max(0, state.active_steps - 1)
                if state.active_steps == 0 and state.unloaded:
                    state.unloaded = False
                    try:
                        self._post("/load", timeout=self._load_timeout_s)
                        logger.info("arbitration: Strata reloaded")
                    except (OSError, ValueError, http.client.HTTPException) as exc:
                        logger.warning(
                            "arbitration: reload failed (%s) — LLM 降级直至手动恢复", exc
                        )
