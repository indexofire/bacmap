"""湿实验提案的目标版本/归属读取（v1.10.56，P4）。

只返回哈希/归属，不把 D4 原始值写入提案表；版本用于审核时检测目标是否在
提案提交后被别人修改。``target_type`` 取值：specimen / isolate / library / lab。

所有数据库读取都走只读连接且不执行迁移/建表（上传/审核时可能按行调用数千
次，不能每行构造 store service 跑 schema 校验）。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

ABSENT = "absent"


def _hash(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def _db_path(root: Path) -> Path:
    return root / "data" / "bacmap.sqlite"


def _open_ro(root: Path) -> sqlite3.Connection | None:
    db = _db_path(root)
    if not db.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _isolate_owner_conn(conn: sqlite3.Connection, isolate_id: str) -> str:
    if not _has_table(conn, "isolates"):
        return ""
    if _has_table(conn, "specimens"):
        row = conn.execute(
            "SELECT i.owner_user_id, i.specimen_id, s.owner_user_id AS specimen_owner"
            " FROM isolates i LEFT JOIN specimens s ON s.specimen_id = i.specimen_id"
            " WHERE i.isolate_id = ?",
            (isolate_id,),
        ).fetchone()
        if row is None:
            return ""
        return str(row["specimen_owner"] or row["owner_user_id"] or "")
    row = conn.execute(
        "SELECT owner_user_id FROM isolates WHERE isolate_id = ?", (isolate_id,)
    ).fetchone()
    return str(row["owner_user_id"] or "") if row is not None else ""


def target_exists(home: Path | str, target_type: str, target_id: str) -> bool:
    root = Path(home)
    if target_type == "library":
        from bacmap.store.catalog import library_exists

        return library_exists(root, target_id)
    conn = _open_ro(root)
    if conn is None:
        return False
    try:
        if target_type == "specimen":
            if not _has_table(conn, "specimens"):
                return False
            row = conn.execute(
                "SELECT 1 FROM specimens WHERE specimen_id = ?", (target_id,)
            ).fetchone()
            return row is not None
        if target_type == "isolate":
            if not _has_table(conn, "isolates"):
                return False
            row = conn.execute(
                "SELECT 1 FROM isolates WHERE isolate_id = ?", (target_id,)
            ).fetchone()
            return row is not None
        if target_type == "lab":
            if not _has_table(conn, "lab_results"):
                return False
            row = conn.execute(
                "SELECT 1 FROM lab_results WHERE id = ?", (target_id,)
            ).fetchone()
            return row is not None
        return False
    finally:
        conn.close()


def target_owner(home: Path | str, target_type: str, target_id: str) -> str:
    root = Path(home)
    if target_type == "library":
        from bacmap.store.catalog import library_identity

        return str(library_identity(root, target_id).get("owner_user_id") or "")
    conn = _open_ro(root)
    if conn is None:
        return ""
    try:
        if target_type == "specimen":
            if not _has_table(conn, "specimens"):
                return ""
            row = conn.execute(
                "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
                (target_id,),
            ).fetchone()
            return str(row["owner_user_id"] or "") if row is not None else ""
        if target_type == "isolate":
            return _isolate_owner_conn(conn, target_id)
        if target_type == "lab":
            if not _has_table(conn, "lab_results"):
                return ""
            row = conn.execute(
                "SELECT subject_type, subject_id, strain_id FROM lab_results WHERE id = ?",
                (target_id,),
            ).fetchone()
            if row is None:
                return ""
            subject_type = str(row["subject_type"] or "isolate")
            subject_id = str(row["subject_id"] or row["strain_id"] or "")
            if subject_type == "specimen":
                if not _has_table(conn, "specimens"):
                    return ""
                specimen = conn.execute(
                    "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
                    (subject_id,),
                ).fetchone()
                return (
                    str(specimen["owner_user_id"] or "") if specimen is not None else ""
                )
            return _isolate_owner_conn(conn, subject_id)
        return ""
    finally:
        conn.close()


def _library_version(root: Path, target_id: str) -> str:
    from bacmap.store.catalog import library_exists, library_links

    if not library_exists(root, target_id):
        return ABSENT
    conn = _open_ro(root)
    library_row: dict[str, Any] | None = None
    if conn is not None:
        try:
            if _has_table(conn, "library_metadata"):
                row = conn.execute(
                    "SELECT * FROM library_metadata WHERE library_id = ?",
                    (target_id,),
                ).fetchone()
                if row is not None:
                    library_row = dict(row)
        finally:
            conn.close()
    return _hash({"row": library_row, "links": library_links(root, target_id)})


def _specimen_version(
    conn: sqlite3.Connection, root: Path, target_id: str
) -> str:
    if not _has_table(conn, "specimens"):
        return ABSENT
    specimen_row = conn.execute(
        "SELECT * FROM specimens WHERE specimen_id = ?", (target_id,)
    ).fetchone()
    if specimen_row is None:
        return ABSENT
    metadata_row: dict[str, Any] | None = None
    if _has_table(conn, "specimen_metadata"):
        meta = conn.execute(
            "SELECT * FROM specimen_metadata WHERE specimen_id = ?",
            (target_id,),
        ).fetchone()
        if meta is not None:
            metadata_row = dict(meta)
    isolate_rows: list[dict[str, Any]] = []
    if _has_table(conn, "isolates"):
        isolate_rows = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM isolates WHERE specimen_id = ? ORDER BY isolate_id",
                (target_id,),
            ).fetchall()
        ]
    from bacmap.store.catalog import cached_libraries

    library_rows = [
        dict(row)
        for row in cached_libraries(root)
        if str(row.get("specimen") or "") == target_id
    ]
    library_rows.sort(key=lambda item: str(item.get("sample") or ""))
    return _hash(
        {
            "row": dict(specimen_row),
            "metadata": metadata_row,
            "isolates": isolate_rows,
            "libraries": library_rows,
        }
    )


def _table_version(
    conn: sqlite3.Connection, table: str, id_column: str, target_id: str
) -> str:
    if not _has_table(conn, table):
        return ABSENT
    row = conn.execute(
        f'SELECT * FROM "{table}" WHERE "{id_column}" = ?',  # noqa: S608 — 表/列名来自本模块常量
        (target_id,),
    ).fetchone()
    return ABSENT if row is None else _hash(dict(row))


def target_version(home: Path | str, target_type: str, target_id: str) -> str:
    root = Path(home)
    if target_type == "library":
        return _library_version(root, target_id)
    conn = _open_ro(root)
    if conn is None:
        return ABSENT
    try:
        if target_type == "specimen":
            return _specimen_version(conn, root, target_id)
        if target_type == "isolate":
            return _table_version(conn, "strain_metadata", "strain_id", target_id)
        if target_type == "lab":
            return _table_version(conn, "lab_results", "id", target_id)
        return ABSENT
    finally:
        conn.close()
