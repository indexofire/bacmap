"""湿实验导入提案（v1.10.53）：上传与写入之间的审核态。

文件保存在 ``$BACMAP_HOME/imports/<job_id>/``；提案只记录摘要/错误和审核状态，
不写 specimen/isolate/library 元数据。审核通过后才由接口层提交 record batch 任务。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.schema import ensure_data_schema

IMPORT_JOB_DDL = """
CREATE TABLE IF NOT EXISTS import_jobs (
    job_id       TEXT PRIMARY KEY,
    filename     TEXT NOT NULL,
    file_sha256  TEXT NOT NULL,
    file_path    TEXT NOT NULL,
    status       TEXT NOT NULL,
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    reviewed_by  TEXT NOT NULL DEFAULT '',
    reviewed_at  TEXT NOT NULL DEFAULT '',
    review_note  TEXT NOT NULL DEFAULT '',
    task_id      TEXT NOT NULL DEFAULT '',
    sheet_args   TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT NOT NULL DEFAULT '{}',
    errors_json  TEXT NOT NULL DEFAULT '[]'
)
"""

# 列表排序白名单（字段名 → SQL 列）；未知字段回落到 created_at。
IMPORT_SORT_FIELDS = {
    "job_id": "job_id",
    "filename": "filename",
    "status": "status",
    "created_by": "created_by",
    "created_at": "created_at",
    "updated_at": "updated_at",
    "reviewed_at": "reviewed_at",
}

IMPORT_JOB_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_import_jobs_status"
    " ON import_jobs(status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_import_jobs_creator"
    " ON import_jobs(created_by, created_at)",
)

# 迁移 7（v1.10.56）：把导入提案扩展为通用湿实验提案。
IMPORT_JOB_V7 = (
    "ALTER TABLE import_jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'import'",
    "ALTER TABLE import_jobs ADD COLUMN payload_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE import_jobs ADD COLUMN target_type TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE import_jobs ADD COLUMN target_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE import_jobs ADD COLUMN base_version TEXT NOT NULL DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS idx_import_jobs_target"
    " ON import_jobs(target_type, target_id, status)",
)

# 不可信提案/上传元数据的边界（store 层兜底，Web 路由按需映射为 400/409）。
_MAX_ID_CHARS = 128
_MAX_NAME_CHARS = 512
_MAX_SHA_CHARS = 128
_MAX_VERSION_CHARS = 256
_MAX_FILE_PATH_CHARS = 4096
_MAX_PAYLOAD_ROWS = 5000
_MAX_META_JSON_BYTES = 1024 * 1024
_MAX_PAYLOAD_JSON_BYTES = 8 * 1024 * 1024
_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _check_text(name: str, value: Any, max_chars: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not allow_empty and not value.strip():
        raise ValueError(f"{name} must not be empty")
    if len(value) > max_chars:
        raise ValueError(f"{name} is too long (max {max_chars} characters)")
    return value


def _check_json(
    name: str, value: Any, expected: type, max_bytes: int
) -> str:
    if not isinstance(value, expected):
        raise ValueError(f"{name} has invalid type")
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} is not JSON-serializable: {exc}") from exc
    if len(text.encode("utf-8")) > max_bytes:
        raise ValueError(f"{name} exceeds {max_bytes} bytes")
    return text


class ImportJobService:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        ensure_data_schema(self.db_path)
        self._conn = connect_sqlite(
            self.db_path,
            timeout=30.0,
            wal=True,
            foreign_keys=True,
            isolation_level=None,
            row_factory=True,
        )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ImportJobService:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @staticmethod
    def _payload(row: sqlite3.Row) -> dict[str, Any]:
        def _json(value: str, fallback: Any, expected: type) -> Any:
            try:
                parsed = json.loads(value or "")
            except ValueError:
                return fallback
            return parsed if isinstance(parsed, expected) else fallback

        return {
            "job_id": str(row["job_id"]),
            "kind": str(row["kind"] or "import"),
            "target_type": str(row["target_type"] or ""),
            "target_id": str(row["target_id"] or ""),
            "base_version": str(row["base_version"] or ""),
            "payload": _json(str(row["payload_json"] or "[]"), [], list),
            "filename": str(row["filename"]),
            "file_sha256": str(row["file_sha256"]),
            "status": str(row["status"]),
            "created_by": str(row["created_by"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "reviewed_by": str(row["reviewed_by"] or ""),
            "reviewed_at": str(row["reviewed_at"] or ""),
            "review_note": str(row["review_note"] or ""),
            "task_id": str(row["task_id"] or ""),
            "sheet_args": _json(str(row["sheet_args"] or "{}"), {}, dict),
            "summary": _json(str(row["summary_json"] or "{}"), {}, dict),
            "errors": _json(str(row["errors_json"] or "[]"), [], list),
        }

    def _validate_create(
        self,
        *,
        job_id: str,
        filename: str,
        file_sha256: str,
        file_path: Path | str | None,
        created_by: str,
        sheet_args: dict[str, Any],
        summary: dict[str, Any],
        errors: list[str],
        kind: str,
        payload_rows: list[dict[str, Any]],
        target_type: str,
        target_id: str,
        base_version: str,
    ) -> tuple[str, str, str, str]:
        if kind not in {"import", "edit"}:
            raise ValueError(f"invalid import job kind: {kind!r}")
        if target_type not in {"", "specimen", "isolate", "library", "lab"}:
            raise ValueError(f"invalid target_type: {target_type!r}")
        _check_text("job_id", job_id, _MAX_ID_CHARS)
        if job_id in {".", ".."} or not _SAFE_JOB_ID_RE.fullmatch(job_id):
            raise ValueError(f"invalid job_id: {job_id!r}")
        _check_text("filename", filename, _MAX_NAME_CHARS)
        if (
            "/" in filename
            or "\\" in filename
            or "\x00" in filename
            or filename in {".", ".."}
            or ".." in filename
        ):
            raise ValueError(f"invalid filename: {filename!r}")
        _check_text("file_sha256", file_sha256, _MAX_SHA_CHARS, allow_empty=True)
        _check_text("created_by", created_by, _MAX_ID_CHARS)
        _check_text("target_type", target_type, 32, allow_empty=True)
        _check_text("target_id", target_id, _MAX_ID_CHARS, allow_empty=True)
        _check_text("base_version", base_version, _MAX_VERSION_CHARS, allow_empty=True)
        path_text = str(file_path) if file_path else ""
        _check_text("file_path", path_text, _MAX_FILE_PATH_CHARS, allow_empty=True)
        if "\x00" in path_text:
            raise ValueError("invalid file_path: NUL byte not allowed")
        if kind == "import":
            if target_type or target_id or base_version or payload_rows:
                raise ValueError("import job cannot carry a target or edit payload")
        else:
            if not target_type or not target_id:
                raise ValueError("edit proposal requires target_type and target_id")
            if not payload_rows:
                raise ValueError("edit proposal requires a payload")
        if len(payload_rows) > _MAX_PAYLOAD_ROWS:
            raise ValueError(f"payload has too many rows (max {_MAX_PAYLOAD_ROWS})")
        if not isinstance(errors, list) or any(
            not isinstance(item, str) for item in errors
        ):
            raise ValueError("errors must be a list of strings")
        sheet_text = _check_json(
            "sheet_args", sheet_args, dict, _MAX_META_JSON_BYTES
        )
        summary_text = _check_json("summary", summary, dict, _MAX_META_JSON_BYTES)
        errors_text = _check_json("errors", errors, list, _MAX_META_JSON_BYTES)
        payload_text = _check_json(
            "payload", payload_rows, list, _MAX_PAYLOAD_JSON_BYTES
        )
        return sheet_text, summary_text, errors_text, payload_text

    @staticmethod
    def _row_operations(row: sqlite3.Row) -> set[str]:
        ops: set[str] = set()
        try:
            payload = json.loads(str(row["payload_json"] or "[]"))
        except ValueError:
            payload = []
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict):
                    kind = str(item.get("kind") or "")
                    if kind:
                        ops.add(kind)
        if not ops:
            try:
                summary = json.loads(str(row["summary_json"] or "{}"))
            except ValueError:
                summary = {}
            if isinstance(summary, dict):
                op = str(summary.get("operation") or "")
                if op:
                    ops.add(op)
        return ops

    @staticmethod
    def _summary_operation(row: sqlite3.Row) -> str:
        ops = ImportJobService._row_operations(row)
        return sorted(ops)[0] if ops else ""

    def create(
        self,
        *,
        job_id: str,
        filename: str,
        file_sha256: str,
        file_path: Path | str | None,
        created_by: str,
        sheet_args: dict[str, Any],
        summary: dict[str, Any],
        errors: list[str],
        kind: str = "import",
        payload: list[dict[str, Any]] | None = None,
        target_type: str = "",
        target_id: str = "",
        base_version: str = "",
    ) -> dict[str, Any]:
        if payload is None:
            payload_rows: list[dict[str, Any]] = []
        else:
            if not isinstance(payload, list) or any(
                not isinstance(item, dict) for item in payload
            ):
                raise ValueError("payload must be a list of objects")
            payload_rows = payload
        (
            sheet_text,
            summary_text,
            errors_text,
            payload_text,
        ) = self._validate_create(
            job_id=job_id,
            filename=filename,
            file_sha256=file_sha256,
            file_path=file_path,
            created_by=created_by,
            sheet_args=sheet_args,
            summary=summary,
            errors=errors,
            kind=kind,
            payload_rows=payload_rows,
            target_type=target_type,
            target_id=target_id,
            base_version=base_version,
        )
        now = datetime.now(UTC).isoformat()
        new_ops = {
            str(item.get("kind") or "")
            for item in payload_rows
            if str(item.get("kind") or "")
        }
        if not new_ops:
            summary_op = str(summary.get("operation") or "")
            if summary_op:
                new_ops.add(summary_op)
        non_lab_ops = {op for op in new_ops if op != "lab_result"}
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if kind == "edit" and (non_lab_ops or not new_ops):
                pending = self._conn.execute(
                    "SELECT * FROM import_jobs WHERE target_type = ?"
                    " AND target_id = ? AND status = 'pending_review'",
                    (target_type, target_id),
                ).fetchall()
                for row in pending:
                    existing_ops = self._row_operations(row)
                    conflict = (
                        bool(existing_ops & non_lab_ops)
                        if non_lab_ops
                        else not existing_ops
                    )
                    if conflict:
                        if str(row["created_by"] or "") == created_by:
                            raise ValueError(
                                "a pending proposal already exists for this target: "
                                + str(row["job_id"])
                            )
                        raise ValueError(
                            "a pending proposal already exists for this target"
                        )
            self._conn.execute(
                "INSERT INTO import_jobs"
                " (job_id, filename, file_sha256, file_path, status, created_by,"
                "  created_at, updated_at, sheet_args, summary_json, errors_json,"
                "  kind, payload_json, target_type, target_id, base_version)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    filename,
                    file_sha256,
                    str(file_path) if file_path else "",
                    "pending_review",
                    created_by,
                    now,
                    now,
                    sheet_text,
                    summary_text,
                    errors_text,
                    kind,
                    payload_text,
                    target_type,
                    target_id,
                    base_version,
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        job = self.get(job_id)
        if job is None:  # pragma: no cover
            raise RuntimeError("created import job cannot be read back")
        return job

    def get(self, job_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM import_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return self._payload(row) if row else None

    def _home(self) -> Path:
        return (
            self.db_path.parent.parent
            if self.db_path.parent.name == "data"
            else self.db_path.parent
        )

    @staticmethod
    def _has_symlink_segment(base: Path, rel: Path) -> bool:
        cur = base
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return True
        return False

    def file_path(self, job_id: str) -> Path | None:
        if (
            not isinstance(job_id, str)
            or job_id in {".", ".."}
            or not _SAFE_JOB_ID_RE.fullmatch(job_id)
        ):
            return None
        row = self._conn.execute(
            "SELECT file_path FROM import_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            return None
        raw = str(row["file_path"] or "").strip()
        if not raw or "\x00" in raw:
            return None
        candidate = Path(raw)
        if (
            not candidate.is_absolute()
            or ".." in candidate.parts
            or candidate.is_symlink()
        ):
            return None
        imports_dir = self._home() / "imports"
        job_dir = imports_dir / job_id
        try:
            if imports_dir.is_symlink() or job_dir.is_symlink():
                return None
            resolved_imports = imports_dir.resolve()
            resolved_job_dir = job_dir.resolve()
            if (
                not resolved_job_dir.is_relative_to(resolved_imports)
                or resolved_job_dir == resolved_imports
            ):
                return None
            resolved_candidate = candidate.resolve()
            if (
                not resolved_candidate.is_relative_to(resolved_job_dir)
                or resolved_candidate == resolved_job_dir
            ):
                return None
            rel = resolved_candidate.relative_to(resolved_job_dir)
            if self._has_symlink_segment(job_dir, rel):
                return None
            if candidate.is_relative_to(job_dir):
                if self._has_symlink_segment(job_dir, candidate.relative_to(job_dir)):
                    return None
            elif candidate.is_relative_to(resolved_job_dir):
                if self._has_symlink_segment(
                    resolved_job_dir, candidate.relative_to(resolved_job_dir)
                ):
                    return None
            else:
                return None
        except OSError:
            return None
        return resolved_candidate

    def list(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        created_by: str | None = None,
        status: str = "",
        kind: str = "",
        sort: str = "created_at",
        order: str = "desc",
    ) -> Sequence[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if created_by is not None:
            clauses.append("created_by = ?")
            params.append(created_by)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        from bacmap.store.ordering import order_clause

        clause = order_clause(
            IMPORT_SORT_FIELDS, sort, order, tiebreak="job_id", default="created_at"
        )
        rows = self._conn.execute(
            "SELECT * FROM import_jobs" + where  # noqa: S608 — 片段由本模块常量拼装
            + clause
            + " LIMIT ? OFFSET ?",
            (*params, max(1, min(limit, 200)), max(0, offset)),
        ).fetchall()
        return [self._payload(row) for row in rows]

    def count(
        self, *, created_by: str | None = None, status: str = "", kind: str = ""
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if created_by is not None:
            clauses.append("created_by = ?")
            params.append(created_by)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM import_jobs" + where, params  # noqa: S608
        ).fetchone()
        return int(row[0]) if row else 0

    def mark_reviewed(
        self,
        job_id: str,
        *,
        status: str,
        reviewed_by: str,
        note: str = "",
        task_id: str = "",
    ) -> dict[str, Any] | None:
        if status not in {"submitted", "rejected", "withdrawn", "expired"}:
            raise ValueError(f"invalid import job status: {status}")
        now = datetime.now(UTC).isoformat()
        cur = self._conn.execute(
            "UPDATE import_jobs SET status = ?, reviewed_by = ?, reviewed_at = ?,"
            " review_note = ?, task_id = ?, updated_at = ?"
            " WHERE job_id = ? AND status = 'pending_review'",
            (status, reviewed_by, now, note[:1000], task_id, now, job_id),
        )
        if cur.rowcount == 0:
            return None
        return self.get(job_id)

    def pending_for_target(
        self, target_type: str, target_id: str
    ) -> Sequence[dict[str, Any]]:
        if not target_type or not target_id:
            return []
        rows = self._conn.execute(
            "SELECT * FROM import_jobs WHERE target_type = ? AND target_id = ?"
            " AND status = 'pending_review' ORDER BY created_at",
            (target_type, target_id),
        ).fetchall()
        return [self._payload(row) for row in rows]

    def count_pending_before(self, before: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM import_jobs"
            " WHERE status = 'pending_review' AND created_at < ?",
            (before,),
        ).fetchone()
        return int(row[0]) if row else 0

    def expire_pending(self, before: str) -> int:
        now = datetime.now(UTC).isoformat()
        cur = self._conn.execute(
            "UPDATE import_jobs SET status = 'expired', updated_at = ?"
            " WHERE status = 'pending_review' AND created_at < ?",
            (now, before),
        )
        return int(cur.rowcount)

    def terminal_before(self, before: str) -> Sequence[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM import_jobs WHERE status IN"
            " ('submitted','rejected','withdrawn','expired') AND updated_at < ?"
            " ORDER BY updated_at",
            (before,),
        ).fetchall()
        return [self._payload(row) for row in rows]

    def delete(self, job_id: str) -> bool:
        cur = self._conn.execute("DELETE FROM import_jobs WHERE job_id = ?", (job_id,))
        return cur.rowcount > 0
