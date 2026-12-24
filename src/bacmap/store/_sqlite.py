"""Centralized SQLite connection management for ``bacmap.store``."""

from __future__ import annotations

import sqlite3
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
            conn.execute("PRAGMA journal_mode = WAL")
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
