"""研究热点的增量匹配 watcher（v1.10.75，P3）。

在 Web 守护进程启动一次；轮询 ``tasks.sqlite`` 的 ``task.state`` 事件，只在
``succeeded`` 终态触发：

- ``analyze`` / ``reanalyze``：读取该任务的 run，只对 run 内菌株重新求值；
- ``record``：从任务参数提取受影响的 strain/isolate/specimen，再映射到菌株。

查询器命中去重由 ``research_query_matches`` 的唯一约束保证；游标持久化在
``research.sqlite::research_watch_state``，服务重启不会重复扫描历史事件。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Literal

from bacmap.research.hotspots import HotspotService, HotspotStore
from bacmap.store.runs import read_run_by_task
from bacmap.tasks.events import EventLog, EventType

log = logging.getLogger(__name__)

_CURSOR_KEY = "task_event_seq"
_ANALYSIS_TYPES = {"analyze", "reanalyze"}
_SUBJECT_KEYS = {"strain_id", "subject_id", "isolate_id", "sample_id"}


class HotspotWatcher(threading.Thread):
    daemon = True

    def __init__(self, home: Path, *, poll_seconds: float = 5.0) -> None:
        super().__init__(name=f"bacmap-hotspot-watch-{Path(home).name}")
        self.home = Path(home)
        self._poll = max(1.0, poll_seconds)
        self._stop = threading.Event()
        self._service = HotspotService(self.home)
        self._events_db = self.home / "tasks.sqlite"
        self._runs_db = self.home / "runs.sqlite"

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        cursor = self._initial_cursor()
        while not self._stop.wait(self._poll):
            try:
                cursor = self.scan_once(cursor)
            except Exception:
                log.exception("hotspot watcher scan failed")

    # ---- 可测试的扫描入口 --------------------------------------------------
    def scan_once(self, cursor: int = 0) -> int:
        if not self._events_db.is_file():
            return cursor
        events = EventLog(self._events_db).list(after=cursor, limit=200)
        next_cursor = cursor
        matched_total = 0
        for event in events:
            next_cursor = max(next_cursor, event.seq)
            if event.type is not EventType.TASK_STATE or not event.task_id:
                continue
            if str(event.payload.get("state", "")) != "succeeded":
                continue
            task_id = event.task_id
            task_type = self._task_type(task_id)
            result: dict[str, Any] | None = None
            if task_type in _ANALYSIS_TYPES:
                run = read_run_by_task(task_id, self._runs_db)
                strain_ids = list(run.strain_ids) if run is not None else []
                if not strain_ids:
                    strain_ids = self._task_samples(task_id)
                if strain_ids:
                    result = self._service.scan_subjects(
                        strain_ids,
                        task_id=task_id,
                        run_id=run.run_id if run is not None else "",
                        actor="watcher",
                    )
            elif task_type == "record":
                strain_ids = self._record_subjects(task_id)
                if strain_ids:
                    result = self._service.scan_subjects(
                        strain_ids, task_id=task_id, actor="watcher"
                    )
            if result and int(result.get("new_matches", 0)) > 0:
                matched_total += int(result["new_matches"])
        if matched_total:
            EventLog(self._events_db).append(
                EventType.HOTSPOT_MATCH,
                actor="watcher",
                payload={"new_matches": matched_total},
            )
        if next_cursor != cursor:
            with HotspotStore(self.home) as store:
                store.set_state(_CURSOR_KEY, str(next_cursor))
        return next_cursor

    def _initial_cursor(self) -> int:
        with HotspotStore(self.home) as store:
            saved = store.get_state(_CURSOR_KEY)
            if saved:
                try:
                    return int(saved)
                except ValueError:
                    pass
            cursor = self._latest_seq()
            store.set_state(_CURSOR_KEY, str(cursor))
        return cursor

    def _latest_seq(self) -> int:
        if not self._events_db.is_file():
            return 0
        try:
            with sqlite3.connect(self._events_db, timeout=10) as conn:
                row = conn.execute("SELECT MAX(seq) FROM events").fetchone()
            return int(row[0] or 0) if row else 0
        except sqlite3.Error:
            return 0

    # ---- 任务参数 ----------------------------------------------------------
    def _task_row(self, task_id: str) -> sqlite3.Row | None:
        db = self.home / "tasks.sqlite"
        if not db.is_file():
            return None
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as conn:
                conn.row_factory = sqlite3.Row
                return conn.execute(
                    "SELECT task_type, params_json FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
        except sqlite3.Error:
            return None

    def _task_type(self, task_id: str) -> str:
        row = self._task_row(task_id)
        return str(row["task_type"]) if row is not None else ""

    def _task_params(self, task_id: str) -> dict[str, Any]:
        row = self._task_row(task_id)
        if row is None:
            return {}
        try:
            params = json.loads(str(row["params_json"] or "{}"))
        except ValueError:
            return {}
        return params if isinstance(params, dict) else {}

    def _task_samples(self, task_id: str) -> list[str]:
        params = self._task_params(task_id)
        samples = params.get("samples")
        if not isinstance(samples, list):
            return []
        return [str(item) for item in samples if str(item).strip()]

    def _record_subjects(self, task_id: str) -> list[str]:
        params = self._task_params(task_id)
        direct: set[str] = set()
        isolates: set[str] = set()
        specimens: set[str] = set()
        _walk_subjects(params, direct, isolates, specimens)
        # strain_genotype_index.strain_id 是样本键；isolate_id / specimen_id 是
        # 独立列。record 参数里的 strain_id 常被湿实验接口用作 isolate_id，
        # 必须按三列解析回 index strain_id，否则增量匹配会漏掉事件。
        resolved = set(self._resolve_strains(direct))
        resolved.update(self._resolve_strains(isolates))
        resolved.update(self._resolve_strains(specimens))
        return sorted(resolved)

    def _resolve_strains(self, values: set[str]) -> list[str]:
        if not values:
            return []
        return sorted(
            set(self._strains_for_strain_ids(values))
            | set(self._strains_for_isolates(values))
            | set(self._strains_for_specimens(values))
        )

    def _strains_for_strain_ids(self, strain_ids: set[str]) -> list[str]:
        return self._strains_for_column("strain_id", strain_ids)

    def _strains_for_isolates(self, isolate_ids: set[str]) -> list[str]:
        return self._strains_for_column("isolate_id", isolate_ids)

    def _strains_for_specimens(self, specimen_ids: set[str]) -> list[str]:
        return self._strains_for_column("specimen_id", specimen_ids)

    def _strains_for_column(
        self,
        column: Literal["strain_id", "isolate_id", "specimen_id"],
        values: set[str],
    ) -> list[str]:
        db = self.home / "gom.sqlite"
        if not db.is_file() or not values:
            return []
        ordered = sorted(values)
        placeholders = ",".join("?" for _ in ordered)
        try:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as conn:
                rows = conn.execute(
                    f"SELECT strain_id FROM strain_genotype_index"  # noqa: S608
                    f" WHERE {column} IN ({placeholders})",
                    ordered,
                ).fetchall()
            return [str(row[0]) for row in rows]
        except sqlite3.Error:
            return []


def _walk_subjects(
    value: Any,
    subjects: set[str],
    isolates: set[str],
    specimens: set[str],
) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and item.strip():
                if key == "specimen_id":
                    specimens.add(item.strip())
                    continue
                if key == "isolate_id":
                    isolates.add(item.strip())
                    continue
                if key in _SUBJECT_KEYS:
                    subjects.add(item.strip())
                    continue
            _walk_subjects(item, subjects, isolates, specimens)
    elif isinstance(value, list):
        for item in value:
            _walk_subjects(item, subjects, isolates, specimens)


_STARTED: dict[str, HotspotWatcher] = {}
_LOCK = threading.Lock()


def start(home: Path, *, poll_seconds: float = 5.0) -> HotspotWatcher | None:
    """启动该 home 的 watcher（幂等；pytest 下默认关闭）。"""
    import os

    if os.environ.get("BACMAP_HOTSPOT_WATCH", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    key = str(Path(home).resolve())
    with _LOCK:
        existing = _STARTED.get(key)
        if existing is not None and existing.is_alive():
            return existing
        watcher = HotspotWatcher(Path(home), poll_seconds=poll_seconds)
        _STARTED[key] = watcher
        watcher.start()
        return watcher


def stop_all() -> None:
    with _LOCK:
        for watcher in _STARTED.values():
            watcher.stop()
        _STARTED.clear()
