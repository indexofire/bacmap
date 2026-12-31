"""版本化分析计划（v1.5.1，ADR-06/ADR-21）。

外部 Harness（或任何 MCP 客户端）只能**创建/修订**计划；确认只发生在 bacmap 自有的
可信界面（CLI / Web），并且必须给出被确认的 ``(plan_id, version, plan_hash)``：

- ``plan_hash`` = SHA-256(规范 JSON)，规范 JSON 只含影响执行的内容（类型化任务参数 +
  输入目录指纹），键排序、紧凑分隔、ASCII 转义；参数模型不含浮点，序列化确定；
- 修订产生新版本，旧版本 ``superseded``——确认 v1 不能执行 v2；
- 目录输入在建计划时记录指纹（相对路径 + 大小 + mtime），确认时复核，变化即冲突；
- 确认后以确定性 task_id（由 plan_id/version/序号派生）提交：重复确认、双端并发确认、
  崩溃后重试都只产生同一组任务（引擎对显式 task_id 幂等）。
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel, TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from bacmap.application.errors import Conflict, NotFound, ValidationFailed
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import migrate
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.params import (
    AnalyzeParams,
    MineParams,
    PlannableTask,
    ResearchParams,
    engine_params,
    task_type_of,
)
from bacmap.tasks.spec import TASKS_MIGRATIONS, TaskEngine, TaskId

MAX_TASKS_PER_PLAN = 10
_MIN_HASH_PREFIX = 12
# v1.10.11（ADR-23）：PlanTask 即 PlannableTask（analyze/curate/mine/write/research）。
PlanTask = PlannableTask
_TASKS_ADAPTER: TypeAdapter[list[PlanTask]] = TypeAdapter(list[PlannableTask])


class PlanState(StrEnum):
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    CONFIRMED = "confirmed"  # 已确认、提交进行中（崩溃后再次确认即续提交）
    SUBMITTED = "submitted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    FAILED = "failed"


class PlanRecord(BaseModel):
    plan_id: str
    version: int
    state: PlanState
    tasks: list[PlanTask]
    inputs: dict[str, str]
    plan_hash: str
    rationale: str
    created_by: str
    created_at: str
    updated_at: str
    confirmed_by: str
    confirmed_at: str
    task_ids: list[str]
    message: str

    @property
    def short_hash(self) -> str:
        return self.plan_hash[:_MIN_HASH_PREFIX]


def parse_tasks(raw: Any) -> list[PlanTask]:
    """不可信输入 → 类型化任务列表（MCP/HTTP 边界使用）。"""
    try:
        return _TASKS_ADAPTER.validate_python(raw)
    except PydanticValidationError as exc:
        raise ValidationFailed(_brief(exc)) from exc


def _brief(exc: PydanticValidationError) -> str:
    parts = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(x) for x in err.get("loc", ()))
        parts.append(f"{loc}: {err.get('msg', '')}")
    return "; ".join(parts)


def _collect_dir_fingerprint_entries(
    current: Path,
    rel_prefix: tuple[str, ...],
    ancestors: set[tuple[int, int]],
    records: list[tuple[tuple[str, ...], bytes]],
) -> None:
    try:
        with os.scandir(current) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        raise ValidationFailed(f"cannot read directory {current}: {exc}") from exc
    for entry in entries:
        rel_parts = (*rel_prefix, entry.name)
        rel = "/".join(rel_parts)
        try:
            is_link = entry.is_symlink()
        except OSError as exc:
            raise ValidationFailed(f"cannot stat {entry.path}: {exc}") from exc
        if is_link:
            try:
                target = os.readlink(entry.path)
            except OSError as exc:
                raise ValidationFailed(f"cannot readlink {entry.path}: {exc}") from exc
            try:
                st = os.stat(entry.path)
            except OSError:
                records.append((rel_parts, f"D\0{rel}\0{target}\n".encode()))
                continue
            if stat.S_ISDIR(st.st_mode):
                dir_key = (st.st_dev, st.st_ino)
                if dir_key in ancestors:
                    raise ValidationFailed(
                        f"symlink cycle detected in input directory: {rel}"
                    )
                records.append((rel_parts, f"LD\0{rel}\0{target}\n".encode()))
                ancestors.add(dir_key)
                try:
                    _collect_dir_fingerprint_entries(
                        Path(entry.path), rel_parts, ancestors, records
                    )
                finally:
                    ancestors.discard(dir_key)
            elif stat.S_ISREG(st.st_mode):
                records.append(
                    (
                        rel_parts,
                        f"L\0{rel}\0{target}\0{st.st_size}\0{st.st_mtime_ns}\n".encode(),
                    )
                )
            else:
                records.append((rel_parts, f"LS\0{rel}\0{target}\n".encode()))
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise ValidationFailed(f"cannot stat {entry.path}: {exc}") from exc
        if stat.S_ISDIR(st.st_mode):
            dir_key = (st.st_dev, st.st_ino)
            ancestors.add(dir_key)
            try:
                _collect_dir_fingerprint_entries(
                    Path(entry.path), rel_parts, ancestors, records
                )
            finally:
                ancestors.discard(dir_key)
        elif stat.S_ISREG(st.st_mode):
            records.append(
                (rel_parts, f"{rel}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
            )


def directory_fingerprint(path: Path) -> str:
    """目录内容指纹（相对路径 + 大小 + mtime_ns；含符号链接目标与子目录遍历）。"""
    try:
        root_st = path.stat()
    except OSError as exc:
        raise ValidationFailed(f"directory not found: {path}") from exc
    if not stat.S_ISDIR(root_st.st_mode):
        raise ValidationFailed(f"directory not found: {path}")
    records: list[tuple[tuple[str, ...], bytes]] = []
    ancestors: set[tuple[int, int]] = {(root_st.st_dev, root_st.st_ino)}
    if path.is_symlink():
        try:
            records.append(((), f"ROOTLINK\0{os.readlink(path)}\n".encode()))
        except OSError as exc:
            raise ValidationFailed(f"cannot readlink {path}: {exc}") from exc
    _collect_dir_fingerprint_entries(path, (), ancestors, records)
    records.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    for _, payload in records:
        digest.update(payload)
    return f"files-v1:sha256:{digest.hexdigest()}"


def path_fingerprint(path: Path) -> str:
    """文件或目录指纹：确认前复核输入未被替换（目录递归；单文件取大小+mtime，链接含目标）。"""
    try:
        is_link = path.is_symlink()
        st = path.stat()
    except OSError as exc:
        raise ValidationFailed(f"input not found: {path}") from exc
    if stat.S_ISDIR(st.st_mode):
        return directory_fingerprint(path)
    if stat.S_ISREG(st.st_mode):
        if is_link:
            try:
                target = os.readlink(path)
            except OSError as exc:
                raise ValidationFailed(f"cannot readlink {path}: {exc}") from exc
            return f"symlink-v1:{target}:{st.st_size}:{st.st_mtime_ns}"
        return f"file-v1:{st.st_size}:{st.st_mtime_ns}"
    raise ValidationFailed(f"input not found: {path}")


def _is_confined_regular_file(path: Path, root: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _custom_pipeline_paths(home: Path, pipeline_spec: str) -> list[str]:  # noqa: C901
    """Resolve local YAML and custom .smk files referenced by a pipeline spec."""
    found: list[str] = []
    if pipeline_spec.startswith("/"):
        yaml_path = Path(pipeline_spec)
        found.append(str(yaml_path))
        base_dir = yaml_path.parent
    else:
        pipe_root = home / "config" / "pipelines"
        if pipe_root.is_symlink() or not pipe_root.is_dir():
            return found
        yaml_path = pipe_root / f"{pipeline_spec}.yaml"
        if not yaml_path.is_file():
            alt = pipe_root / f"{pipeline_spec}.yml"
            if alt.is_file():
                yaml_path = alt
        if not _is_confined_regular_file(yaml_path, pipe_root):
            return found
        found.append(str(yaml_path))
        base_dir = pipe_root

    if yaml_path.is_file():
        import yaml

        try:
            raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            raw = None
        if isinstance(raw, dict):
            modules = raw.get("modules")
            if isinstance(modules, list):
                base_resolved = base_dir.resolve()
                for item in modules:
                    if not isinstance(item, dict):
                        continue
                    rf = item.get("rule_file")
                    if not isinstance(rf, str) or not rf.strip():
                        continue
                    candidate = (base_dir / rf.strip()).resolve()
                    if candidate.is_relative_to(base_resolved) and candidate.is_file():
                        found.append(str(candidate))
            # bacmap.pipeline/1 declarative templates reference custom modules under
            # nodes[*].module == "custom:<name>" backed by workflows/custom_rules/.
            nodes = raw.get("nodes")
            custom_root = (home / "workflows" / "custom_rules").resolve()
            if isinstance(nodes, list) and custom_root.is_dir():
                for node in nodes:
                    if not isinstance(node, dict):
                        continue
                    mod = str(node.get("module") or "").strip()
                    if not mod.startswith("custom:"):
                        continue
                    mod_name = mod.removeprefix("custom:").strip()
                    if not mod_name or "/" in mod_name or "\\" in mod_name or ".." in mod_name:
                        continue
                    meta_path = (custom_root / f"{mod_name}.module.yaml").resolve()
                    if meta_path.is_relative_to(custom_root) and meta_path.is_file():
                        found.append(str(meta_path))
                        try:
                            meta = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
                        except (OSError, ValueError, yaml.YAMLError):
                            meta = None
                        if isinstance(meta, dict):
                            rf = meta.get("rule_file")
                            if isinstance(rf, str) and rf.strip():
                                smk = (custom_root / rf.strip()).resolve()
                                if smk.is_relative_to(custom_root) and smk.is_file():
                                    found.append(str(smk))
                    direct_smk = (custom_root / f"{mod_name}.smk").resolve()
                    if direct_smk.is_relative_to(custom_root) and direct_smk.is_file():
                        found.append(str(direct_smk))
    return list(dict.fromkeys(found))


def _analyze_input_paths(t: AnalyzeParams, home: Path | None) -> list[str]:
    out = [d for d in (t.fasta_dir, t.fastq_dir) if d]
    if t.pipeline:
        if home is not None:
            out.extend(_custom_pipeline_paths(home, t.pipeline))
        elif t.pipeline.startswith("/"):
            out.append(t.pipeline)
    elif home is not None:
        pipe_root = home / "config" / "pipelines"
        default_json = pipe_root / "_default.json"
        if not pipe_root.is_symlink() and _is_confined_regular_file(
            default_json, pipe_root
        ):
            out.append(str(default_json))
            from bacmap.store.pipelines import get_default_pipeline_name

            eff_default = get_default_pipeline_name(home)
            if eff_default:
                out.extend(_custom_pipeline_paths(home, eff_default))
    if t.sample_sheet_id and home is not None:
        sheet_dir = home / "uploads" / "sample_sheets"
        if not sheet_dir.is_symlink() and sheet_dir.is_dir():
            out.extend(
                str(c)
                for c in sorted(sheet_dir.glob(f"{t.sample_sheet_id}*"))
                if _is_confined_regular_file(c, sheet_dir)
            )
    return out


def _research_input_paths(t: ResearchParams) -> list[str]:
    out = [p for p in (t.data_path, t.code_path) if p]
    if t.analysis == "gaxis" and t.source:
        src = t.source.strip()
        if src and not src.startswith(("http://", "https://")):
            src_path = Path(src)
            if src_path.is_file() or src_path.is_dir():
                out.append(src)
    return out


def _input_paths(
    tasks: Sequence[PlanTask], *, home: Path | None = None
) -> list[str]:
    paths: list[str] = []
    for t in tasks:
        if isinstance(t, AnalyzeParams):
            paths.extend(_analyze_input_paths(t, home))
        elif isinstance(t, MineParams):
            paths.extend(t.input_paths)
        elif isinstance(t, ResearchParams):
            paths.extend(_research_input_paths(t))
    return sorted(set(paths))


def canonical_json(tasks: Sequence[PlanTask], inputs: dict[str, str]) -> str:
    payload = {
        "schema": 1,
        "tasks": [t.model_dump(mode="json") for t in tasks],
        "inputs": inputs,
    }
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def plan_hash(tasks: Sequence[PlanTask], inputs: dict[str, str]) -> str:
    return hashlib.sha256(canonical_json(tasks, inputs).encode("ascii")).hexdigest()


def plan_task_id(plan_id: str, version: int, index: int) -> TaskId:
    return TaskId(hashlib.sha256(f"plan:{plan_id}:{version}:{index}".encode()).hexdigest()[:32])


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _debug_mode(home: Path | None = None) -> bool:
    from bacmap.config import debug_mode

    try:
        return debug_mode(home)
    except TypeError:
        return debug_mode()


def _is_debug_for(home: Path) -> bool:
    try:
        return _debug_mode(home)
    except TypeError:
        return _debug_mode()


class PlanService:
    """计划的创建、修订、查询、拒绝与确认提交（CLI/Web/MCP 共用）。"""

    _submit_locks_guard: ClassVar[threading.Lock] = threading.Lock()
    _submit_locks: ClassVar[dict[tuple[str, str, int], threading.Lock]] = {}

    def __init__(self, engine: TaskEngine, db_path: Path) -> None:
        self._engine = engine
        self._db = Path(db_path)
        migrate(self._db, TASKS_MIGRATIONS)
        self._events = EventLog(self._db)

    @contextmanager
    def _conn(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        """数据库连接（只读路径使用 read_only=True，写路径使用 WAL），用后关闭。"""
        conn = connect_sqlite(
            self._db,
            timeout=30.0,
            wal=not read_only,
            isolation_level=None,
            read_only=read_only,
        )
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        """IMMEDIATE 写事务：成功提交、异常回滚，用后关闭。"""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    # ---- 写：创建 / 修订 / 拒绝 -------------------------------------------------

    def create(
        self, tasks: Sequence[PlanTask], rationale: str, actor: str
    ) -> PlanRecord:
        prepared = self._prepare_insert(tasks, rationale)
        plan_id = uuid.uuid4().hex[:16]
        with self._txn() as conn:
            self._insert_prepared(conn, plan_id, 1, prepared, actor)
            record = self._record_on(conn, plan_id, 1)
            self._emit(conn, EventType.PLAN_CREATED, record, actor)
        if _is_debug_for(self._db.parent):
            return self.confirm(plan_id, 1, record.plan_hash, "policy:debug-auto-confirm")
        return record

    def revise(
        self,
        plan_id: str,
        tasks: Sequence[PlanTask],
        rationale: str,
        actor: str,
    ) -> PlanRecord:
        with self._conn(read_only=True) as conn:
            latest_ro = self._latest_row(conn, plan_id)
            ro_state = PlanState(latest_ro["state"])
            if ro_state not in (PlanState.AWAITING_CONFIRMATION, PlanState.REJECTED):
                raise Conflict(
                    f"plan {plan_id} v{latest_ro['version']} is {ro_state.value}; cannot revise"
                )
        prepared = self._prepare_insert(tasks, rationale)
        with self._txn() as conn:
            latest = self._latest_row(conn, plan_id)
            state = PlanState(latest["state"])
            if state not in (PlanState.AWAITING_CONFIRMATION, PlanState.REJECTED):
                raise Conflict(
                    f"plan {plan_id} v{latest['version']} is {state.value}; cannot revise"
                )
            version = int(latest["version"]) + 1
            if state is PlanState.AWAITING_CONFIRMATION:
                self._set_state(conn, plan_id, version - 1, PlanState.SUPERSEDED, "")
            self._insert_prepared(conn, plan_id, version, prepared, actor)
            record = self._record_on(conn, plan_id, version)
            self._emit(conn, EventType.PLAN_REVISED, record, actor)
        if _is_debug_for(self._db.parent):
            return self.confirm(plan_id, version, record.plan_hash, "policy:debug-auto-confirm")
        return record

    def reject(self, plan_id: str, version: int, reason: str, actor: str) -> PlanRecord:
        with self._txn() as conn:
            changed = conn.execute(
                "UPDATE plans SET state = ?, message = ?, confirmed_by = ?, updated_at = ?"
                " WHERE plan_id = ? AND version = ? AND state = ?",
                (
                    PlanState.REJECTED.value,
                    f"rejected: {reason}".strip(),
                    actor,
                    _now(),
                    plan_id,
                    version,
                    PlanState.AWAITING_CONFIRMATION.value,
                ),
            ).rowcount
            record = self._record_on(conn, plan_id, version)
            if not changed:
                raise Conflict(
                    f"plan {plan_id} v{version} is {record.state.value}; cannot reject"
                )
            self._emit(conn, EventType.PLAN_REJECTED, record, actor)
        return record

    # ---- 确认并提交（仅可信界面调用） ----------------------------------------------

    @classmethod
    def _plan_submit_lock(cls, db: Path, plan_id: str, version: int) -> threading.Lock:
        key = (str(db.resolve()), plan_id, version)
        with cls._submit_locks_guard:
            lock = cls._submit_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                cls._submit_locks[key] = lock
            return lock

    def _verify_inputs_unchanged(self, record: PlanRecord) -> None:
        expected_paths = set(record.inputs) | set(
            _input_paths(record.tasks, home=self._db.parent)
        )
        try:
            current = {p: path_fingerprint(Path(p)) for p in expected_paths}
        except ValidationFailed as exc:
            raise Conflict(
                f"input of plan {record.plan_id} v{record.version} is gone: {exc.message}"
            ) from exc
        if current != record.inputs:
            raise Conflict(
                f"input directories of plan {record.plan_id} v{record.version} changed since "
                "the plan was created; revise the plan and confirm again"
            )

    def _wait_for_submission(
        self, plan_id: str, version: int, states: tuple[PlanState, ...], label: str
    ) -> PlanRecord:
        import time

        record = self.get(plan_id, version)
        deadline = time.monotonic() + 2.0
        while record.state in states and time.monotonic() < deadline:
            time.sleep(0.005)
            record = self.get(plan_id, version)
        if record.state is PlanState.SUBMITTED:
            return record
        raise Conflict(
            f"plan {plan_id} v{version} is already being {label} ({record.state.value})"
        )

    def _claim_confirmed(
        self, plan_id: str, version: int, actor: str
    ) -> tuple[PlanRecord, bool]:
        with self._txn() as conn:
            now = _now()
            claimed = (
                conn.execute(
                    "UPDATE plans SET state = ?, confirmed_by = ?, confirmed_at = ?,"
                    " updated_at = ? WHERE plan_id = ? AND version = ? AND state = ?",
                    (
                        PlanState.CONFIRMED.value,
                        actor,
                        now,
                        now,
                        plan_id,
                        version,
                        PlanState.AWAITING_CONFIRMATION.value,
                    ),
                ).rowcount
                > 0
            )
            record = self._record_on(conn, plan_id, version)
            if claimed:
                self._emit(conn, EventType.PLAN_CONFIRMED, record, actor)
            return record, claimed

    @contextmanager
    def _acquire_confirm_lock(
        self, plan_id: str, version: int
    ) -> Iterator[bool]:
        """进程内线程锁 + 跨进程非阻塞文件锁：防止多进程并发确认同一计划。"""
        submit_lock = self._plan_submit_lock(self._db, plan_id, version)
        if not submit_lock.acquire(blocking=False):
            yield False
            return
        lock_handle: Any = None
        acquired_flock = False
        try:
            lock_dir = self._db.parent / ".plan_confirm_locks"
            if not lock_dir.is_symlink():
                lock_dir.mkdir(parents=True, exist_ok=True)
                safe_key = hashlib.sha256(
                    f"{plan_id}:{version}".encode()
                ).hexdigest()[:24]
                lock_path = lock_dir / f"{safe_key}.lock"
                if not lock_path.is_symlink():
                    lock_handle = lock_path.open("a+", encoding="utf-8")
                    try:
                        fcntl.flock(
                            lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                        )
                        acquired_flock = True
                    except BlockingIOError:
                        yield False
                        return
            yield True
        finally:
            if lock_handle is not None:
                if acquired_flock:
                    with contextlib.suppress(OSError):
                        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    lock_handle.close()
            submit_lock.release()

    def confirm(self, plan_id: str, version: int, hash_or_prefix: str, actor: str) -> PlanRecord:
        record = self.get(plan_id, version)
        if len(hash_or_prefix) < _MIN_HASH_PREFIX or not record.plan_hash.startswith(
            hash_or_prefix.lower()
        ):
            raise Conflict(
                f"plan hash mismatch for {plan_id} v{version}: the plan you confirmed is not "
                f"the stored one (expected prefix {record.short_hash})"
            )
        if record.state is PlanState.SUBMITTED:
            return record
        with self._acquire_confirm_lock(plan_id, version) as acquired:
            if not acquired:
                return self._wait_for_submission(
                    plan_id,
                    version,
                    (PlanState.AWAITING_CONFIRMATION, PlanState.CONFIRMED),
                    "submitted",
                )
            record = self.get(plan_id, version)
            if record.state is PlanState.SUBMITTED:
                return record
            entered_awaiting = record.state is PlanState.AWAITING_CONFIRMATION
            claimed_this_call = False
            if entered_awaiting:
                self._verify_inputs_unchanged(record)
                record, claimed_this_call = self._claim_confirmed(plan_id, version, actor)
            if record.state is PlanState.SUBMITTED:
                return record
            if record.state is not PlanState.CONFIRMED:
                raise Conflict(
                    f"plan {plan_id} v{version} is {record.state.value}; cannot confirm"
                )
            if entered_awaiting and not claimed_this_call:
                return self._wait_for_submission(
                    plan_id, version, (PlanState.CONFIRMED,), "confirmed"
                )
            try:
                self._verify_inputs_unchanged(record)
            except Conflict as exc:
                if not record.task_ids:
                    self._finish_and_emit(
                        record,
                        PlanState.FAILED,
                        [],
                        exc.message,
                        EventType.PLAN_FAILED,
                        record.confirmed_by or actor,
                    )
                raise
            return self._submit(record)

    def _record_submitted_task_ids(
        self, record: PlanRecord, task_ids: list[str]
    ) -> None:
        with self._txn() as conn:
            conn.execute(
                "UPDATE plans SET task_ids_json = ?, updated_at = ?"
                " WHERE plan_id = ? AND version = ? AND state = ?",
                (
                    json.dumps(task_ids),
                    _now(),
                    record.plan_id,
                    record.version,
                    PlanState.CONFIRMED.value,
                ),
            )

    def _submit(self, record: PlanRecord) -> PlanRecord:
        submitted: list[str] = list(dict.fromkeys(record.task_ids))
        already_submitted = set(submitted)
        by = f"{record.confirmed_by} via plan {record.plan_id}@v{record.version}"
        for index, task in enumerate(record.tasks):
            tid = plan_task_id(record.plan_id, record.version, index)
            tid_str = str(tid)
            if tid_str in already_submitted:
                continue
            try:
                self._engine.submit(task_type_of(task), engine_params(task), by, task_id=tid)
            except (ValueError, NotImplementedError) as exc:
                return self._finish_and_emit(
                    record,
                    PlanState.FAILED,
                    submitted,
                    f"task {index} rejected: {exc}",
                    EventType.PLAN_FAILED,
                    record.confirmed_by,
                )
            submitted.append(tid_str)
            already_submitted.add(tid_str)
            self._record_submitted_task_ids(record, submitted)
        return self._finish_and_emit(
            record,
            PlanState.SUBMITTED,
            submitted,
            "",
            EventType.PLAN_SUBMITTED,
            record.confirmed_by,
        )

    def _emit(
        self, conn: sqlite3.Connection, type_: EventType, record: PlanRecord, actor: str
    ) -> None:
        self._events.append_on(
            conn,
            type_,
            plan_id=record.plan_id,
            actor=actor,
            payload={
                "version": record.version,
                "state": record.state.value,
                "plan_hash": record.plan_hash,
                "task_ids": list(record.task_ids),
            },
        )

    def _finish_and_emit(
        self,
        record: PlanRecord,
        state: PlanState,
        task_ids: list[str],
        message: str,
        event_type: EventType,
        actor: str,
    ) -> PlanRecord:
        with self._txn() as conn:
            changed = (
                conn.execute(
                    "UPDATE plans SET state = ?, task_ids_json = ?, message = ?, updated_at = ?"
                    " WHERE plan_id = ? AND version = ? AND state = ?",
                    (
                        state.value,
                        json.dumps(task_ids),
                        message,
                        _now(),
                        record.plan_id,
                        record.version,
                        PlanState.CONFIRMED.value,
                    ),
                ).rowcount
                > 0
            )
            updated = self._record_on(conn, record.plan_id, record.version)
            if changed:
                self._emit(conn, event_type, updated, actor)
        return updated

    # ---- 读 ---------------------------------------------------------------------

    def resolve_plan_id(self, plan_id_or_prefix: str) -> str:
        """完整 ID 或唯一十六进制短前缀 → 规范 plan_id。

        精确命中优先；非十六进制或无命中抛 ``NotFound``；匹配多个计划抛 ``Conflict``。
        """
        prefix = plan_id_or_prefix.strip().lower()
        # plan_id 恒为 16 位小写 hex：非十六进制输入直接按不存在处理，避免 LIKE
        # 通配符（% / _）把非法输入解析成前缀命中（与 TaskEngine.resolve_task_id 一致）。
        if not prefix or any(c not in "0123456789abcdef" for c in prefix):
            raise NotFound(f"no such plan: {plan_id_or_prefix}")
        with self._conn(read_only=True) as conn:
            exact = conn.execute(
                "SELECT plan_id FROM plans WHERE plan_id = ? LIMIT 1",
                (prefix,),
            ).fetchone()
            if exact is not None:
                return str(exact["plan_id"])
            rows = conn.execute(
                "SELECT DISTINCT plan_id FROM plans WHERE plan_id LIKE ?"
                " ORDER BY plan_id",
                (prefix + "%",),
            ).fetchall()
        if not rows:
            raise NotFound(f"no such plan: {plan_id_or_prefix}")
        if len(rows) > 1:
            candidates = ", ".join(str(r["plan_id"])[:12] for r in rows[:5])
            raise Conflict(
                f"ambiguous plan prefix {plan_id_or_prefix!r}; matches: {candidates}"
            )
        return str(rows[0]["plan_id"])

    def get(self, plan_id: str, version: int | None = None) -> PlanRecord:
        with self._conn(read_only=True) as conn:
            if version is None:
                row = self._latest_row(conn, plan_id)
            else:
                row = conn.execute(
                    "SELECT * FROM plans WHERE plan_id = ? AND version = ?", (plan_id, version)
                ).fetchone()
        if row is None:
            raise NotFound(f"no such plan: {plan_id}" + (f" v{version}" if version else ""))
        return _record(row)

    def list_plans(
        self, limit: int = 20, *, created_by: str | None = None
    ) -> list[PlanRecord]:
        with self._conn(read_only=True) as conn:
            if created_by is None:
                rows = conn.execute(
                    "SELECT p.* FROM plans p JOIN (SELECT plan_id, MAX(version) AS v FROM plans"
                    " GROUP BY plan_id) m ON p.plan_id = m.plan_id AND p.version = m.v"
                    " ORDER BY p.updated_at DESC LIMIT ?",
                    (max(1, min(limit, 200)),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT p.* FROM plans p JOIN (SELECT plan_id, MAX(version) AS v FROM plans"
                    " GROUP BY plan_id) m ON p.plan_id = m.plan_id AND p.version = m.v"
                    " WHERE p.created_by = ?"
                    " ORDER BY p.updated_at DESC LIMIT ?",
                    (created_by, max(1, min(limit, 200))),
                ).fetchall()
        return [_record(r) for r in rows]

    # ---- 内部 -------------------------------------------------------------------

    def _prepare_insert(
        self, tasks: Sequence[PlanTask], rationale: str
    ) -> tuple[str, str, str, str]:
        if not tasks:
            raise ValidationFailed("a plan needs at least one task")
        if len(tasks) > MAX_TASKS_PER_PLAN:
            raise ValidationFailed(f"a plan holds at most {MAX_TASKS_PER_PLAN} tasks")
        inputs = {
            p: path_fingerprint(Path(p))
            for p in _input_paths(tasks, home=self._db.parent)
        }
        tasks_json = json.dumps(
            [t.model_dump(mode="json") for t in tasks], ensure_ascii=False
        )
        return tasks_json, canonical_json(tasks, inputs), plan_hash(tasks, inputs), rationale[:2000]

    @staticmethod
    def _insert_prepared(
        conn: sqlite3.Connection,
        plan_id: str,
        version: int,
        prepared: tuple[str, str, str, str],
        actor: str,
    ) -> None:
        tasks_json, canon, digest, brief_rationale = prepared
        now = _now()
        conn.execute(
            "INSERT INTO plans (plan_id, version, state, tasks_json, canonical_json, plan_hash,"
            " rationale, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                plan_id,
                version,
                PlanState.AWAITING_CONFIRMATION.value,
                tasks_json,
                canon,
                digest,
                brief_rationale,
                actor,
                now,
                now,
            ),
        )

    def _insert(
        self,
        conn: sqlite3.Connection,
        plan_id: str,
        version: int,
        tasks: Sequence[PlanTask],
        rationale: str,
        actor: str,
    ) -> None:
        prepared = self._prepare_insert(tasks, rationale)
        self._insert_prepared(conn, plan_id, version, prepared, actor)

    @staticmethod
    def _latest_row(conn: sqlite3.Connection, plan_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = conn.execute(
            "SELECT * FROM plans WHERE plan_id = ? ORDER BY version DESC LIMIT 1", (plan_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no such plan: {plan_id}")
        return row

    @staticmethod
    def _record_on(conn: sqlite3.Connection, plan_id: str, version: int) -> PlanRecord:
        row: sqlite3.Row | None = conn.execute(
            "SELECT * FROM plans WHERE plan_id = ? AND version = ?",
            (plan_id, version),
        ).fetchone()
        if row is None:
            raise NotFound(f"no such plan: {plan_id} v{version}")
        return _record(row)

    @staticmethod
    def _set_state(
        conn: sqlite3.Connection, plan_id: str, version: int, state: PlanState, message: str
    ) -> None:
        conn.execute(
            "UPDATE plans SET state = ?, message = ?, updated_at = ?"
            " WHERE plan_id = ? AND version = ?",
            (state.value, message, _now(), plan_id, version),
        )


def _record(row: sqlite3.Row) -> PlanRecord:
    canonical = json.loads(row["canonical_json"])
    return PlanRecord(
        plan_id=row["plan_id"],
        version=int(row["version"]),
        state=PlanState(row["state"]),
        tasks=_TASKS_ADAPTER.validate_python(json.loads(row["tasks_json"])),
        inputs=dict(canonical.get("inputs", {})),
        plan_hash=row["plan_hash"],
        rationale=row["rationale"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        confirmed_by=row["confirmed_by"],
        confirmed_at=row["confirmed_at"],
        task_ids=list(json.loads(row["task_ids_json"])),
        message=row["message"],
    )
