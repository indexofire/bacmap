"""领域事件日志（v1.5.2）：计划/任务关键转换的追加式记录。

- 存于 bacmap 自有的 ``tasks.sqlite``（``events`` 表，迁移 3），单调递增 ``seq``
  作为续传游标（SSE ``Last-Event-ID`` / ``GET /api/v1/events?after=``）；
- 事件**不是**任务真相：丢事件后客户端以任务/计划查询恢复状态（规则：状态只认任务表）；
- 只记录可验证的操作事实（谁、对什么、何时、结果），不记录提示词、模型输出或原始数据；
  ``data_class`` 标注载荷级别，供对外接口按级别过滤。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, JsonValue

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import migrate
from bacmap.tasks.spec import TASKS_MIGRATIONS
from bacmap.tools.spec import DataClass

MAX_PAGE = 500
_SQLITE_INT64_MAX = (1 << 63) - 1
_MAX_PRUNE_DAYS = 365_000


class EventType(StrEnum):
    PLAN_CREATED = "plan.created"
    PLAN_REVISED = "plan.revised"
    PLAN_REJECTED = "plan.rejected"
    PLAN_CONFIRMED = "plan.confirmed"
    PLAN_SUBMITTED = "plan.submitted"
    PLAN_FAILED = "plan.failed"
    TASK_SUBMITTED = "task.submitted"
    TASK_STEP = "task.step"
    TASK_STATE = "task.state"
    TASK_APPROVAL = "task.approval"
    AUTH_LOGIN = "auth.login"
    AUTH_LOGOUT = "auth.logout"
    USER_CREATED = "user.created"
    USER_UPDATED = "user.updated"
    IMPORT_UPLOADED = "import.uploaded"
    IMPORT_ADVISED = "import.advised"
    WETLAB_PROPOSED = "wetlab.proposed"
    IMPORT_APPROVED = "import.approved"
    IMPORT_REJECTED = "import.rejected"
    HOTSPOT_MATCH = "hotspot.match"
    SNV_ALERT = "snv.alert"
    GENOME_QC_ALERT = "genome.qc_alert"
    SPECIES_CONFLICT = "species.conflict"
    CHAT_MESSAGE = "chat.message"


class Event(BaseModel):
    seq: int
    event_id: str
    type: EventType
    occurred_at: str
    actor: str
    task_id: str | None
    plan_id: str | None
    data_class: DataClass
    payload: dict[str, JsonValue]


class EventLog:
    def __init__(self, db_path: Path) -> None:
        self._db = Path(db_path)
        migrate(self._db, TASKS_MIGRATIONS)

    @contextmanager
    def _conn(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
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
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def append(
        self,
        type_: EventType,
        *,
        task_id: str | None = None,
        plan_id: str | None = None,
        actor: str = "",
        payload: dict[str, JsonValue] | None = None,
        data_class: DataClass = DataClass.D0,
        idempotency_key: str | None = None,
    ) -> int:
        with self._txn() as conn:
            return self.append_on(
                conn,
                type_,
                task_id=task_id,
                plan_id=plan_id,
                actor=actor,
                payload=payload,
                data_class=data_class,
                idempotency_key=idempotency_key,
            )

    def append_on(
        self,
        conn: sqlite3.Connection,
        type_: EventType,
        *,
        task_id: str | None = None,
        plan_id: str | None = None,
        actor: str = "",
        payload: dict[str, JsonValue] | None = None,
        data_class: DataClass = DataClass.D0,
        idempotency_key: str | None = None,
    ) -> int:
        """在调用方事务内追加事件（状态迁移与事件同事务提交）。

        指定 ``idempotency_key`` 时事件 ID 由键确定性派生，重复追加返回既有 seq；
        计划生命周期事件自动按 ``(plan_id, version, state, type)`` 去重（并发确认/
        崩溃重试不会产生重复事件，且无需额外 schema 约束）。
        """
        event_type = EventType(type_)
        body = payload or {}
        key = idempotency_key
        if (
            key is None
            and plan_id
            and isinstance(body, dict)
            and "version" in body
            and event_type.value.startswith("plan.")
        ):
            key = (
                f"plan:{event_type.value}:{plan_id}:{body.get('version')}:"
                f"{body.get('state', '')}"
            )
        event_id = (
            hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
            if key is not None
            else uuid.uuid4().hex
        )
        payload_json = json.dumps(body, ensure_ascii=False, allow_nan=False)
        cur = conn.execute(
            "INSERT OR IGNORE INTO events (event_id, type, occurred_at, actor, task_id, plan_id,"
            " data_class, payload_json) VALUES (?,?,?,?,?,?,?,?)",
            (
                event_id,
                event_type.value,
                datetime.now(UTC).isoformat(),
                actor,
                task_id,
                plan_id,
                int(data_class),
                payload_json,
            ),
        )
        if key is not None and cur.rowcount == 0:
            row = conn.execute(
                "SELECT seq FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row is not None:
                return int(row[0])
        seq = cur.lastrowid
        if seq is None:
            raise RuntimeError("event insert returned no rowid")
        return int(seq)

    def list(
        self,
        *,
        after: int = 0,
        limit: int = 100,
        task_id: str | None = None,
        plan_id: str | None = None,
        max_data_class: DataClass = DataClass.D4,
    ) -> list[Event]:
        if isinstance(after, bool) or not isinstance(after, int):
            raise ValueError(f"after must be an integer, got {after!r}")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError(f"limit must be an integer, got {limit!r}")
        clamped_after = max(0, min(after, _SQLITE_INT64_MAX))
        clamped_limit = max(1, min(limit, MAX_PAGE))
        clauses = ["seq > ?", "data_class <= ?"]
        args: list[object] = [clamped_after, int(max_data_class)]
        if task_id is not None:
            clauses.append("task_id = ?")
            args.append(task_id)
        if plan_id is not None:
            clauses.append("plan_id = ?")
            args.append(plan_id)
        args.append(clamped_limit)
        with self._conn(read_only=True) as conn:
            rows = conn.execute(
                f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY seq LIMIT ?",  # noqa: S608
                args,
            ).fetchall()
        return [_event(r) for r in rows]

    def prune(self, older_than_days: int) -> int:
        """按保留期删除事件，返回删除条数（审计保留策略由管理员决定；见文档）。"""
        from datetime import timedelta

        if (
            isinstance(older_than_days, bool)
            or not isinstance(older_than_days, int)
            or older_than_days < 0
        ):
            raise ValueError(
                f"older_than_days must be >= 0, got {older_than_days!r}"
            )
        if older_than_days == 0:
            with self._txn() as conn:
                cur = conn.execute("DELETE FROM events")
                return int(cur.rowcount)
        if older_than_days > _MAX_PRUNE_DAYS:
            return 0
        cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
        with self._conn(read_only=True) as conn:
            rows = conn.execute("SELECT seq, occurred_at FROM events").fetchall()
        to_delete: list[int] = []
        for row in rows:
            parsed = _parse_utc_instant(str(row["occurred_at"] or ""))
            if parsed is not None and parsed < cutoff:
                to_delete.append(int(row["seq"]))
        if not to_delete:
            return 0
        deleted = 0
        with self._txn() as conn:
            for start in range(0, len(to_delete), 500):
                chunk = to_delete[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM events WHERE seq IN ({placeholders})",  # noqa: S608
                    chunk,
                )
                deleted += int(cur.rowcount)
        return deleted

    def last_seq(self) -> int:
        with self._conn(read_only=True) as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])


def _parse_utc_instant(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _event(row: sqlite3.Row) -> Event:
    return Event(
        seq=int(row["seq"]),
        event_id=row["event_id"],
        type=EventType(row["type"]),
        occurred_at=row["occurred_at"],
        actor=row["actor"],
        task_id=row["task_id"],
        plan_id=row["plan_id"],
        data_class=DataClass(int(row["data_class"])),
        payload=json.loads(row["payload_json"]),
    )
