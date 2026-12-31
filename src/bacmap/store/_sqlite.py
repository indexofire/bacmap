"""Centralized SQLite connection management for ``bacmap.store``."""

from __future__ import annotations

import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

IsolationLevel = Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None


def _normalize_isolation_level(isolation_level: str | None) -> IsolationLevel:
    """Validate and narrow ``isolation_level`` for ``sqlite3.connect``."""
    if isolation_level is None:
        return None
    normalized = isolation_level.strip().upper()
    if normalized in ("", "DEFERRED"):
        return "DEFERRED"
    if normalized == "IMMEDIATE":
        return "IMMEDIATE"
    if normalized == "EXCLUSIVE":
        return "EXCLUSIVE"
    raise ValueError(f"unsupported SQLite isolation_level: {isolation_level!r}")


def sqlite_ro_uri(db_path: Path | str) -> str:
    """Build a percent-encoded ``file://...?mode=ro`` URI safe for ``#``/``?`` paths."""
    return f"{Path(db_path).resolve().as_uri()}?mode=ro"


def _enable_wal_mode(conn: sqlite3.Connection, timeout: float) -> None:
    """Enable WAL mode safely under concurrent first-open lock-upgrade races.

    SQLite intentionally bypasses ``busy_timeout`` when two connections both
    hold SHARED locks and simultaneously attempt ``PRAGMA journal_mode = WAL``
    (a classic DELETE->WAL lock-upgrade deadlock on freshly created databases).
    Checking the current mode first avoids write locks on already-WAL databases,
    and retrying ``SQLITE_BUSY`` with short jittered backoff lets the losing
    opener observe the winner's transition to ``wal`` cleanly.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    delay = 0.005
    while True:
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            if row is not None and str(row[0]).lower() == "wal":
                return
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" not in msg and "busy" not in msg) or time.monotonic() >= deadline:
                raise
            remaining = max(0.0, deadline - time.monotonic())
            jitter = (secrets.randbelow(500) / 1000.0) * delay
            time.sleep(min(remaining, delay + jitter))
            delay = min(delay * 2.0, 0.1)


def connect_sqlite(
    db_path: Path | str,
    *,
    timeout: float = 30.0,
    wal: bool = True,
    foreign_keys: bool = True,
    isolation_level: str | None = "",
    row_factory: bool = True,
    read_only: bool = False,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    """Open a configured SQLite connection with consistent PRAGMAs.

    - Sets ``PRAGMA busy_timeout`` from *timeout* (in milliseconds).
    - Optionally enables ``PRAGMA journal_mode = WAL`` (skipped for
      ``read_only`` or ``:memory:`` connections).
    - Optionally enables ``PRAGMA foreign_keys = ON``.
    - Optionally sets ``conn.row_factory = sqlite3.Row``.
    """
    raw_path = str(db_path)
    busy_ms = max(0, int(timeout * 1000))
    if read_only:
        conn = sqlite3.connect(
            sqlite_ro_uri(db_path),
            uri=True,
            timeout=timeout,
            check_same_thread=check_same_thread,
        )
    else:
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "check_same_thread": check_same_thread,
        }
        if isolation_level != "":
            kwargs["isolation_level"] = _normalize_isolation_level(isolation_level)
        conn = sqlite3.connect(raw_path, **kwargs)
    try:
        if row_factory:
            conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {busy_ms:d}")
        if wal and not read_only and raw_path != ":memory:":
            _enable_wal_mode(conn, timeout)
        if foreign_keys:
            conn.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def sqlite_session(
    db_path: Path | str,
    *,
    timeout: float = 30.0,
    wal: bool = True,
    foreign_keys: bool = True,
    isolation_level: str | None = "",
    row_factory: bool = True,
    read_only: bool = False,
    check_same_thread: bool = True,
) -> Iterator[sqlite3.Connection]:
    """Context manager yielding a configured SQLite connection and closing it on exit."""
    conn = connect_sqlite(
        db_path,
        timeout=timeout,
        wal=wal,
        foreign_keys=foreign_keys,
        isolation_level=isolation_level,
        row_factory=row_factory,
        read_only=read_only,
        check_same_thread=check_same_thread,
    )
    try:
        yield conn
    finally:
        conn.close()
