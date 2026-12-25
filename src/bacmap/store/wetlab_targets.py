"""湿实验提案的目标版本/归属读取（v1.10.56，P4）。

只返回哈希/归属，不把 D4 原始值写入提案表；版本用于审核时检测目标是否在
提案提交后被别人修改。``target_type`` 取值：specimen / isolate / library / lab。

版本覆盖实体行本身（存在性、owner、link 字段）与附属元数据行，而不是只看
附属表：目标删除后版本变为 ABSENT，owner 转移/链接变化必然改变版本（审批
执行期复核见 Web 路由；store 只提供无副作用的只读判定）。

所有数据库读取都走只读连接且不执行迁移/建表（上传/审核时可能按行调用数千
次，不能每行构造 store service 跑 schema 校验）；samples.tsv 走 catalog 的
单次快照索引，避免逐目标重扫。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import connect_sqlite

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
    return connect_sqlite(
        db,
        timeout=10.0,
        wal=False,
        foreign_keys=False,
        read_only=True,
    )


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _fetch_dict(
    conn: sqlite3.Connection, table: str, id_column: str, target_id: str
) -> dict[str, Any] | None:
    if not _has_table(conn, table):
        return None
    row = conn.execute(
        f'SELECT * FROM "{table}" WHERE "{id_column}" = ?',  # noqa: S608 — 表/列名来自本模块常量
        (target_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def target_exists(home: Path | str, target_type: str, target_id: str) -> bool:
    root = Path(home)
    if target_type == "library":
        from bacmap.store.catalog import library_exists

        return library_exists(root, target_id)
    conn = _open_ro(root)
    if conn is None:
        return False
    try:
        table, id_column = {
            "specimen": ("specimens", "specimen_id"),
            "isolate": ("isolates", "isolate_id"),
            "lab": ("lab_results", "id"),
        }.get(target_type, ("", ""))
        if not table or not _has_table(conn, table):
            return False
        row = conn.execute(
            f'SELECT 1 FROM "{table}" WHERE "{id_column}" = ?',  # noqa: S608 — 常量表/列名
            (target_id,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def target_owner(home: Path | str, target_type: str, target_id: str) -> str:
    root = Path(home)
    if target_type == "library":
        from bacmap.store.catalog import library_identity

        return str(library_identity(root, target_id).get("owner_user_id") or "")
    if target_type == "isolate":
        from bacmap.store.catalog import owner_for_isolate

        return str(owner_for_isolate(root, target_id) or "")
    conn = _open_ro(root)
    if conn is None:
        return ""
    if target_type == "specimen":
        try:
            row = _fetch_dict(conn, "specimens", "specimen_id", target_id)
            return str(row.get("owner_user_id") or "") if row else ""
        finally:
            conn.close()
    if target_type != "lab":
        conn.close()
        return ""
    isolate_subject = ""
    try:
        lab = _fetch_dict(conn, "lab_results", "id", target_id)
        if lab is None:
            return ""
        subject_type = str(lab.get("subject_type") or "isolate")
        subject_id = str(lab.get("subject_id") or lab.get("strain_id") or "")
        if subject_type == "specimen":
            specimen = _fetch_dict(conn, "specimens", "specimen_id", subject_id)
            return str(specimen.get("owner_user_id") or "") if specimen else ""
        isolate_subject = subject_id
    finally:
        conn.close()
    # isolate subject 走统一 resolver（含 TSV/DB 冲突检测）。
    from bacmap.store.catalog import owner_for_isolate

    return str(owner_for_isolate(root, isolate_subject) or "")


def _library_version(root: Path, target_id: str) -> str:
    from bacmap.store.catalog import IdentityConflictError, library_exists, library_links

    if not library_exists(root, target_id):
        return ABSENT
    links = library_links(root, target_id)
    conn = _open_ro(root)
    library_row: dict[str, Any] | None = None
    isolate_row: dict[str, Any] | None = None
    specimen_row: dict[str, Any] | None = None
    if conn is not None:
        try:
            library_row = _fetch_dict(conn, "library_metadata", "library_id", target_id)
            if links["isolate_id"]:
                isolate_row = _fetch_dict(
                    conn, "isolates", "isolate_id", links["isolate_id"]
                )
            db_specimen = (
                str(isolate_row.get("specimen_id") or "") if isolate_row else ""
            )
            if (
                links["specimen_id"]
                and db_specimen
                and links["specimen_id"] != db_specimen
            ):
                raise IdentityConflictError(
                    f"conflicting specimen link for library {target_id!r}: "
                    f"samples.tsv={links['specimen_id']!r}, isolates={db_specimen!r}"
                )
            effective_specimen = links["specimen_id"] or db_specimen
            if effective_specimen:
                specimen_row = _fetch_dict(
                    conn, "specimens", "specimen_id", effective_specimen
                )
        finally:
            conn.close()
    return _hash(
        {
            "row": library_row,
            "links": links,
            "isolate": isolate_row,
            "specimen": specimen_row,
        }
    )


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
    from bacmap.store.catalog import libraries_for_specimen

    library_rows = libraries_for_specimen(root, target_id)
    return _hash(
        {
            "row": dict(specimen_row),
            "metadata": metadata_row,
            "isolates": isolate_rows,
            "libraries": library_rows,
        }
    )


def _resolve_isolate_specimen(
    root: Path, isolate_id: str, isolate_row: dict[str, Any] | None
) -> str:
    from bacmap.store.catalog import IdentityConflictError, isolate_tsv_specimen

    db_specimen = str(isolate_row.get("specimen_id") or "") if isolate_row else ""
    tsv_specimen = isolate_tsv_specimen(root, isolate_id)
    if tsv_specimen and db_specimen and tsv_specimen != db_specimen:
        raise IdentityConflictError(
            f"conflicting specimen link for isolate {isolate_id!r}: "
            f"samples.tsv={tsv_specimen!r}, isolates={db_specimen!r}"
        )
    return tsv_specimen or db_specimen


def _isolate_version(conn: sqlite3.Connection, root: Path, target_id: str) -> str:
    isolate_row = _fetch_dict(conn, "isolates", "isolate_id", target_id)
    if isolate_row is None:
        return ABSENT
    metadata_row = _fetch_dict(conn, "strain_metadata", "strain_id", target_id)
    specimen_id = _resolve_isolate_specimen(root, target_id, isolate_row)
    specimen_row = (
        _fetch_dict(conn, "specimens", "specimen_id", specimen_id)
        if specimen_id
        else None
    )
    return _hash(
        {
            "isolate": isolate_row,
            "metadata": metadata_row,
            "specimen_id": specimen_id,
            "specimen": specimen_row,
        }
    )


def _lab_version(conn: sqlite3.Connection, root: Path, target_id: str) -> str:
    lab_row = _fetch_dict(conn, "lab_results", "id", target_id)
    if lab_row is None:
        return ABSENT
    subject_type = str(lab_row.get("subject_type") or "isolate")
    subject_id = str(lab_row.get("subject_id") or lab_row.get("strain_id") or "")
    subject_state: dict[str, Any]
    if subject_type == "specimen":
        subject_state = {
            "specimen": _fetch_dict(conn, "specimens", "specimen_id", subject_id),
            "metadata": _fetch_dict(
                conn, "specimen_metadata", "specimen_id", subject_id
            ),
        }
    else:
        isolate_row = _fetch_dict(conn, "isolates", "isolate_id", subject_id)
        specimen_id = _resolve_isolate_specimen(root, subject_id, isolate_row)
        subject_state = {
            "isolate": isolate_row,
            "metadata": _fetch_dict(
                conn, "strain_metadata", "strain_id", subject_id
            ),
            "specimen_id": specimen_id,
            "specimen": (
                _fetch_dict(conn, "specimens", "specimen_id", specimen_id)
                if specimen_id
                else None
            ),
        }
    return _hash({"row": lab_row, "subject": subject_state})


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
            return _isolate_version(conn, root, target_id)
        if target_type == "lab":
            return _lab_version(conn, root, target_id)
        return ABSENT
    finally:
        conn.close()


def assign_member_targets(
    home: Path | str,
    isolates: Sequence[str],
    datasets: Sequence[str],
) -> list[dict[str, Any]]:
    """Return deterministic CAS descriptors for SpecimenAssign isolates & libraries."""
    members: list[dict[str, Any]] = []
    for target_type, ids in (("isolate", isolates), ("library", datasets)):
        for tid in sorted({str(item).strip() for item in ids if str(item).strip()}):
            exists = target_exists(home, target_type, tid)
            members.append(
                {
                    "target_type": target_type,
                    "target_id": tid,
                    "exists": exists,
                    "owner": target_owner(home, target_type, tid) if exists else "",
                    "version": target_version(home, target_type, tid) if exists else ABSENT,
                }
            )
    return members


def assign_target_version(
    home: Path | str,
    specimen_id: str,
    isolates: Sequence[str],
    datasets: Sequence[str],
) -> str:
    """Composite version covering both the target specimen and every assigned member."""
    return _hash(
        {
            "specimen": target_version(home, "specimen", specimen_id),
            "members": assign_member_targets(home, isolates, datasets),
        }
    )
