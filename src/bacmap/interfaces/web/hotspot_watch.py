"""研究热点的增量匹配 watcher（v1.10.75，P3）。

在 Web 守护进程启动一次；轮询 ``tasks.sqlite`` 的 ``task.state`` 事件，只在
``succeeded`` 终态触发：

- ``analyze`` / ``reanalyze``：读取该任务的 run，只对 run 内菌株重新求值；
- ``record``：优先消费事件/任务结果中的显式 ``affected_strain_ids``；否则从
  记录参数及任务成功后的当前状态解析受影响菌株（含 ``result_id`` 查化验、
  ``specimen_assign`` 的 isolates/datasets），无法确定时保守执行一次全量对账。

事件消费至少一次：瞬态数据库错误不推进游标，下一轮重试；确定性坏事件记录
warning/dead-letter 后跳过，不阻塞后续事件。游标持久化在
``research.sqlite::research_watch_state``，无保存游标时从 0 重放（幂等）而非
直接跳到当前最大 seq，避免 watcher 停机期间成功的事件被永久跳过。
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Literal

from bacmap.research.hotspots import HotspotService, HotspotStore
from bacmap.store._sqlite import sqlite_session
from bacmap.store.runs import read_run_by_task
from bacmap.tasks.events import EventLog, EventType

log = logging.getLogger(__name__)

_CURSOR_KEY = "task_event_seq"
_DEAD_LETTER_KEY = "task_event_dead_letter"
_TRANSIENT_ERROR_KEY = "task_event_transient_error"
_ANALYSIS_TYPES = {"analyze", "reanalyze"}
_SUBJECT_KEYS = {"strain_id", "subject_id", "isolate_id", "sample_id"}
_AFFECTING_RECORD_KINDS = {
    "metadata",
    "specimen_metadata",
    "library_metadata",
    "lab_result",
    "lab_result_update",
    "lab_result_delete",
    "metadata_delete",
    "specimen_metadata_delete",
    "library_metadata_delete",
    "specimen_create",
    "specimen_delete",
    "isolate_create",
    "isolate_delete",
    "batch",
    "specimen_assign",
}
_NON_AFFECTING_RECORD_KINDS = {"knowledge_import", "knowledge_approve"}


class _PermanentEventSkip(Exception):
    """确定性不适用的事件（任务行缺失等）：记录 warning 后可推进游标。"""


def _chunks(values: list[str], size: int = 500) -> list[list[str]]:
    return [values[start : start + size] for start in range(0, len(values), size)]


class HotspotWatcher(threading.Thread):
    daemon = True

    def __init__(self, home: Path, *, poll_seconds: float = 5.0) -> None:
        super().__init__(name=f"bacmap-hotspot-watch-{Path(home).name}")
        self.home = Path(home)
        self._poll = max(1.0, poll_seconds)
        self._stop_event = threading.Event()
        self._service = HotspotService(self.home)
        self._events_db = self.home / "tasks.sqlite"
        self._runs_db = self.home / "runs.sqlite"
        self._event_log: EventLog | None = None
        self._scan_tasks_conn: sqlite3.Connection | None = None
        self.warnings: list[dict[str, Any]] = []

    def _get_event_log(self) -> EventLog:
        if self._event_log is None or self._event_log._db != self._events_db:
            self._event_log = EventLog(self._events_db)
        return self._event_log

    def is_stopping(self) -> bool:
        return self._stop_event.is_set()

    def stop(self) -> None:
        self._stop_event.set()
        key = str(self.home.resolve())
        with _LOCK:
            if _STARTED.get(key) is self:
                _STARTED.pop(key, None)

    def run(self) -> None:
        cursor = self._initial_cursor()
        while not self._stop_event.wait(self._poll):
            try:
                cursor = self.scan_once(cursor)
            except Exception:
                log.exception("hotspot watcher scan failed")

    # ---- 可测试的扫描入口 --------------------------------------------------
    def scan_once(self, cursor: int = 0) -> int:
        if not self._events_db.is_file():
            return cursor
        event_log = self._get_event_log()
        events = event_log.list(after=cursor, limit=200)
        next_cursor = cursor
        matched_total = 0
        has_task_state = any(
            event.type is EventType.TASK_STATE
            and event.task_id
            and str(event.payload.get("state", "")) == "succeeded"
            for event in events
        )
        tasks_ctx = (
            sqlite_session(
                self._events_db,
                timeout=10.0,
                wal=False,
                foreign_keys=False,
                row_factory=True,
                read_only=True,
            )
            if has_task_state
            else contextlib.nullcontext(None)
        )
        with tasks_ctx as tasks_conn:
            self._scan_tasks_conn = tasks_conn
            try:
                for event in events:
                    try:
                        result = self._process_event(event)
                    except sqlite3.Error as exc:
                        # 瞬态读取/锁失败：不推进游标（已成功处理的前序事件可保留其游标）。
                        self._record_warning(event, exc, transient=True)
                        break
                    except Exception as exc:
                        # 确定性坏事件（解析失败/任务行缺失）：进死信并继续后续事件。
                        self._record_warning(event, exc, transient=False)
                        next_cursor = max(next_cursor, event.seq)
                        continue
                    if result:
                        matched_total += int(result.get("new_matches", 0) or 0)
                    next_cursor = max(next_cursor, event.seq)
            finally:
                self._scan_tasks_conn = None
        if matched_total:
            event_log.append(
                EventType.HOTSPOT_MATCH,
                actor="watcher",
                payload={"new_matches": matched_total},
            )
        if next_cursor != cursor:
            with HotspotStore(self.home) as store:
                store.set_state(_CURSOR_KEY, str(next_cursor))
        return next_cursor

    def _record_warning(
        self, event: Any, exc: Exception, *, transient: bool
    ) -> None:
        info = {
            "seq": int(getattr(event, "seq", 0) or 0),
            "task_id": str(getattr(event, "task_id", "") or ""),
            "type": str(getattr(event, "type", "") or ""),
            "error": f"{type(exc).__name__}: {exc}",
            "transient": transient,
        }
        self.warnings.append(info)
        if len(self.warnings) > 50:
            del self.warnings[: len(self.warnings) - 50]
        log.warning(
            "hotspot watcher %s event seq=%s task=%s: %s",
            "transient error on" if transient else "dead-lettered",
            info["seq"],
            info["task_id"] or "—",
            info["error"],
        )
        key = _TRANSIENT_ERROR_KEY if transient else _DEAD_LETTER_KEY
        try:
            with HotspotStore(self.home) as store:
                store.set_state(key, json.dumps(info, ensure_ascii=False))
        except sqlite3.Error:
            log.warning("could not persist hotspot watch warning", exc_info=True)

    def _initial_cursor(self) -> int:
        with HotspotStore(self.home) as store:
            saved = store.get_state(_CURSOR_KEY)
            if saved:
                try:
                    return max(0, int(saved))
                except ValueError:
                    pass
            # 没有保存状态时从 0 重放既有事件（幂等），而不是跳到 MAX(seq)
            # 静默丢弃 watcher 启动前已经成功的任务事件。
            store.set_state(_CURSOR_KEY, "0")
        return 0

    def _latest_seq(self) -> int:
        if not self._events_db.is_file():
            return 0
        with sqlite_session(
            self._events_db,
            timeout=10.0,
            wal=False,
            foreign_keys=False,
            row_factory=False,
            read_only=True,
        ) as conn:
            row = conn.execute("SELECT MAX(seq) FROM events").fetchone()
            return int(row[0] or 0) if row else 0

    # ---- 任务读取 ----------------------------------------------------------
    def _process_event(self, event: Any) -> dict[str, Any] | None:
        if event.type is not EventType.TASK_STATE or not event.task_id:
            return None
        if str(event.payload.get("state", "")) != "succeeded":
            return None
        task_id = str(event.task_id)
        row = self._task_row(task_id)
        if row is None:
            raise _PermanentEventSkip(f"task row missing: {task_id}")
        task_type = str(row["task_type"])
        explicit = _event_affected_strains(event.payload)
        if task_type in _ANALYSIS_TYPES:
            run = read_run_by_task(task_id, self._runs_db)
            strain_ids = list(run.strain_ids) if run is not None else []
            if explicit:
                resolved_explicit = self._resolve_strains(explicit)
                strain_ids = [*strain_ids, *sorted(explicit | set(resolved_explicit))]
            if not strain_ids:
                params = self._parse_task_params(row)
                samples = params.get("samples")
                if isinstance(samples, list):
                    strain_ids = [
                        str(item) for item in samples if str(item).strip()
                    ]
            if not strain_ids:
                return None
            return self._service.scan_subjects(
                strain_ids,
                task_id=task_id,
                run_id=run.run_id if run is not None else "",
                actor="watcher",
            )
        if task_type == "record":
            if explicit:
                # 历史或 specimen 级 record 事件的 affected_strain_ids 可能携带
                # specimen_id/isolate_id；通过 strain_genotype_index 解析出子菌株，
                # 同时保留原 ID 以便对账已删除或未入索引主体。
                resolved_explicit = self._resolve_strains(explicit)
                merged = sorted(explicit | set(resolved_explicit))
                if not resolved_explicit and (self.home / "gom.sqlite").is_file():
                    fallback_ids, needs_full = self._record_affected_from_row(row)
                    strain_ids = sorted(set(merged) | set(fallback_ids))
                else:
                    strain_ids = merged
                    needs_full = False
            else:
                strain_ids, needs_full = self._record_affected_from_row(row)
            if needs_full:
                # 全量扫描已覆盖全部菌株，无需先跑一遍 scan_subjects 重复求值。
                result = self._service.scan_all(task_id=task_id, actor="watcher")
                return {
                    "new_matches": int(result.get("new_matches", 0) or 0),
                    "removed_matches": int(result.get("removed_matches", 0) or 0),
                }
            if not strain_ids:
                return None
            result = self._service.scan_subjects(
                strain_ids, task_id=task_id, actor="watcher"
            )
            return {
                "new_matches": int(result.get("new_matches", 0) or 0),
                "removed_matches": int(result.get("removed_matches", 0) or 0),
            }
        return None

    def _task_row(self, task_id: str) -> sqlite3.Row | None:
        if self._scan_tasks_conn is not None:
            return self._scan_tasks_conn.execute(
                "SELECT task_type, params_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        db = self.home / "tasks.sqlite"
        if not db.is_file():
            return None
        with sqlite_session(
            db,
            timeout=10.0,
            wal=False,
            foreign_keys=False,
            row_factory=True,
            read_only=True,
        ) as conn:
            return conn.execute(
                "SELECT task_type, params_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()

    def _task_type(self, task_id: str) -> str:
        row = self._task_row(task_id)
        return str(row["task_type"]) if row is not None else ""

    def _parse_task_params(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            raw = json.loads(str(row["params_json"] or "{}"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid task params_json: {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError("task params_json must be an object")
        return raw

    def _task_params(self, task_id: str) -> dict[str, Any]:
        row = self._task_row(task_id)
        if row is None:
            return {}
        return self._parse_task_params(row)

    def _task_samples(self, task_id: str) -> list[str]:
        params = self._task_params(task_id)
        samples = params.get("samples")
        if not isinstance(samples, list):
            return []
        return [str(item) for item in samples if str(item).strip()]

    def _record_subjects(self, task_id: str) -> list[str]:
        row = self._task_row(task_id)
        if row is None:
            return []
        strain_ids, _needs_full = self._record_affected_from_row(row)
        return strain_ids

    def _record_affected_from_row(
        self, row: sqlite3.Row
    ) -> tuple[list[str], bool]:
        params = self._parse_task_params(row)
        return self._record_affected_from_params(params)

    def _record_affected_from_params(  # noqa: C901 — record 类型分派集中
        self, params: dict[str, Any]
    ) -> tuple[list[str], bool]:
        entries = _record_entries(params)
        direct: set[str] = set()
        isolates: set[str] = set()
        specimens: set[str] = set()
        libraries: set[str] = set()
        needs_full = False
        saw_affecting = False
        for entry in entries:
            kind = str(entry.get("kind") or "")
            if kind in _NON_AFFECTING_RECORD_KINDS:
                continue
            if kind in _AFFECTING_RECORD_KINDS:
                saw_affecting = True
            _walk_subjects(entry, direct, isolates, specimens, libraries)
            if kind in {"lab_result_update", "lab_result_delete"}:
                result_id = str(entry.get("result_id") or "").strip()
                if not result_id:
                    needs_full = True
                else:
                    lab_row = self._lookup_lab_result(result_id)
                    if lab_row is None:
                        # 删除成功后行已不存在；旧匹配需要靠全量对账清理。
                        needs_full = True
                    else:
                        strain_id = str(lab_row.get("strain_id") or "").strip()
                        subject_id = str(lab_row.get("subject_id") or "").strip()
                        subject_type = str(lab_row.get("subject_type") or "")
                        if strain_id:
                            direct.add(strain_id)
                        if subject_id:
                            if subject_type == "specimen":
                                specimens.add(subject_id)
                            elif subject_type == "isolate":
                                isolates.add(subject_id)
                            else:
                                direct.add(subject_id)
            if kind == "specimen_assign":
                # 旧 specimen 关联在任务成功后已被覆盖、无法从参数恢复；
                # 保守全量对账确保迁出菌株/旧样本关联都被重估。
                needs_full = True
        if libraries:
            from bacmap.store.catalog import library_links

            direct.update(libraries)
            for library_id in sorted(libraries):
                links = library_links(self.home, library_id)
                if links.get("specimen_id"):
                    specimens.add(str(links["specimen_id"]))
                if links.get("isolate_id"):
                    isolates.add(str(links["isolate_id"]))
        resolved = set(self._resolve_strains(direct | isolates | specimens))
        if not resolved and saw_affecting:
            # 事件可能删除了菌株/样本关联，或参数含未知主体；全量扫描一次最安全。
            needs_full = True
        return sorted(resolved), needs_full

    def _lookup_lab_result(self, result_id: str) -> dict[str, str] | None:
        db = self.home / "data" / "bacmap.sqlite"
        if not db.is_file():
            return None
        with sqlite_session(
            db,
            timeout=10.0,
            wal=False,
            foreign_keys=False,
            row_factory=False,
            read_only=True,
        ) as conn:
            try:
                row = conn.execute(
                    "SELECT strain_id, subject_type, subject_id"
                    " FROM lab_results WHERE id = ?",
                    (result_id,),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return None
                raise
        if row is None:
            return None
        return {
            "strain_id": str(row[0] or ""),
            "subject_type": str(row[1] or ""),
            "subject_id": str(row[2] or ""),
        }

    def _resolve_strains(self, values: set[str]) -> list[str]:
        db = self.home / "gom.sqlite"
        if not values or not db.is_file():
            return []
        ordered = sorted(values)
        found: set[str] = set()
        columns: tuple[Literal["strain_id", "isolate_id", "specimen_id"], ...] = (
            "strain_id",
            "isolate_id",
            "specimen_id",
        )
        with sqlite_session(
            db,
            timeout=10.0,
            wal=False,
            foreign_keys=False,
            row_factory=False,
            read_only=True,
        ) as conn:
            for column in columns:
                found.update(self._query_strains_for_column(conn, column, ordered))
        return sorted(found)

    def _strains_for_strain_ids(self, strain_ids: set[str]) -> list[str]:
        return self._strains_for_column("strain_id", strain_ids)

    def _strains_for_isolates(self, isolate_ids: set[str]) -> list[str]:
        return self._strains_for_column("isolate_id", isolate_ids)

    def _strains_for_specimens(self, specimen_ids: set[str]) -> list[str]:
        return self._strains_for_column("specimen_id", specimen_ids)

    @staticmethod
    def _query_strains_for_column(
        conn: sqlite3.Connection,
        column: Literal["strain_id", "isolate_id", "specimen_id"],
        ordered: list[str],
    ) -> list[str]:
        found: list[str] = []
        for chunk in _chunks(ordered):
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT strain_id FROM strain_genotype_index"  # noqa: S608
                f" WHERE {column} IN ({placeholders})",
                chunk,
            ).fetchall()
            found.extend(str(row[0]) for row in rows)
        return found

    def _strains_for_column(
        self,
        column: Literal["strain_id", "isolate_id", "specimen_id"],
        values: set[str],
    ) -> list[str]:
        db = self.home / "gom.sqlite"
        if not db.is_file() or not values:
            return []
        ordered = sorted(values)
        with sqlite_session(
            db,
            timeout=10.0,
            wal=False,
            foreign_keys=False,
            row_factory=False,
            read_only=True,
        ) as conn:
            return self._query_strains_for_column(conn, column, ordered)


def _record_entries(params: dict[str, Any]) -> list[dict[str, Any]]:
    records = params.get("records")
    if isinstance(records, list):
        return [item for item in records if isinstance(item, dict)]
    if params.get("kind") == "batch" and isinstance(params.get("rows"), list):
        return [item for item in params["rows"] if isinstance(item, dict)]
    return [params]


def _event_affected_strains(payload: Any) -> set[str]:  # noqa: C901 — 递归解析事件载荷
    found: set[str] = set()

    def _collect(value: Any) -> None:
        if isinstance(value, str):
            if value.strip():
                found.add(value.strip())
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item.strip():
                    found.add(item.strip())

    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            if "affected_strain_ids" in value:
                _collect(value.get("affected_strain_ids"))
            for key in ("result", "result_json", "affected"):
                nested = value.get(key)
                if isinstance(nested, str):
                    try:
                        nested = json.loads(nested)
                    except ValueError:
                        nested = None
                if isinstance(nested, (dict, list)):
                    _walk(nested)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, (dict, list)):
                    _walk(item)

    _walk(payload)
    return found


def _walk_subjects(  # noqa: C901 — 递归解析自由结构记录参数
    value: Any,
    subjects: set[str],
    isolates: set[str],
    specimens: set[str],
    libraries: set[str] | None = None,
) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and item.strip():
                stripped = item.strip()
                if key == "specimen_id":
                    specimens.add(stripped)
                    continue
                if key == "isolate_id":
                    isolates.add(stripped)
                    continue
                if key == "library_id":
                    if libraries is not None:
                        libraries.add(stripped)
                    else:
                        subjects.add(stripped)
                    continue
                if key in _SUBJECT_KEYS:
                    subjects.add(stripped)
                    continue
            if isinstance(item, list) and key in {
                "isolates",
                "datasets",
                "libraries",
                "library_ids",
                "strain_ids",
                "subject_ids",
                "specimen_ids",
            }:
                for member in item:
                    if not isinstance(member, str) or not member.strip():
                        continue
                    stripped = member.strip()
                    if key == "isolates":
                        isolates.add(stripped)
                    elif key in {"datasets", "libraries", "library_ids"}:
                        if libraries is not None:
                            libraries.add(stripped)
                        else:
                            subjects.add(stripped)
                    elif key == "specimen_ids":
                        specimens.add(stripped)
                    else:
                        subjects.add(stripped)
                continue
            _walk_subjects(item, subjects, isolates, specimens, libraries)
    elif isinstance(value, list):
        for item in value:
            _walk_subjects(item, subjects, isolates, specimens, libraries)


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
        if existing is not None and existing.is_alive() and not existing.is_stopping():
            return existing
        watcher = HotspotWatcher(Path(home), poll_seconds=poll_seconds)
        _STARTED[key] = watcher
        watcher.start()
        return watcher


def stop_all() -> None:
    with _LOCK:
        watchers = list(_STARTED.values())
        _STARTED.clear()
    for watcher in watchers:
        watcher.stop()
