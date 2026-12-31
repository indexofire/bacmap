"""后台任务通知器（v1.10.30）：周期进度 + 回调投递。

在 Web 守护进程中启动一次（任务通常在 Web 进程里运行）。每 5 秒投递 outbox 中
待发送的回调；每隔 ``BACMAP_TASK_PROGRESS_INTERVAL_S``（默认 600 秒）为
running 任务生成一条 progress 通知（阶段变化或进度前进 ≥5% 时）。

测试/短生命周期进程可用 ``BACMAP_TASK_NOTIFIER=0`` 关闭；pytest 下自动禁用。
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
import time
from contextlib import closing, suppress
from pathlib import Path

from bacmap.store._sqlite import connect_sqlite
from bacmap.tasks import notifications
from bacmap.tasks.progress import compute as compute_progress

logger = logging.getLogger(__name__)
_INTERVAL = 5.0
_DEFAULT_PROGRESS_INTERVAL_S = 600.0
_MAX_LAST_ENTRIES = 2000
_started: dict[str, TaskNotifier] = {}
_lock = threading.Lock()


_REQUIRED_PROGRESS_COLUMNS = frozenset(
    {"task_id", "task_type", "state", "current_step", "created_at"}
)


def _has_progress_columns(row: object) -> bool:
    if isinstance(row, sqlite3.Row):
        return _REQUIRED_PROGRESS_COLUMNS.issubset(row.keys())
    if isinstance(row, dict):
        return _REQUIRED_PROGRESS_COLUMNS.issubset(row.keys())
    return False


def _sanitize_interval(value: float) -> float:
    if isinstance(value, bool):
        return _DEFAULT_PROGRESS_INTERVAL_S
    try:
        num = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_PROGRESS_INTERVAL_S
    if not math.isfinite(num):
        return _DEFAULT_PROGRESS_INTERVAL_S
    return max(30.0, num)


class TaskNotifier(threading.Thread):
    daemon = True

    def __init__(self, home: Path, progress_interval: float) -> None:
        super().__init__(name=f"bacmap-notifier-{home.name}")
        self.home = Path(home)
        self.progress_interval = _sanitize_interval(progress_interval)
        self._stop_event = threading.Event()
        self._last: dict[str, tuple[int, str]] = {}

    def is_stopping(self) -> bool:
        return self._stop_event.is_set()

    def stop(self, *, join_timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=max(0.0, join_timeout))
        if not self.is_alive() or threading.current_thread() is self:
            key = str(self.home.resolve())
            with _lock:
                if _started.get(key) is self:
                    _started.pop(key, None)

    def _running(self) -> list[sqlite3.Row]:
        db = self.home / "tasks.sqlite"
        if not db.is_file():
            return []
        with closing(connect_sqlite(db, timeout=30.0, read_only=True)) as conn:
            return conn.execute(
                "SELECT task_id, task_type, state, current_step, created_at, updated_at"
                " FROM tasks WHERE state IN ('running','awaiting_approval')"
                " ORDER BY updated_at DESC LIMIT 200"
            ).fetchall()

    def _select_changed_tasks(
        self,
        db: Path,
        candidates: list[sqlite3.Row],
        median_cache: dict[str, float | None],
    ) -> list[str]:
        changed_ids: list[str] = []
        with closing(connect_sqlite(db, timeout=30.0, read_only=True)) as ro_conn:
            for candidate in candidates:
                if self._stop_event.is_set():
                    return []
                task_id = str(candidate["task_id"])
                row_for_calc: sqlite3.Row | dict[str, object]
                if _has_progress_columns(candidate):
                    row_for_calc = candidate
                else:
                    fetched = ro_conn.execute(
                        "SELECT task_id, task_type, state, current_step, created_at,"
                        " updated_at FROM tasks"
                        " WHERE task_id = ? AND state IN ('running','awaiting_approval')",
                        (task_id,),
                    ).fetchone()
                    if fetched is None:
                        self._last.pop(task_id, None)
                        continue
                    row_for_calc = fetched
                progress = compute_progress(
                    ro_conn, row_for_calc, median_cache=median_cache
                )
                raw_pct = progress.get("progress_pct")
                pct = int(raw_pct) if isinstance(raw_pct, (int, float)) else 0
                stage = str(progress.get("stage") or "")
                last_pct, last_stage = self._last.get(task_id, (-1, ""))
                if stage != last_stage or pct - last_pct >= 5:
                    changed_ids.append(task_id)
        return changed_ids

    def _record_task_progress(
        self,
        db: Path,
        task_id: str,
        median_cache: dict[str, float | None],
    ) -> None:
        # 事务内复核任务仍为非终态再写 progress 通知：若任务在读取与
        # 追加之间终态化，SQLite 写锁串行化保证不会在 finished 之后
        # 追加一条 state='running' 的迟到 progress。
        with closing(
            connect_sqlite(db, timeout=30.0, wal=True, isolation_level=None)
        ) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT task_id, task_type, state, current_step, created_at,"
                    " updated_at FROM tasks"
                    " WHERE task_id = ? AND state IN ('running','awaiting_approval')",
                    (task_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    self._last.pop(task_id, None)
                    return
                progress = compute_progress(conn, row, median_cache=median_cache)
                raw_pct = progress.get("progress_pct")
                pct = int(raw_pct) if isinstance(raw_pct, (int, float)) else 0
                stage = str(progress.get("stage") or "")
                last_pct, last_stage = self._last.get(task_id, (-1, ""))
                if stage == last_stage and pct - last_pct < 5:
                    conn.execute("ROLLBACK")
                    return
                notifications.append_on(
                    conn,
                    task_id,
                    "progress",
                    state=str(row["state"]),
                    step=stage,
                    progress_pct=pct,
                    payload={
                        "estimated": bool(progress.get("estimated")),
                        "eta_seconds": progress.get("eta_seconds"),
                        "elapsed_seconds": progress.get("elapsed_seconds"),
                    },
                )
                conn.execute("COMMIT")
                self._last[task_id] = (pct, stage)
            except BaseException:
                with suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def _progress_tick(self) -> None:
        db = self.home / "tasks.sqlite"
        if not db.is_file():
            return
        candidates = self._running()
        active_ids = {str(item["task_id"]) for item in candidates}
        # When the running set fits within the query cap (< 200), any task not
        # in active_ids has finished and can be evicted from _last immediately.
        if len(candidates) < 200:
            for stale in [tid for tid in self._last if tid not in active_ids]:
                del self._last[stale]
        if not candidates:
            return

        # 先在只读连接下按 task_type 缓存中位耗时并预筛未变化任务，避免在
        # BEGIN IMMEDIATE 写锁内做全表扫描或为无变化任务争抢全局写锁。
        median_cache: dict[str, float | None] = {}
        changed_ids = self._select_changed_tasks(db, candidates, median_cache)
        for task_id in changed_ids:
            if self._stop_event.is_set():
                break
            try:
                self._record_task_progress(db, task_id, median_cache)
            except sqlite3.Error:
                logger.warning(
                    "progress tick failed for %s", task_id, exc_info=True
                )
        while len(self._last) > _MAX_LAST_ENTRIES:
            self._last.pop(next(iter(self._last)))

    def run(self) -> None:
        next_progress = 0.0
        try:
            while not self._stop_event.is_set():
                try:
                    notifications.deliver_pending(self.home)
                except Exception:
                    logger.warning("notification delivery failed", exc_info=True)
                if self._stop_event.is_set():
                    break
                if time.monotonic() >= next_progress:
                    try:
                        self._progress_tick()
                    except Exception:
                        logger.warning("progress tick failed", exc_info=True)
                    next_progress = time.monotonic() + self.progress_interval
                self._stop_event.wait(_INTERVAL)
        finally:
            key = str(self.home.resolve())
            with _lock:
                if _started.get(key) is self:
                    _started.pop(key, None)


def start(home: Path, *, progress_interval: float | None = None) -> TaskNotifier | None:
    """启动该 home 的通知线程（幂等）；测试/禁用环境返回 None。"""
    if os.environ.get("BACMAP_TASK_NOTIFIER", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    key = str(Path(home).resolve())
    stopping_prev: TaskNotifier | None = None
    with _lock:
        existing = _started.get(key)
        if existing is not None and existing.is_alive():
            if not existing.is_stopping():
                return existing
            stopping_prev = existing
    if stopping_prev is not None and threading.current_thread() is not stopping_prev:
        stopping_prev.join(timeout=5.0)
    with _lock:
        existing = _started.get(key)
        if existing is not None and existing.is_alive():
            return existing
        interval = progress_interval
        if interval is None:
            try:
                interval = float(
                    os.environ.get("BACMAP_TASK_PROGRESS_INTERVAL_S", "600")
                )
            except ValueError:
                interval = _DEFAULT_PROGRESS_INTERVAL_S
        thread = TaskNotifier(Path(home), interval)
        _started[key] = thread
        thread.start()
        return thread


def stop_all(*, join_timeout: float = 5.0) -> None:
    with _lock:
        threads = list(_started.values())
    for thread in threads:
        thread._stop_event.set()
    deadline = time.monotonic() + max(0.0, join_timeout)
    for thread in threads:
        if thread.is_alive() and threading.current_thread() is not thread:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
    with _lock:
        for thread in threads:
            key = str(thread.home.resolve())
            if _started.get(key) is thread and not thread.is_alive():
                _started.pop(key, None)
