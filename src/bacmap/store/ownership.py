"""湿实验数据归属（v1.10.56，P4）。

审核通过或受控写入时，把**无主**的 specimen/isolate 归属到提交人；已有 owner
永不覆盖。library/lab 没有独立 owner 列，按 specimen > isolate 的身份链归属。

原子性（v1.10.92 audit）：所有认领在单个 ``BEGIN IMMEDIATE`` 事务内完成存在性、
层级检查与 ``WHERE owner_user_id IS NULL`` 条件更新，并用 rowcount 判定成功：
- 父 specimen 已有 owner 时不得改写其子 isolate 的 owner；父属于他人时整条
  认领失败，library/lab 不会留下半认领状态。
- data DB 提交后把归属同步到 strain_genotype_index；传播失败向上抛出（不伪装
  成"未认领成功"）。再次调用同一归属或 :func:`sync_index_owner` 是幂等的
  同值修复，可恢复索引而不会覆盖已有 owner。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from bacmap.store._sqlite import connect_sqlite

_ClaimResult = tuple[bool, str, str]  # (claimed, sync_specimen_id, sync_isolate_id)


def _propagate_index_owner(
    root: Path, owner: str, *, specimen_id: str = "", isolate_id: str = ""
) -> None:
    """Mirror data-DB ownership into strain_genotype_index when it exists."""
    gom_db = root / "gom.sqlite"
    if not gom_db.is_file():
        return
    from bacmap.store.strain_index import StrainGenotypeIndex

    with StrainGenotypeIndex(gom_db) as index:
        index.set_owner(
            owner,
            specimen_id=specimen_id or None,
            isolate_id=isolate_id or None,
        )


def sync_index_owner(
    home: Path | str,
    owner_user_id: str,
    *,
    specimen_id: str = "",
    isolate_id: str = "",
) -> None:
    """Idempotently re-apply a data-DB ownership decision to the result index."""
    owner = (owner_user_id or "").strip()
    if not owner or (not specimen_id and not isolate_id):
        return
    _propagate_index_owner(
        Path(home), owner, specimen_id=specimen_id, isolate_id=isolate_id
    )


def _connect(root: Path) -> sqlite3.Connection:
    from bacmap.store.schema import ensure_data_schema

    db = root / "data" / "bacmap.sqlite"
    ensure_data_schema(db)
    return connect_sqlite(
        db,
        timeout=30.0,
        wal=True,
        foreign_keys=True,
        isolation_level=None,
        row_factory=True,
    )


def _claim_in_tx(
    root: Path, operation: Callable[[sqlite3.Connection], _ClaimResult]
) -> _ClaimResult:
    conn = _connect(root)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = operation(conn)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _specimen_action(
    root: Path, conn: sqlite3.Connection, specimen_id: str, owner: str
) -> _ClaimResult:
    from bacmap.store.catalog import specimen_tsv_isolates

    row = conn.execute(
        "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
        (specimen_id,),
    ).fetchone()
    if row is None:
        return False, "", ""
    current = str(row[0] or "")
    if current:
        return False, specimen_id if current == owner else "", ""
    # 样本下已有他人的菌株时不得把样本归给自己：owner 优先级是 specimen > isolate。
    conflict = conn.execute(
        "SELECT 1 FROM isolates WHERE specimen_id = ?"
        " AND owner_user_id IS NOT NULL AND owner_user_id != ? LIMIT 1",
        (specimen_id, owner),
    ).fetchone()
    if conflict is not None:
        return False, "", ""
    tsv_isolates = specimen_tsv_isolates(root, specimen_id)
    for start in range(0, len(tsv_isolates), 500):
        chunk = tsv_isolates[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        tsv_conflict = conn.execute(
            f"SELECT 1 FROM isolates WHERE isolate_id IN ({marks})"  # noqa: S608 — IN 占位符数量由列表长度决定，值参数化
            " AND owner_user_id IS NOT NULL AND owner_user_id != ? LIMIT 1",
            (*chunk, owner),
        ).fetchone()
        if tsv_conflict is not None:
            return False, "", ""
    cur = conn.execute(
        "UPDATE specimens SET owner_user_id = ?, updated_at = ?"
        " WHERE specimen_id = ? AND owner_user_id IS NULL",
        (owner, datetime.now(UTC).isoformat(), specimen_id),
    )
    if cur.rowcount <= 0:
        return False, "", ""
    return True, specimen_id, ""


def _isolate_action(
    root: Path, conn: sqlite3.Connection, isolate_id: str, owner: str
) -> _ClaimResult:
    from bacmap.store.catalog import IdentityConflictError, isolate_tsv_specimen

    row = conn.execute(
        "SELECT specimen_id, owner_user_id FROM isolates WHERE isolate_id = ?",
        (isolate_id,),
    ).fetchone()
    if row is None:
        return False, "", ""
    current = str(row["owner_user_id"] or "")
    db_specimen = str(row["specimen_id"] or "")
    tsv_specimen = isolate_tsv_specimen(root, isolate_id)
    if tsv_specimen and db_specimen and tsv_specimen != db_specimen:
        raise IdentityConflictError(
            f"conflicting specimen link for isolate {isolate_id!r}: "
            f"samples.tsv={tsv_specimen!r}, isolates={db_specimen!r}"
        )
    effective_specimen = tsv_specimen or db_specimen
    parent_owner = ""
    if effective_specimen:
        parent = conn.execute(
            "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
            (effective_specimen,),
        ).fetchone()
        if parent is not None:
            parent_owner = str(parent[0] or "")
            if parent_owner and parent_owner != owner:
                # 父样本已归他人：拒绝把子菌株认领或同步为当前 owner。
                return False, "", ""
    if current:
        return False, "", isolate_id if current == owner else ""
    cur = conn.execute(
        "UPDATE isolates SET owner_user_id = ?, updated_at = ?"
        " WHERE isolate_id = ? AND owner_user_id IS NULL",
        (owner, datetime.now(UTC).isoformat(), isolate_id),
    )
    if cur.rowcount <= 0:
        return False, "", ""
    return True, "", isolate_id


def _specimen_children_conflict(
    root: Path, conn: sqlite3.Connection, specimen_id: str, owner: str
) -> bool:
    from bacmap.store.catalog import specimen_tsv_isolates

    row = conn.execute(
        "SELECT 1 FROM isolates WHERE specimen_id = ?"
        " AND owner_user_id IS NOT NULL AND owner_user_id != ? LIMIT 1",
        (specimen_id, owner),
    ).fetchone()
    if row is not None:
        return True
    tsv_isolates = specimen_tsv_isolates(root, specimen_id)
    for start in range(0, len(tsv_isolates), 500):
        chunk = tsv_isolates[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        tsv_row = conn.execute(
            f"SELECT 1 FROM isolates WHERE isolate_id IN ({marks})"  # noqa: S608 — IN 占位符数量由列表长度决定，值参数化
            " AND owner_user_id IS NOT NULL AND owner_user_id != ? LIMIT 1",
            (*chunk, owner),
        ).fetchone()
        if tsv_row is not None:
            return True
    return False


def _claim_library_tx(
    root: Path, conn: sqlite3.Connection, library_id: str, owner: str
) -> _ClaimResult:
    from bacmap.store.catalog import (
        IdentityConflictError,
        isolate_tsv_specimen,
        library_links,
    )

    links = library_links(root, library_id)
    link_isolate = links["isolate_id"]
    link_specimen = links["specimen_id"]
    tsv_specimen = isolate_tsv_specimen(root, link_isolate) if link_isolate else ""
    if link_specimen and tsv_specimen and link_specimen != tsv_specimen:
        raise IdentityConflictError(
            f"conflicting specimen link for isolate {link_isolate!r}: "
            f"library={link_specimen!r}, samples.tsv={tsv_specimen!r}"
        )
    iso_row: sqlite3.Row | None = None
    if link_isolate:
        iso_row = conn.execute(
            "SELECT specimen_id, owner_user_id FROM isolates WHERE isolate_id = ?",
            (link_isolate,),
        ).fetchone()
    iso_specimen = (
        str(iso_row["specimen_id"] or "") if iso_row is not None else ""
    )
    tsv_effective = link_specimen or tsv_specimen
    if tsv_effective and iso_specimen and tsv_effective != iso_specimen:
        raise IdentityConflictError(
            f"conflicting specimen link for library {library_id!r}: "
            f"samples.tsv={tsv_effective!r}, isolates={iso_specimen!r}"
        )
    effective_specimen = tsv_effective or iso_specimen
    spec_row: sqlite3.Row | None = None
    if effective_specimen:
        spec_row = conn.execute(
            "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
            (effective_specimen,),
        ).fetchone()
    spec_owner = str(spec_row[0] or "") if spec_row is not None else ""
    iso_owner = str(iso_row["owner_user_id"] or "") if iso_row is not None else ""
    # 整条 library 认领先做全部冲突检查，任何一层属于他人都不得留下部分写入。
    if spec_owner and spec_owner != owner:
        return False, "", ""
    if iso_owner and iso_owner != owner:
        return False, "", ""
    if spec_row is not None and not spec_owner and _specimen_children_conflict(
        root, conn, effective_specimen, owner
    ):
        return False, "", ""

    iso_claimed = False
    # 父样本已归他人时上方已拒绝；父无主或同主时允许补齐无主子菌株 owner。
    if iso_row is not None and not iso_owner:
        cur = conn.execute(
            "UPDATE isolates SET owner_user_id = ?, updated_at = ?"
            " WHERE isolate_id = ? AND owner_user_id IS NULL",
            (owner, datetime.now(UTC).isoformat(), link_isolate),
        )
        iso_claimed = cur.rowcount > 0

    spec_claimed = False
    if spec_row is not None and not spec_owner:
        cur = conn.execute(
            "UPDATE specimens SET owner_user_id = ?, updated_at = ?"
            " WHERE specimen_id = ? AND owner_user_id IS NULL",
            (owner, datetime.now(UTC).isoformat(), effective_specimen),
        )
        spec_claimed = cur.rowcount > 0

    sync_specimen = (
        effective_specimen
        if spec_row is not None and (spec_claimed or spec_owner == owner)
        else ""
    )
    sync_isolate = (
        link_isolate
        if iso_row is not None and (iso_claimed or iso_owner == owner)
        else ""
    )
    return spec_claimed or iso_claimed, sync_specimen, sync_isolate


def _claim_specimen(root: Path, specimen_id: str, owner: str) -> bool:
    claimed, sync_specimen, _ = _claim_in_tx(
        root, lambda conn: _specimen_action(root, conn, specimen_id, owner)
    )
    if sync_specimen:
        _propagate_index_owner(root, owner, specimen_id=sync_specimen)
    return claimed


def _claim_isolate(root: Path, isolate_id: str, owner: str) -> bool:
    claimed, _, sync_isolate = _claim_in_tx(
        root, lambda conn: _isolate_action(root, conn, isolate_id, owner)
    )
    if sync_isolate:
        _propagate_index_owner(root, owner, isolate_id=sync_isolate)
    return claimed


def _claim_library(root: Path, library_id: str, owner: str) -> bool:
    claimed, sync_specimen, sync_isolate = _claim_in_tx(
        root, lambda conn: _claim_library_tx(root, conn, library_id, owner)
    )
    if sync_specimen or sync_isolate:
        _propagate_index_owner(
            root,
            owner,
            specimen_id=sync_specimen,
            isolate_id=sync_isolate,
        )
    return claimed


def _claim_lab(root: Path, result_id: str, owner: str) -> bool:
    def operation(conn: sqlite3.Connection) -> _ClaimResult:
        row = conn.execute(
            "SELECT subject_type, subject_id, strain_id FROM lab_results WHERE id = ?",
            (result_id,),
        ).fetchone()
        if row is None:
            return False, "", ""
        subject_type = str(row["subject_type"] or "isolate")
        subject_id = str(row["subject_id"] or row["strain_id"] or "")
        if subject_type == "specimen":
            claimed, sync_specimen, _ = _specimen_action(root, conn, subject_id, owner)
            return claimed, sync_specimen, ""
        if subject_type == "isolate":
            claimed, sync_specimen, sync_isolate = _isolate_action(
                root, conn, subject_id, owner
            )
            return claimed, sync_specimen, sync_isolate
        return False, "", ""

    claimed, sync_specimen, sync_isolate = _claim_in_tx(root, operation)
    if sync_specimen or sync_isolate:
        _propagate_index_owner(
            root,
            owner,
            specimen_id=sync_specimen,
            isolate_id=sync_isolate,
        )
    return claimed


def claim_owner(
    home: Path | str, target_type: str, target_id: str, owner_user_id: str
) -> bool:
    """把无主目标归属到 owner；返回是否实际写入。

    已有 owner 永不覆盖；同主重复调用不写业务表但会幂等修复结果索引，因此
    上一次索引传播失败后重试可自愈。
    """
    owner = (owner_user_id or "").strip()
    if not owner or not target_id:
        return False
    root = Path(home)
    if target_type == "specimen":
        return _claim_specimen(root, target_id, owner)
    if target_type == "isolate":
        return _claim_isolate(root, target_id, owner)
    if target_type == "library":
        return _claim_library(root, target_id, owner)
    if target_type == "lab":
        return _claim_lab(root, target_id, owner)
    return False
