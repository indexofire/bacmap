"""SQLite models and ``HotspotStore`` for hotspots, queryers, matches, and reports."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from bacmap.research._hotspot_dsl import HotspotStatus, QueryValidationError
from bacmap.research._hotspot_subjects import _chunks
from bacmap.research.store import RESEARCH_MIGRATIONS, research_db_path
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import migrate


def _now() -> str:
    return datetime.now(UTC).isoformat()


_UNREAD_COUNT_SQL = (
    " (SELECT COUNT(*) FROM research_query_matches m"
    "  WHERE m.hotspot_id = h.hotspot_id AND m.seen_at = ''"
    "  AND m.dismissed_at = ''"
    "  AND NOT EXISTS (SELECT 1 FROM research_match_reads r"
    "  WHERE r.match_id = m.match_id AND r.user_id = ?)) AS unread_count"
)


class Hotspot(BaseModel):
    hotspot_id: str
    title: str
    question: str = ""
    owner_user_id: str = ""
    status: HotspotStatus = HotspotStatus.ACTIVE
    tags: list[str] = Field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    queryer_count: int = 0
    match_count: int = 0
    unread_count: int = 0


class Queryer(BaseModel):
    queryer_id: str
    hotspot_id: str
    name: str = ""
    dsl: dict[str, Any] = Field(default_factory=dict)
    dsl_version: int = 1
    active: bool = True
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    last_run_at: str = ""
    last_match_at: str = ""
    match_count: int = 0


class HotspotMatch(BaseModel):
    match_id: str
    hotspot_id: str
    queryer_id: str
    queryer_name: str = ""
    queryer_version: int = 1
    subject_type: str = "strain"
    subject_id: str
    run_id: str = ""
    specimen_id: str = ""
    isolate_id: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    matched_at: str = ""
    seen_at: str = ""
    dismissed_at: str = ""


class HotspotEvent(BaseModel):
    event_id: str
    hotspot_id: str
    queryer_id: str = ""
    event_type: str
    actor: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""


class HotspotReport(BaseModel):
    report_id: str
    hotspot_id: str
    queryer_id: str = ""
    background: str = "all"
    sha256: str
    path: str
    summary: dict[str, Any] = Field(default_factory=dict)
    created_by: str = ""
    created_at: str = ""


def _row_to_hotspot(
    row: sqlite3.Row,
    *,
    queryer_count: int = 0,
    match_count: int = 0,
    unread_count: int = 0,
) -> Hotspot:
    try:
        tags = json.loads(str(row["tags_json"] or "[]"))
    except ValueError:
        tags = []
    return Hotspot(
        hotspot_id=str(row["hotspot_id"]),
        title=str(row["title"]),
        question=str(row["question"] or ""),
        owner_user_id=str(row["owner_user_id"] or ""),
        status=HotspotStatus(str(row["status"])),
        tags=[str(tag) for tag in tags] if isinstance(tags, list) else [],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        queryer_count=queryer_count,
        match_count=match_count,
        unread_count=unread_count,
    )


def _row_to_report(row: sqlite3.Row) -> HotspotReport:
    try:
        summary = json.loads(str(row["summary_json"] or "{}"))
    except ValueError:
        summary = {}
    return HotspotReport(
        report_id=str(row["report_id"]),
        hotspot_id=str(row["hotspot_id"]),
        queryer_id=str(row["queryer_id"] or ""),
        background=str(row["background"] or "all"),
        sha256=str(row["sha256"]),
        path=str(row["path"]),
        summary=summary if isinstance(summary, dict) else {},
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
    )


def _row_to_queryer(row: sqlite3.Row, *, match_count: int = 0) -> Queryer:
    try:
        dsl = json.loads(str(row["dsl_json"] or "{}"))
    except ValueError:
        dsl = {}
    return Queryer(
        queryer_id=str(row["queryer_id"]),
        hotspot_id=str(row["hotspot_id"]),
        name=str(row["name"] or ""),
        dsl=dsl if isinstance(dsl, dict) else {},
        dsl_version=int(row["dsl_version"]),
        active=bool(row["active"]),
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        last_run_at=str(row["last_run_at"] or ""),
        last_match_at=str(row["last_match_at"] or ""),
        match_count=match_count,
    )


def _row_to_match(row: sqlite3.Row) -> HotspotMatch:
    try:
        evidence = json.loads(str(row["evidence_json"] or "{}"))
    except ValueError:
        evidence = {}
    return HotspotMatch(
        match_id=str(row["match_id"]),
        hotspot_id=str(row["hotspot_id"]),
        queryer_id=str(row["queryer_id"]),
        queryer_name=str(row["queryer_name"] or ""),
        queryer_version=int(row["queryer_version"]),
        subject_type=str(row["subject_type"]),
        subject_id=str(row["subject_id"]),
        run_id=str(row["run_id"] or ""),
        specimen_id=str(row["specimen_id"] or ""),
        isolate_id=str(row["isolate_id"] or ""),
        evidence=evidence if isinstance(evidence, dict) else {},
        matched_at=str(row["matched_at"]),
        seen_at=str(row["user_seen_at"] or row["seen_at"] or ""),
        dismissed_at=str(row["dismissed_at"] or ""),
    )


class HotspotStore:
    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self.db = research_db_path(home)
        self._owns_conn = conn is None
        if conn is not None:
            self._conn = conn
        else:
            migrate(self.db, RESEARCH_MIGRATIONS)
            self._conn = connect_sqlite(
                self.db,
                timeout=30.0,
                wal=True,
                foreign_keys=False,
                isolation_level=None,
                row_factory=True,
            )

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    def __enter__(self) -> HotspotStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """Write transaction serializing read-modify-write across connections.

        ``isolation_level=None`` means autocommit by default; matching
        reconciliation and add_matches need an explicit ``BEGIN IMMEDIATE`` so
        two watcher/scan connections cannot both observe "no row" and insert
        duplicates with different run ids.
        """
        if self._conn.in_transaction:
            yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        else:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")

    # ---- hotspots ---------------------------------------------------------
    def create_hotspot(
        self, title: str, question: str, tags: list[str], owner: str
    ) -> Hotspot:
        hotspot_id = f"hotspot-{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._transaction():
            self._conn.execute(
                "INSERT INTO research_hotspots (hotspot_id, title, question,"
                " owner_user_id, status, tags_json, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    hotspot_id,
                    title.strip(),
                    question.strip(),
                    owner,
                    HotspotStatus.ACTIVE.value,
                    json.dumps(tags, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            self.append_event(hotspot_id, "hotspot.created", owner, {"title": title})
            return self.get_hotspot(hotspot_id)

    def list_hotspots(
        self,
        limit: int = 100,
        *,
        include_archived: bool = False,
        user_id: str = "cli",
    ) -> list[Hotspot]:
        where = "" if include_archived else " WHERE h.status = 'active'"
        rows = self._conn.execute(
            "SELECT h.*,"  # noqa: S608
            " (SELECT COUNT(*) FROM research_queryers q"
            "  WHERE q.hotspot_id = h.hotspot_id AND q.active = 1) AS queryer_count,"
            " (SELECT COUNT(*) FROM research_query_matches m"
            "  WHERE m.hotspot_id = h.hotspot_id AND m.dismissed_at = '') AS match_count,"
            + _UNREAD_COUNT_SQL
            + f" FROM research_hotspots h{where}"
            " ORDER BY h.updated_at DESC LIMIT ?",
            (user_id, max(1, min(limit, 500))),
        ).fetchall()
        return [
            _row_to_hotspot(
                row,
                queryer_count=int(row["queryer_count"]),
                match_count=int(row["match_count"]),
                unread_count=int(row["unread_count"]),
            )
            for row in rows
        ]

    def get_hotspot(self, hotspot_id: str, *, user_id: str = "cli") -> Hotspot:
        row = self._conn.execute(
            "SELECT h.*,"  # noqa: S608
            " (SELECT COUNT(*) FROM research_queryers q"
            "  WHERE q.hotspot_id = h.hotspot_id AND q.active = 1) AS queryer_count,"
            " (SELECT COUNT(*) FROM research_query_matches m"
            "  WHERE m.hotspot_id = h.hotspot_id AND m.dismissed_at = '') AS match_count,"
            + _UNREAD_COUNT_SQL
            + " FROM research_hotspots h WHERE h.hotspot_id = ?",
            (user_id, hotspot_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such hotspot: {hotspot_id}")
        return _row_to_hotspot(
            row,
            queryer_count=int(row["queryer_count"]),
            match_count=int(row["match_count"]),
            unread_count=int(row["unread_count"]),
        )

    def update_hotspot(
        self,
        hotspot_id: str,
        *,
        title: str | None = None,
        question: str | None = None,
        tags: list[str] | None = None,
        status: HotspotStatus | None = None,
        actor: str = "cli",
    ) -> Hotspot:
        if title is not None and not title.strip():
            raise QueryValidationError("hotspot title must not be empty")
        with self._transaction():
            current = self.get_hotspot(hotspot_id)
            self._conn.execute(
                "UPDATE research_hotspots SET title = ?, question = ?, tags_json = ?,"
                " status = ?, updated_at = ? WHERE hotspot_id = ?",
                (
                    title.strip() if title is not None else current.title,
                    question.strip() if question is not None else current.question,
                    json.dumps(
                        tags if tags is not None else current.tags, ensure_ascii=False
                    ),
                    (status or current.status).value,
                    _now(),
                    hotspot_id,
                ),
            )
            self.append_event(hotspot_id, "hotspot.updated", actor, {})
            return self.get_hotspot(hotspot_id)

    # ---- queryers ---------------------------------------------------------
    def create_queryer(
        self, hotspot_id: str, name: str, dsl: dict[str, Any], actor: str
    ) -> Queryer:
        queryer_id = f"queryer-{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._transaction():
            self.get_hotspot(hotspot_id)
            self._conn.execute(
                "INSERT INTO research_queryers (queryer_id, hotspot_id, name,"
                " dsl_json, dsl_version, active, created_by, created_at, updated_at)"
                " VALUES (?,?,?,?,1,1,?,?,?)",
                (
                    queryer_id,
                    hotspot_id,
                    name.strip(),
                    json.dumps(dsl, ensure_ascii=False),
                    actor,
                    now,
                    now,
                ),
            )
            self.append_event(
                hotspot_id, "queryer.created", actor, {"queryer_id": queryer_id}
            )
            return self.get_queryer(queryer_id)

    def list_queryers(self, hotspot_id: str) -> list[Queryer]:
        rows = self._conn.execute(
            "SELECT q.*,"
            " (SELECT COUNT(*) FROM research_query_matches m"
            "  WHERE m.queryer_id = q.queryer_id AND m.dismissed_at = '') AS match_count"
            " FROM research_queryers q WHERE q.hotspot_id = ?"
            " ORDER BY q.created_at",
            (hotspot_id,),
        ).fetchall()
        return [
            _row_to_queryer(row, match_count=int(row["match_count"])) for row in rows
        ]

    def get_queryer(self, queryer_id: str) -> Queryer:
        row = self._conn.execute(
            "SELECT q.*,"
            " (SELECT COUNT(*) FROM research_query_matches m"
            "  WHERE m.queryer_id = q.queryer_id AND m.dismissed_at = '') AS match_count"
            " FROM research_queryers q WHERE q.queryer_id = ?",
            (queryer_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such queryer: {queryer_id}")
        return _row_to_queryer(row, match_count=int(row["match_count"]))

    def update_queryer(
        self,
        queryer_id: str,
        *,
        name: str | None = None,
        dsl: dict[str, Any] | None = None,
        active: bool | None = None,
        bump_version: bool = False,
        actor: str = "cli",
    ) -> Queryer:
        with self._transaction():
            current = self.get_queryer(queryer_id)
            version = current.dsl_version + (1 if bump_version else 0)
            self._conn.execute(
                "UPDATE research_queryers SET name = ?, dsl_json = ?, dsl_version = ?,"
                " active = ?, updated_at = ? WHERE queryer_id = ?",
                (
                    name.strip() if name is not None else current.name,
                    json.dumps(
                        dsl if dsl is not None else current.dsl, ensure_ascii=False
                    ),
                    version,
                    1 if (active if active is not None else current.active) else 0,
                    _now(),
                    queryer_id,
                ),
            )
            self.append_event(
                current.hotspot_id, "queryer.updated", actor, {"queryer_id": queryer_id}
            )
            return self.get_queryer(queryer_id)

    def delete_queryer(self, queryer_id: str, actor: str = "cli") -> None:
        with self._transaction():
            queryer = self.get_queryer(queryer_id)
            match_ids = [
                str(row["match_id"])
                for row in self._conn.execute(
                    "SELECT match_id FROM research_query_matches WHERE queryer_id = ?",
                    (queryer_id,),
                ).fetchall()
            ]
            for chunk in _chunks(match_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM research_match_reads WHERE match_id IN ({placeholders})",  # noqa: S608
                    chunk,
                )
            self._conn.execute(
                "DELETE FROM research_query_matches WHERE queryer_id = ?",
                (queryer_id,),
            )
            self._conn.execute(
                "DELETE FROM research_queryers WHERE queryer_id = ?", (queryer_id,)
            )
            self.append_event(
                queryer.hotspot_id,
                "queryer.deleted",
                actor,
                {"queryer_id": queryer_id},
            )

    def active_queryers(self) -> list[Queryer]:
        rows = self._conn.execute(
            "SELECT q.*, 0 AS match_count FROM research_queryers q"
            " JOIN research_hotspots h ON h.hotspot_id = q.hotspot_id"
            " WHERE q.active = 1 AND h.status = 'active'"
            " ORDER BY q.created_at"
        ).fetchall()
        return [_row_to_queryer(row) for row in rows]

    # ---- matches ----------------------------------------------------------
    def add_matches(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        inserted = 0
        with self._transaction():
            queryer_ids = list(dict.fromkeys(str(row["queryer_id"]) for row in rows))
            live_queryers: dict[str, tuple[str, int]] = {}
            for chunk in _chunks(queryer_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                for qrow in self._conn.execute(
                    "SELECT queryer_id, hotspot_id, dsl_version"  # noqa: S608
                    f" FROM research_queryers WHERE queryer_id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    live_queryers[str(qrow["queryer_id"])] = (
                        str(qrow["hotspot_id"]),
                        int(qrow["dsl_version"]),
                    )
            for row in rows:
                qid = str(row["queryer_id"])
                hid = str(row["hotspot_id"])
                qver = int(row["queryer_version"])
                # Ignore rows from a stale scan whose queryer was deleted, moved,
                # or bumped to a newer DSL version before this transaction acquired
                # the write lock.
                if live_queryers.get(qid) != (hid, qver):
                    continue
                subject_type = str(row.get("subject_type", "strain"))
                subject_id = str(row["subject_id"])
                existing = self._conn.execute(
                    "SELECT match_id, run_id FROM research_query_matches"
                    " WHERE queryer_id = ? AND queryer_version = ?"
                    " AND subject_type = ? AND subject_id = ?"
                    " ORDER BY matched_at DESC, match_id DESC LIMIT 1",
                    (
                        qid,
                        qver,
                        subject_type,
                        subject_id,
                    ),
                ).fetchone()
                now = str(row.get("matched_at") or _now())
                evidence_json = json.dumps(row.get("evidence", {}), ensure_ascii=False)
                new_run_id = str(row.get("run_id") or "")
                if existing is not None:
                    # Deduplicate per (queryer, version, subject) regardless of run_id:
                    # re-analysis of the same strain must not add duplicate matches or
                    # new unread items. Refresh provenance on the existing row while
                    # preserving seen/dismissed state.
                    self._conn.execute(
                        "UPDATE research_query_matches SET run_id = ?, specimen_id = ?,"
                        " isolate_id = ?, evidence_json = ?, matched_at = ?"
                        " WHERE match_id = ?",
                        (
                            new_run_id or str(existing["run_id"] or ""),
                            row.get("specimen_id", ""),
                            row.get("isolate_id", ""),
                            evidence_json,
                            now,
                            str(existing["match_id"]),
                        ),
                    )
                    continue
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO research_query_matches"
                    " (match_id, hotspot_id, queryer_id, queryer_version, subject_type,"
                    "  subject_id, run_id, specimen_id, isolate_id, evidence_json,"
                    "  matched_at, seen_at, dismissed_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,'','')",
                    (
                        row["match_id"],
                        hid,
                        qid,
                        qver,
                        subject_type,
                        subject_id,
                        new_run_id,
                        row.get("specimen_id", ""),
                        row.get("isolate_id", ""),
                        evidence_json,
                        now,
                    ),
                )
                inserted += max(0, cur.rowcount)
        return inserted

    def reconcile_matches(
        self,
        queryer_id: str,
        queryer_version: int,
        keep_subject_ids: set[str],
        *,
        evaluated_subject_ids: set[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Remove matches for subjects that no longer satisfy the queryer.

        ``evaluated_subject_ids`` limits reconciliation to the incrementally
        evaluated subjects; ``None`` means full reconciliation across all
        existing matches of this queryer version. Also purges any lingering
        rows belonging to obsolete ``queryer_version`` values once the live
        version is verified inside the transaction. Returns removed
        ``(match_id, subject_id)`` pairs and deletes their per-user read rows.
        """
        with self._transaction():
            live_q = self._conn.execute(
                "SELECT dsl_version FROM research_queryers WHERE queryer_id = ?",
                (queryer_id,),
            ).fetchone()
            if live_q is None or int(live_q["dsl_version"]) != int(queryer_version):
                return []
            if evaluated_subject_ids is not None:
                if not evaluated_subject_ids:
                    return []
                candidates: list[tuple[str, str]] = []
                stale_removed: list[tuple[str, str]] = []
                ids_list = sorted(evaluated_subject_ids)
                for chunk in _chunks(ids_list, 500):
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        "SELECT match_id, subject_id FROM research_query_matches"  # noqa: S608
                        " WHERE queryer_id = ? AND queryer_version = ?"
                        " AND subject_type = 'strain'"
                        f" AND subject_id IN ({placeholders})",
                        [queryer_id, queryer_version, *chunk],
                    ).fetchall()
                    candidates.extend(
                        (str(row["match_id"]), str(row["subject_id"]))
                        for row in rows
                    )
                    stale_rows = self._conn.execute(
                        "SELECT match_id, subject_id FROM research_query_matches"  # noqa: S608
                        " WHERE queryer_id = ? AND queryer_version != ?"
                        " AND subject_type = 'strain'"
                        f" AND subject_id IN ({placeholders})",
                        [queryer_id, queryer_version, *chunk],
                    ).fetchall()
                    stale_removed.extend(
                        (str(row["match_id"]), str(row["subject_id"]))
                        for row in stale_rows
                    )
            else:
                rows = self._conn.execute(
                    "SELECT match_id, subject_id FROM research_query_matches"
                    " WHERE queryer_id = ? AND queryer_version = ?"
                    " AND subject_type = 'strain'",
                    (queryer_id, queryer_version),
                ).fetchall()
                candidates = [
                    (str(row["match_id"]), str(row["subject_id"])) for row in rows
                ]
                stale_rows = self._conn.execute(
                    "SELECT match_id, subject_id FROM research_query_matches"
                    " WHERE queryer_id = ? AND queryer_version != ?",
                    (queryer_id, queryer_version),
                ).fetchall()
                stale_removed = [
                    (str(row["match_id"]), str(row["subject_id"]))
                    for row in stale_rows
                ]
            removed = [
                (match_id, subject_id)
                for match_id, subject_id in candidates
                if subject_id not in keep_subject_ids
            ]
            removed.extend(stale_removed)
            if not removed:
                return []
            match_ids = [match_id for match_id, _ in removed]
            for chunk in _chunks(match_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM research_match_reads WHERE match_id IN ({placeholders})",  # noqa: S608
                    chunk,
                )
                self._conn.execute(
                    f"DELETE FROM research_query_matches WHERE match_id IN ({placeholders})",  # noqa: S608
                    chunk,
                )
            return removed

    def invalidate_matches(
        self,
        queryer_id: str,
        queryer_version: int,
        subject_ids: set[str],
    ) -> list[tuple[str, str]]:
        return self.reconcile_matches(
            queryer_id,
            queryer_version,
            set(),
            evaluated_subject_ids=subject_ids,
        )

    def delete_matches_for_queryer(self, queryer_id: str) -> None:
        with self._transaction():
            match_ids = [
                str(row["match_id"])
                for row in self._conn.execute(
                    "SELECT match_id FROM research_query_matches WHERE queryer_id = ?",
                    (queryer_id,),
                ).fetchall()
            ]
            for chunk in _chunks(match_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM research_match_reads WHERE match_id IN ({placeholders})",  # noqa: S608
                    chunk,
                )
            self._conn.execute(
                "DELETE FROM research_query_matches WHERE queryer_id = ?",
                (queryer_id,),
            )

    def touch_queryer_run(self, queryer_id: str, *, matched: bool) -> None:
        now = _now()
        with self._transaction():
            if matched:
                self._conn.execute(
                    "UPDATE research_queryers SET last_run_at = ?, last_match_at = ?"
                    " WHERE queryer_id = ?",
                    (now, now, queryer_id),
                )
            else:
                self._conn.execute(
                    "UPDATE research_queryers SET last_run_at = ? WHERE queryer_id = ?",
                    (now, queryer_id),
                )
            self._conn.execute(
                "UPDATE research_hotspots SET updated_at = ? WHERE hotspot_id ="
                " (SELECT hotspot_id FROM research_queryers WHERE queryer_id = ?)",
                (now, queryer_id),
            )

    def _match_where(
        self,
        hotspot_id: str,
        *,
        queryer_id: str | None,
        unseen_only: bool,
        include_dismissed: bool,
        user_id: str,
    ) -> tuple[str, list[Any]]:
        clauses = ["m.hotspot_id = ?"]
        args: list[Any] = [hotspot_id]
        if queryer_id:
            clauses.append("m.queryer_id = ?")
            args.append(queryer_id)
        if unseen_only:
            clauses.append("m.seen_at = ''")
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM research_match_reads r2"
                " WHERE r2.match_id = m.match_id AND r2.user_id = ?)"
            )
            args.append(user_id)
        if not include_dismissed:
            clauses.append("m.dismissed_at = ''")
        return " WHERE " + " AND ".join(clauses), args

    def list_matches(
        self,
        hotspot_id: str,
        *,
        queryer_id: str | None = None,
        unseen_only: bool = False,
        include_dismissed: bool = False,
        limit: int = 100,
        offset: int = 0,
        user_id: str = "cli",
    ) -> tuple[list[HotspotMatch], int]:
        where, args = self._match_where(
            hotspot_id,
            queryer_id=queryer_id,
            unseen_only=unseen_only,
            include_dismissed=include_dismissed,
            user_id=user_id,
        )
        total_row = self._conn.execute(
            f"SELECT COUNT(*) FROM research_query_matches m{where}",  # noqa: S608
            args,
        ).fetchone()
        total = int(total_row[0]) if total_row else 0
        rows = self._conn.execute(
            "SELECT m.*, q.name AS queryer_name, r.seen_at AS user_seen_at"  # noqa: S608
            " FROM research_query_matches m"
            " LEFT JOIN research_queryers q ON q.queryer_id = m.queryer_id"
            " LEFT JOIN research_match_reads r ON r.match_id = m.match_id"
            " AND r.user_id = ?"
            + where
            + " ORDER BY m.matched_at DESC, m.match_id DESC LIMIT ? OFFSET ?",
            [user_id, *args, max(1, min(limit, 500)), max(0, offset)],
        ).fetchall()
        return [_row_to_match(row) for row in rows], total

    def iter_matches(
        self,
        hotspot_id: str,
        *,
        queryer_id: str | None = None,
        unseen_only: bool = False,
        include_dismissed: bool = False,
        user_id: str = "cli",
        batch_size: int = 500,
        match_ids: list[str] | None = None,
    ) -> Iterator[HotspotMatch]:
        """确定性 keyset 分页读取全部命中（不受 list_matches 的 500 上限影响）。"""
        if match_ids is not None and not match_ids:
            return
        wanted = set(match_ids) if match_ids is not None else None
        page_size = max(1, min(batch_size, 500))
        last: tuple[str, str] | None = None
        while True:
            where, args = self._match_where(
                hotspot_id,
                queryer_id=queryer_id,
                unseen_only=unseen_only,
                include_dismissed=include_dismissed,
                user_id=user_id,
            )
            where_sql = where
            select_args = [user_id, *args]
            if last is not None:
                where_sql += (
                    " AND (m.matched_at < ? OR (m.matched_at = ? AND m.match_id < ?))"
                )
                select_args.extend([last[0], last[0], last[1]])
            select_args.append(page_size)
            rows = self._conn.execute(
                "SELECT m.*, q.name AS queryer_name, r.seen_at AS user_seen_at"  # noqa: S608
                " FROM research_query_matches m"
                " LEFT JOIN research_queryers q ON q.queryer_id = m.queryer_id"
                " LEFT JOIN research_match_reads r ON r.match_id = m.match_id"
                " AND r.user_id = ?"
                + where_sql
                + " ORDER BY m.matched_at DESC, m.match_id DESC LIMIT ?",
                select_args,
            ).fetchall()
            if not rows:
                return
            for row in rows:
                item = _row_to_match(row)
                if wanted is None or item.match_id in wanted:
                    yield item
            last = (str(rows[-1]["matched_at"]), str(rows[-1]["match_id"]))
            if len(rows) < page_size:
                return

    def mark_seen(
        self,
        hotspot_id: str,
        match_ids: list[str] | None = None,
        *,
        user_id: str = "cli",
    ) -> int:
        if match_ids is not None and len(match_ids) == 0:
            return 0
        base_clauses = [
            "m.hotspot_id = ?",
            "m.dismissed_at = ''",
            "m.seen_at = ''",
            "NOT EXISTS (SELECT 1 FROM research_match_reads r"
            " WHERE r.match_id = m.match_id AND r.user_id = ?)",
        ]
        with self._transaction():
            found_ids: list[str] = []
            if match_ids is None:
                rows = self._conn.execute(
                    "SELECT m.match_id FROM research_query_matches m WHERE "  # noqa: S608
                    + " AND ".join(base_clauses),
                    [hotspot_id, user_id],
                ).fetchall()
                found_ids = [str(row["match_id"]) for row in rows]
            else:
                unique_ids = list(dict.fromkeys(str(mid) for mid in match_ids))
                for start in range(0, len(unique_ids), 500):
                    chunk = unique_ids[start : start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    clauses = [*base_clauses, f"m.match_id IN ({placeholders})"]
                    rows = self._conn.execute(
                        "SELECT m.match_id FROM research_query_matches m WHERE "  # noqa: S608
                        + " AND ".join(clauses),
                        [hotspot_id, user_id, *chunk],
                    ).fetchall()
                    found_ids.extend(str(row["match_id"]) for row in rows)
            if not found_ids:
                return 0
            now = _now()
            before = self._conn.total_changes
            self._conn.executemany(
                "INSERT OR IGNORE INTO research_match_reads (match_id, user_id, seen_at)"
                " VALUES (?,?,?)",
                [(mid, user_id, now) for mid in found_ids],
            )
            return self._conn.total_changes - before

    def dismiss_match(self, match_id: str, *, user_id: str = "cli") -> bool:
        now = _now()
        with self._transaction():
            cur = self._conn.execute(
                "UPDATE research_query_matches SET dismissed_at = ? WHERE match_id = ?",
                (now, match_id),
            )
            if cur.rowcount:
                self._conn.execute(
                    "INSERT OR IGNORE INTO research_match_reads (match_id, user_id, seen_at)"
                    " VALUES (?,?,?)",
                    (match_id, user_id, now),
                )
            return bool(cur.rowcount)

    def get_match(self, match_id: str) -> HotspotMatch | None:
        row = self._conn.execute(
            "SELECT m.*, q.name AS queryer_name FROM research_query_matches m"
            " LEFT JOIN research_queryers q ON q.queryer_id = m.queryer_id"
            " WHERE m.match_id = ?",
            (match_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            evidence = json.loads(str(row["evidence_json"] or "{}"))
        except ValueError:
            evidence = {}
        return HotspotMatch(
            match_id=str(row["match_id"]),
            hotspot_id=str(row["hotspot_id"]),
            queryer_id=str(row["queryer_id"]),
            queryer_name=str(row["queryer_name"] or ""),
            queryer_version=int(row["queryer_version"]),
            subject_type=str(row["subject_type"]),
            subject_id=str(row["subject_id"]),
            run_id=str(row["run_id"] or ""),
            specimen_id=str(row["specimen_id"] or ""),
            isolate_id=str(row["isolate_id"] or ""),
            evidence=evidence if isinstance(evidence, dict) else {},
            matched_at=str(row["matched_at"]),
            seen_at=str(row["seen_at"] or ""),
            dismissed_at=str(row["dismissed_at"] or ""),
        )

    # ---- events -----------------------------------------------------------
    def append_event(
        self,
        hotspot_id: str,
        event_type: str,
        actor: str,
        payload: dict[str, Any],
        *,
        queryer_id: str = "",
    ) -> None:
        self._conn.execute(
            "INSERT INTO research_hotspot_events (event_id, hotspot_id, queryer_id,"
            " event_type, actor, payload_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (
                f"hevent-{uuid.uuid4().hex[:12]}",
                hotspot_id,
                queryer_id,
                event_type,
                actor,
                json.dumps(payload, ensure_ascii=False),
                _now(),
            ),
        )

    def list_events(self, hotspot_id: str, limit: int = 50) -> list[HotspotEvent]:
        rows = self._conn.execute(
            "SELECT * FROM research_hotspot_events WHERE hotspot_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (hotspot_id, max(1, min(limit, 200))),
        ).fetchall()
        events: list[HotspotEvent] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except ValueError:
                payload = {}
            events.append(
                HotspotEvent(
                    event_id=str(row["event_id"]),
                    hotspot_id=str(row["hotspot_id"]),
                    queryer_id=str(row["queryer_id"] or ""),
                    event_type=str(row["event_type"]),
                    actor=str(row["actor"] or ""),
                    payload=payload if isinstance(payload, dict) else {},
                    created_at=str(row["created_at"]),
                )
            )
        return events

    # ---- reports ----------------------------------------------------------
    def add_report(
        self,
        report_id: str,
        hotspot_id: str,
        queryer_id: str,
        background: str,
        sha256: str,
        path: str,
        summary: dict[str, Any],
        actor: str,
    ) -> HotspotReport:
        self._conn.execute(
            "INSERT INTO research_hotspot_reports (report_id, hotspot_id, queryer_id,"
            " background, sha256, path, summary_json, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                report_id,
                hotspot_id,
                queryer_id,
                background,
                sha256,
                path,
                json.dumps(summary, ensure_ascii=False),
                actor,
                _now(),
            ),
        )
        return self.get_report(report_id)

    def get_report(self, report_id: str) -> HotspotReport:
        row = self._conn.execute(
            "SELECT * FROM research_hotspot_reports WHERE report_id = ?",
            (report_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such hotspot report: {report_id}")
        return _row_to_report(row)

    def list_reports(self, hotspot_id: str, limit: int = 20) -> list[HotspotReport]:
        rows = self._conn.execute(
            "SELECT * FROM research_hotspot_reports WHERE hotspot_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (hotspot_id, max(1, min(limit, 200))),
        ).fetchall()
        return [_row_to_report(row) for row in rows]

    def latest_report(self, hotspot_id: str) -> HotspotReport | None:
        rows = self.list_reports(hotspot_id, limit=1)
        return rows[0] if rows else None

    def latest_promotion(self, hotspot_id: str) -> dict[str, str]:
        row = self._conn.execute(
            "SELECT payload_json FROM research_hotspot_events"
            " WHERE hotspot_id = ? AND event_type = 'hotspot.promoted'"
            " ORDER BY created_at DESC LIMIT 1",
            (hotspot_id,),
        ).fetchone()
        if row is None:
            return {}
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
        except ValueError:
            return {}
        if not isinstance(payload, dict):
            return {}
        return {
            key: str(payload.get(key) or "")
            for key in ("study_id", "cohort_id", "plan_id")
        }

    def get_state(self, key: str) -> str:
        row = self._conn.execute(
            "SELECT value FROM research_watch_state WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row is not None else ""

    def set_state(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO research_watch_state (key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def unread_counts(self, *, user_id: str = "cli") -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT m.hotspot_id, COUNT(*) AS n FROM research_query_matches m"
            " INNER JOIN research_hotspots h ON h.hotspot_id = m.hotspot_id"
            " WHERE h.status = 'active' AND m.seen_at = '' AND m.dismissed_at = ''"
            " AND NOT EXISTS (SELECT 1 FROM research_match_reads r"
            " WHERE r.match_id = m.match_id AND r.user_id = ?)"
            " GROUP BY m.hotspot_id",
            (user_id,),
        ).fetchall()
        return {str(row["hotspot_id"]): int(row["n"]) for row in rows}
