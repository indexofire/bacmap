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
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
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


@contextmanager
def _ro_snapshot(root: Path) -> Iterator[sqlite3.Connection | None]:
    conn = _open_ro(root)
    if conn is None:
        yield None
        return
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def _existing_tables(conn: sqlite3.Connection) -> frozenset[str]:
    return frozenset(
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    )


def _has_table(
    conn: sqlite3.Connection,
    table: str,
    *,
    tables: frozenset[str] | None = None,
) -> bool:
    if tables is not None:
        return table in tables
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _fetch_dict(
    conn: sqlite3.Connection,
    table: str,
    id_column: str,
    target_id: str,
    *,
    tables: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    if not _has_table(conn, table, tables=tables):
        return None
    row = conn.execute(
        f'SELECT * FROM "{table}" WHERE "{id_column}" = ?',  # noqa: S608 — 表/列名来自本模块常量
        (target_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _fetch_rows_by_ids(
    conn: sqlite3.Connection,
    tables: frozenset[str],
    table: str,
    id_column: str,
    ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    if table not in tables or not ids:
        return {}
    unique_ids = list(dict.fromkeys(str(item) for item in ids if item))
    rows_out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(unique_ids), 500):
        chunk = unique_ids[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f'SELECT * FROM "{table}" WHERE "{id_column}" IN ({marks})',  # noqa: S608 — 表/列名来自本模块常量，值参数化
            tuple(chunk),
        ).fetchall()
        for row in rows:
            rows_out[str(row[id_column])] = dict(row)
    return rows_out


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
    if target_type not in {"specimen", "lab"}:
        return ""
    with _ro_snapshot(root) as conn:
        if conn is None:
            return ""
        tables = _existing_tables(conn)
        if target_type == "specimen":
            row = _fetch_dict(conn, "specimens", "specimen_id", target_id, tables=tables)
            return str(row.get("owner_user_id") or "") if row else ""
        lab = _fetch_dict(conn, "lab_results", "id", target_id, tables=tables)
        if lab is None:
            return ""
        subject_type = str(lab.get("subject_type") or "isolate")
        subject_id = str(lab.get("subject_id") or lab.get("strain_id") or "")
        if subject_type == "specimen":
            specimen = _fetch_dict(
                conn, "specimens", "specimen_id", subject_id, tables=tables
            )
            return str(specimen.get("owner_user_id") or "") if specimen else ""
        isolate_row = _fetch_dict(
            conn, "isolates", "isolate_id", subject_id, tables=tables
        )
        effective_specimen = _resolve_isolate_specimen(root, subject_id, isolate_row)
        specimen_owner = ""
        if effective_specimen:
            specimen = _fetch_dict(
                conn, "specimens", "specimen_id", effective_specimen, tables=tables
            )
            if specimen is not None:
                specimen_owner = str(specimen.get("owner_user_id") or "")
        isolate_owner = (
            str(isolate_row.get("owner_user_id") or "")
            if isolate_row is not None
            else ""
        )
        return specimen_owner or isolate_owner or ""


def _resolve_library_specimen(
    root: Path,
    library_id: str,
    links: dict[str, str],
    isolate_row: dict[str, Any] | None,
) -> str:
    from bacmap.store.catalog import IdentityConflictError, isolate_tsv_specimen

    link_isolate = links["isolate_id"]
    link_specimen = links["specimen_id"]
    tsv_specimen = isolate_tsv_specimen(root, link_isolate) if link_isolate else ""
    if link_specimen and tsv_specimen and link_specimen != tsv_specimen:
        raise IdentityConflictError(
            f"conflicting specimen link for isolate {link_isolate!r}: "
            f"library={link_specimen!r}, samples.tsv={tsv_specimen!r}"
        )
    db_specimen = str(isolate_row.get("specimen_id") or "") if isolate_row else ""
    tsv_effective = link_specimen or tsv_specimen
    if tsv_effective and db_specimen and tsv_effective != db_specimen:
        raise IdentityConflictError(
            f"conflicting specimen link for library {library_id!r}: "
            f"samples.tsv={tsv_effective!r}, isolates={db_specimen!r}"
        )
    return tsv_effective or db_specimen


def _hash_library_state(
    library_row: dict[str, Any] | None,
    links: dict[str, str],
    isolate_row: dict[str, Any] | None,
    specimen_id: str,
    specimen_row: dict[str, Any] | None,
) -> str:
    return _hash(
        {
            "row": library_row,
            "links": links,
            "isolate": isolate_row,
            "specimen_id": specimen_id,
            "specimen": specimen_row,
        }
    )


def _hash_isolate_state(
    isolate_row: dict[str, Any],
    metadata_row: dict[str, Any] | None,
    specimen_id: str,
    specimen_row: dict[str, Any] | None,
) -> str:
    return _hash(
        {
            "isolate": isolate_row,
            "metadata": metadata_row,
            "specimen_id": specimen_id,
            "specimen": specimen_row,
        }
    )


def _library_version(root: Path, target_id: str) -> str:
    from bacmap.store.catalog import library_exists, library_links

    if not library_exists(root, target_id):
        return ABSENT
    links = library_links(root, target_id)
    library_row: dict[str, Any] | None = None
    isolate_row: dict[str, Any] | None = None
    specimen_row: dict[str, Any] | None = None
    effective_specimen = ""
    with _ro_snapshot(root) as conn:
        if conn is not None:
            tables = _existing_tables(conn)
            library_row = _fetch_dict(
                conn, "library_metadata", "library_id", target_id, tables=tables
            )
            if links["isolate_id"]:
                isolate_row = _fetch_dict(
                    conn,
                    "isolates",
                    "isolate_id",
                    links["isolate_id"],
                    tables=tables,
                )
            effective_specimen = _resolve_library_specimen(
                root, target_id, links, isolate_row
            )
            if effective_specimen:
                specimen_row = _fetch_dict(
                    conn,
                    "specimens",
                    "specimen_id",
                    effective_specimen,
                    tables=tables,
                )
        else:
            effective_specimen = _resolve_library_specimen(
                root, target_id, links, None
            )
    return _hash_library_state(
        library_row, links, isolate_row, effective_specimen, specimen_row
    )


def _specimen_version(
    conn: sqlite3.Connection,
    root: Path,
    target_id: str,
    *,
    tables: frozenset[str] | None = None,
) -> str:
    active_tables = tables if tables is not None else _existing_tables(conn)
    if "specimens" not in active_tables:
        return ABSENT
    specimen_row = conn.execute(
        "SELECT * FROM specimens WHERE specimen_id = ?", (target_id,)
    ).fetchone()
    if specimen_row is None:
        return ABSENT
    metadata_row = _fetch_dict(
        conn, "specimen_metadata", "specimen_id", target_id, tables=active_tables
    )
    from bacmap.store.catalog import libraries_for_specimen, specimen_tsv_isolates

    isolates_by_id: dict[str, dict[str, Any]] = {}
    if "isolates" in active_tables:
        for row in conn.execute(
            "SELECT * FROM isolates WHERE specimen_id = ? ORDER BY isolate_id",
            (target_id,),
        ).fetchall():
            isolates_by_id[str(row["isolate_id"])] = dict(row)
        tsv_isolates = [
            iid
            for iid in specimen_tsv_isolates(root, target_id)
            if iid not in isolates_by_id
        ]
        if tsv_isolates:
            isolates_by_id.update(
                _fetch_rows_by_ids(
                    conn, active_tables, "isolates", "isolate_id", tsv_isolates
                )
            )
    isolate_rows = [isolates_by_id[key] for key in sorted(isolates_by_id)]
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


def _isolate_version(
    conn: sqlite3.Connection,
    root: Path,
    target_id: str,
    *,
    tables: frozenset[str] | None = None,
) -> str:
    active_tables = tables if tables is not None else _existing_tables(conn)
    isolate_row = _fetch_dict(
        conn, "isolates", "isolate_id", target_id, tables=active_tables
    )
    if isolate_row is None:
        return ABSENT
    metadata_row = _fetch_dict(
        conn, "strain_metadata", "strain_id", target_id, tables=active_tables
    )
    specimen_id = _resolve_isolate_specimen(root, target_id, isolate_row)
    specimen_row = (
        _fetch_dict(
            conn, "specimens", "specimen_id", specimen_id, tables=active_tables
        )
        if specimen_id
        else None
    )
    return _hash_isolate_state(isolate_row, metadata_row, specimen_id, specimen_row)


def _lab_version(
    conn: sqlite3.Connection,
    root: Path,
    target_id: str,
    *,
    tables: frozenset[str] | None = None,
) -> str:
    active_tables = tables if tables is not None else _existing_tables(conn)
    lab_row = _fetch_dict(
        conn, "lab_results", "id", target_id, tables=active_tables
    )
    if lab_row is None:
        return ABSENT
    subject_type = str(lab_row.get("subject_type") or "isolate")
    subject_id = str(lab_row.get("subject_id") or lab_row.get("strain_id") or "")
    subject_state: dict[str, Any]
    if subject_type == "specimen":
        subject_state = {
            "specimen": _fetch_dict(
                conn, "specimens", "specimen_id", subject_id, tables=active_tables
            ),
            "metadata": _fetch_dict(
                conn,
                "specimen_metadata",
                "specimen_id",
                subject_id,
                tables=active_tables,
            ),
        }
    else:
        isolate_row = _fetch_dict(
            conn, "isolates", "isolate_id", subject_id, tables=active_tables
        )
        specimen_id = _resolve_isolate_specimen(root, subject_id, isolate_row)
        subject_state = {
            "isolate": isolate_row,
            "metadata": _fetch_dict(
                conn,
                "strain_metadata",
                "strain_id",
                subject_id,
                tables=active_tables,
            ),
            "specimen_id": specimen_id,
            "specimen": (
                _fetch_dict(
                    conn,
                    "specimens",
                    "specimen_id",
                    specimen_id,
                    tables=active_tables,
                )
                if specimen_id
                else None
            ),
        }
    return _hash({"row": lab_row, "subject": subject_state})


def target_version(home: Path | str, target_type: str, target_id: str) -> str:
    root = Path(home)
    if target_type == "library":
        return _library_version(root, target_id)
    with _ro_snapshot(root) as conn:
        if conn is None:
            return ABSENT
        tables = _existing_tables(conn)
        if target_type == "specimen":
            return _specimen_version(conn, root, target_id, tables=tables)
        if target_type == "isolate":
            return _isolate_version(conn, root, target_id, tables=tables)
        if target_type == "lab":
            return _lab_version(conn, root, target_id, tables=tables)
        return ABSENT


def _assign_members_with_conn(
    root: Path,
    conn: sqlite3.Connection | None,
    tables: frozenset[str],
    isolates: Sequence[str],
    datasets: Sequence[str],
) -> list[dict[str, Any]]:
    from bacmap.store.catalog import library_exists, library_links

    iso_ids = sorted({str(item).strip() for item in isolates if str(item).strip()})
    lib_ids = sorted({str(item).strip() for item in datasets if str(item).strip()})
    if not iso_ids and not lib_ids:
        return []

    iso_rows = (
        _fetch_rows_by_ids(conn, tables, "isolates", "isolate_id", iso_ids)
        if conn is not None
        else {}
    )
    existing_iso_ids = [iid for iid in iso_ids if iid in iso_rows]
    meta_rows = (
        _fetch_rows_by_ids(
            conn, tables, "strain_metadata", "strain_id", existing_iso_ids
        )
        if conn is not None and existing_iso_ids
        else {}
    )
    iso_specimen_map: dict[str, str] = {}
    needed_specimens: set[str] = set()
    for iid in existing_iso_ids:
        spec_id = _resolve_isolate_specimen(root, iid, iso_rows[iid])
        iso_specimen_map[iid] = spec_id
        if spec_id:
            needed_specimens.add(spec_id)

    lib_exists_map: dict[str, bool] = {}
    lib_links_map: dict[str, dict[str, str]] = {}
    extra_iso_ids: list[str] = []
    existing_lib_ids: list[str] = []
    for lid in lib_ids:
        exists = library_exists(root, lid)
        lib_exists_map[lid] = exists
        if exists:
            existing_lib_ids.append(lid)
            links = library_links(root, lid)
            lib_links_map[lid] = links
            linked_iso = links["isolate_id"]
            if linked_iso and linked_iso not in iso_rows:
                extra_iso_ids.append(linked_iso)

    if conn is not None and extra_iso_ids:
        iso_rows.update(
            _fetch_rows_by_ids(conn, tables, "isolates", "isolate_id", extra_iso_ids)
        )
    lib_meta_rows = (
        _fetch_rows_by_ids(
            conn, tables, "library_metadata", "library_id", existing_lib_ids
        )
        if conn is not None and existing_lib_ids
        else {}
    )
    lib_specimen_map: dict[str, str] = {}
    for lid in existing_lib_ids:
        links = lib_links_map[lid]
        iso_row = iso_rows.get(links["isolate_id"]) if links["isolate_id"] else None
        spec_id = _resolve_library_specimen(root, lid, links, iso_row)
        lib_specimen_map[lid] = spec_id
        if spec_id:
            needed_specimens.add(spec_id)

    spec_rows = (
        _fetch_rows_by_ids(
            conn, tables, "specimens", "specimen_id", sorted(needed_specimens)
        )
        if conn is not None and needed_specimens
        else {}
    )

    members: list[dict[str, Any]] = []
    for iid in iso_ids:
        iso_row = iso_rows.get(iid)
        if iso_row is None:
            members.append(
                {
                    "target_type": "isolate",
                    "target_id": iid,
                    "exists": False,
                    "owner": "",
                    "version": ABSENT,
                }
            )
            continue
        spec_id = iso_specimen_map[iid]
        spec_row = spec_rows.get(spec_id) if spec_id else None
        spec_owner = str(spec_row.get("owner_user_id") or "") if spec_row else ""
        iso_owner = str(iso_row.get("owner_user_id") or "")
        members.append(
            {
                "target_type": "isolate",
                "target_id": iid,
                "exists": True,
                "owner": spec_owner or iso_owner or "",
                "version": _hash_isolate_state(
                    iso_row, meta_rows.get(iid), spec_id, spec_row
                ),
            }
        )

    for lid in lib_ids:
        if not lib_exists_map[lid]:
            members.append(
                {
                    "target_type": "library",
                    "target_id": lid,
                    "exists": False,
                    "owner": "",
                    "version": ABSENT,
                }
            )
            continue
        links = lib_links_map[lid]
        iso_row = iso_rows.get(links["isolate_id"]) if links["isolate_id"] else None
        spec_id = lib_specimen_map[lid]
        spec_row = spec_rows.get(spec_id) if spec_id else None
        spec_owner = str(spec_row.get("owner_user_id") or "") if spec_row else ""
        iso_owner = str(iso_row.get("owner_user_id") or "") if iso_row else ""
        members.append(
            {
                "target_type": "library",
                "target_id": lid,
                "exists": True,
                "owner": spec_owner or iso_owner or "",
                "version": _hash_library_state(
                    lib_meta_rows.get(lid), links, iso_row, spec_id, spec_row
                ),
            }
        )
    return members


def assign_member_targets(
    home: Path | str,
    isolates: Sequence[str],
    datasets: Sequence[str],
) -> list[dict[str, Any]]:
    """Return deterministic CAS descriptors for SpecimenAssign isolates & libraries."""
    root = Path(home)
    with _ro_snapshot(root) as conn:
        if conn is None:
            return _assign_members_with_conn(root, None, frozenset(), isolates, datasets)
        tables = _existing_tables(conn)
        return _assign_members_with_conn(root, conn, tables, isolates, datasets)


def assign_target_version(
    home: Path | str,
    specimen_id: str,
    isolates: Sequence[str],
    datasets: Sequence[str],
) -> str:
    """Composite version covering both the target specimen and every assigned member."""
    root = Path(home)
    with _ro_snapshot(root) as conn:
        if conn is None:
            return _hash(
                {
                    "specimen": ABSENT,
                    "members": _assign_members_with_conn(
                        root, None, frozenset(), isolates, datasets
                    ),
                }
            )
        tables = _existing_tables(conn)
        specimen_ver = _specimen_version(conn, root, specimen_id, tables=tables)
        members = _assign_members_with_conn(root, conn, tables, isolates, datasets)
        return _hash({"specimen": specimen_ver, "members": members})
