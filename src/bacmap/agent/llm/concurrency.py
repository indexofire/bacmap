"""Shared per-endpoint concurrency limiters (ADR-08 queue semantics).

A local model endpoint is a finite resource (often a single slot). The limit
must be shared across every caller in the process: gateways are frequently
constructed per request, and the built-in chat backend runs on the event loop
while structured callers are synchronous. Keying limiters by the endpoint's
canonical connection identity lets both sync and async paths contend on the
same slots without leaking loop-bound primitives.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from urllib.parse import urlsplit

from bacmap.agent.llm.endpoints import LlmEndpoint

_POLL_INTERVAL_S = 0.01
logger = logging.getLogger(__name__)


def _queue_timeout(timeout_s: float, limit: int) -> Exception:
    from bacmap.agent.llm.gateway import LlmUnavailableError

    logger.warning(
        "llm.queue_timeout limit=%s timeout_s=%s",
        limit,
        timeout_s,
    )
    return LlmUnavailableError(
        f"LLM endpoint queue timed out after {timeout_s:g}s (limit={limit})"
    )


class EndpointLimiter:
    """Thread-safe counting limiter usable from sync and async callers."""

    def __init__(self, max_concurrency: int) -> None:
        self._limit = max(max_concurrency, 1)
        self._condition = threading.Condition()
        self._available = self._limit

    @property
    def limit(self) -> int:
        with self._condition:
            return self._limit

    def set_limit(self, max_concurrency: int) -> None:
        """Atomically update an existing limiter's concurrency limit."""
        new_limit = max(max_concurrency, 1)
        with self._condition:
            delta = new_limit - self._limit
            self._limit = new_limit
            self._available = max(0, min(new_limit, self._available + delta))
            if delta > 0:
                self._condition.notify_all()

    def _try_acquire(self) -> bool:
        with self._condition:
            if self._available <= 0:
                return False
            self._available -= 1
            return True

    def _acquire(self, acquire_timeout: float | None = None) -> None:
        deadline = (
            None
            if acquire_timeout is None
            else time.monotonic() + max(acquire_timeout, 0.0)
        )
        with self._condition:
            while self._available <= 0:
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _queue_timeout(max(acquire_timeout or 0.0, 0.0), self._limit)
                self._condition.wait(remaining)
            self._available -= 1

    def _release(self) -> None:
        with self._condition:
            if self._available < self._limit:
                self._available += 1
                self._condition.notify()

    def is_full(self) -> bool:
        with self._condition:
            return self._available <= 0

    @contextmanager
    def slot(
        self,
        acquire_timeout: float | None = None,
        *,
        timeout: float | None = None,
    ) -> Iterator[None]:
        wait = acquire_timeout if acquire_timeout is not None else timeout
        self._acquire(wait)
        try:
            yield
        finally:
            self._release()

    async def _acquire_async(self, acquire_timeout: float | None = None) -> None:
        # Polling a thread-safe slot keeps cancellation safe and avoids tying
        # the limiter to a particular event loop (chat runs per-request loops
        # in tests and can be restarted independently of sync callers).
        deadline = (
            None
            if acquire_timeout is None
            else time.monotonic() + max(acquire_timeout, 0.0)
        )
        while not self._try_acquire():
            if deadline is None:
                await asyncio.sleep(_POLL_INTERVAL_S)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _queue_timeout(max(acquire_timeout or 0.0, 0.0), self.limit)
            await asyncio.sleep(min(_POLL_INTERVAL_S, remaining))

    @asynccontextmanager
    async def async_slot(
        self,
        acquire_timeout: float | None = None,
        *,
        timeout: float | None = None,
    ) -> AsyncIterator[None]:
        wait = acquire_timeout if acquire_timeout is not None else timeout
        await self._acquire_async(wait)
        try:
            yield
        finally:
            self._release()


_LIMITERS: dict[tuple[str, str, int | None, str, str], EndpointLimiter] = {}
_LIMITERS_LOCK = threading.Lock()


def _canonical_connection(base_url: str) -> tuple[str, str, int | None, str]:
    raw = (base_url or "").strip()
    try:
        parts = urlsplit(raw)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
        if port is None and scheme == "http":
            port = 80
        elif port is None and scheme == "https":
            port = 443
        path = parts.path.rstrip("/")
        return scheme, host, port, path
    except ValueError:
        return "", raw.rstrip("/"), None, ""


def _endpoint_key(endpoint: LlmEndpoint) -> tuple[str, str, int | None, str, str]:
    # Deep canonical connection identity: endpoint display name and concurrency
    # limit are intentionally excluded so two aliases for the same server/model
    # share one queue, and a limit change updates that same limiter in place.
    scheme, host, port, path = _canonical_connection(endpoint.base_url)
    return (scheme, host, port, path, endpoint.model)


def endpoint_limiter(endpoint: LlmEndpoint) -> EndpointLimiter:
    key = _endpoint_key(endpoint)
    desired_limit = max(endpoint.max_concurrency, 1)
    with _LIMITERS_LOCK:
        limiter = _LIMITERS.get(key)
        if limiter is None:
            limiter = EndpointLimiter(desired_limit)
            _LIMITERS[key] = limiter
        elif limiter.limit != desired_limit:
            limiter.set_limit(desired_limit)
        return limiter


def reset_endpoint_limiters() -> None:
    """Clear the process-wide limiter registry (tests/configuration reloads)."""
    with _LIMITERS_LOCK:
        _LIMITERS.clear()
