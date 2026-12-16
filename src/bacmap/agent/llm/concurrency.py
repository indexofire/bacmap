"""Shared per-endpoint concurrency limiters (ADR-08 queue semantics).

A local model endpoint is a finite resource (often a single slot). The limit
must be shared across every caller in the process: gateways are frequently
constructed per request, and the built-in chat backend runs on the event loop
while structured callers are synchronous. Keying limiters by the endpoint's
connection identity lets both sync and async paths contend on the same slots
without leaking loop-bound primitives.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager

from bacmap.agent.llm.endpoints import LlmEndpoint

_POLL_INTERVAL_S = 0.01


class EndpointLimiter:
    """Thread-safe counting limiter usable from sync and async callers."""

    def __init__(self, max_concurrency: int) -> None:
        self._limit = max(max_concurrency, 1)
        self._condition = threading.Condition()
        self._available = self._limit

    @property
    def limit(self) -> int:
        return self._limit

    def _try_acquire(self) -> bool:
        with self._condition:
            if self._available <= 0:
                return False
            self._available -= 1
            return True

    def _acquire(self) -> None:
        with self._condition:
            while self._available <= 0:
                self._condition.wait()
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
    def slot(self) -> Iterator[None]:
        self._acquire()
        try:
            yield
        finally:
            self._release()

    async def _acquire_async(self) -> None:
        # Polling a thread-safe slot keeps cancellation safe and avoids tying
        # the limiter to a particular event loop (chat runs per-request loops
        # in tests and can be restarted independently of sync callers).
        while not self._try_acquire():
            await asyncio.sleep(_POLL_INTERVAL_S)

    @asynccontextmanager
    async def async_slot(self) -> AsyncIterator[None]:
        await self._acquire_async()
        try:
            yield
        finally:
            self._release()


_LIMITERS: dict[tuple[str, str, str, str, int], EndpointLimiter] = {}
_LIMITERS_LOCK = threading.Lock()


def _endpoint_key(endpoint: LlmEndpoint) -> tuple[str, str, str, str, int]:
    # Connection identity: same server/model/limit shares one queue even when
    # different callers built separate config/gateway objects.
    return (
        endpoint.name,
        endpoint.location,
        endpoint.base_url,
        endpoint.model,
        max(endpoint.max_concurrency, 1),
    )


def endpoint_limiter(endpoint: LlmEndpoint) -> EndpointLimiter:
    key = _endpoint_key(endpoint)
    with _LIMITERS_LOCK:
        limiter = _LIMITERS.get(key)
        if limiter is None:
            limiter = EndpointLimiter(endpoint.max_concurrency)
            _LIMITERS[key] = limiter
        return limiter


def reset_endpoint_limiters() -> None:
    """Clear the process-wide limiter registry (tests/configuration reloads)."""
    with _LIMITERS_LOCK:
        _LIMITERS.clear()
