"""Isolate 注册表（v1.8.2，I3）：菌株实体与传代谱系。

一株菌可多次测序（不同平台/批次/传代）。`isolates` 只承载**生物学实体**：
- `isolate_id`：稳定主键（dataset 通过 samples.tsv 的 isolate 列指向它）；
- `lineage_id`：同一谱系（传代实验的祖先株）；
- `passage`：代数（从 `EVO-001-P037` 这类命名自动解析，也可显式指定）。

数据集与结果仍按 dataset/run 存储：结果永不因"同一株"而混在一起。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import connect_sqlite
from bacmap.store.schema import ensure_data_schema

_PASSAGE_RE = re.compile(r"^(?P<lineage>.+)-P(?P<passage>\d{1,4})$", re.IGNORECASE)

ISOLATES_DDL = """
CREATE TABLE IF NOT EXISTS isolates (
    isolate_id  TEXT PRIMARY KEY,
    lineage_id  TEXT,
    passage     INTEGER,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
)
"""


def parse_isolate_identity(isolate_id: str) -> tuple[str | None, int | None, str | None]:
    """`EVO-001-P037` → ("EVO-001", 37, "EVO-001")；普通株 → (None, None, None)。"""
    m = _PASSAGE_RE.match(isolate_id)
    if m is None:
        return None, None, None
    lineage = m.group("lineage")
    return lineage, int(m.group("passage")), lineage


class IsolateService:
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

    def __enter__(self) -> IsolateService:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _home(self) -> Path:
        return (
            self.db_path.parent.parent
            if self.db_path.parent.name == "data"
            else self.db_path.parent
        )

    def _tsv_isolate_specimens(self) -> dict[str, tuple[str, ...]]:
        from bacmap.store.catalog import identity_index

        index = identity_index(self._home())
        if not index:
            return {}
        by_iso: dict[str, set[str]] = {}
        for info in index.values():
            iso = str(info.get("isolate_id") or "")
            spec = str(info.get("specimen_id") or "")
            if iso and spec:
                by_iso.setdefault(iso, set()).add(spec)
        return {iso: tuple(sorted(specs)) for iso, specs in by_iso.items()}

    def _specimen_owners_map(self, specimen_ids: set[str]) -> dict[str, str]:
        if not specimen_ids:
            return {}
        ordered = sorted(specimen_ids)
        owners: dict[str, str] = {}
        for start in range(0, len(ordered), 500):
            chunk = ordered[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT specimen_id, owner_user_id FROM specimens WHERE specimen_id IN ({marks})",  # noqa: S608 — IN 占位符数量由列表长度决定，值参数化
                tuple(chunk),
            ).fetchall()
            for row in rows:
                owner = str(row["owner_user_id"] or "")
                if owner:
                    owners[str(row["specimen_id"])] = owner
        return owners

    @staticmethod
    def _effective_owner_matches(
        row: sqlite3.Row,
        owner_user_id: str,
        tsv_specs_by_iso: dict[str, tuple[str, ...]],
        tsv_spec_owners: dict[str, str],
    ) -> bool:
        if not owner_user_id:
            return False
        iso_id = str(row["isolate_id"])
        db_spec = str(row["specimen_id"] or "")
        tsv_specs = tsv_specs_by_iso.get(iso_id, ())
        if len(tsv_specs) > 1:
            return False
        tsv_spec = tsv_specs[0] if tsv_specs else ""
        if tsv_spec and db_spec and tsv_spec != db_spec:
            return False
        db_spec_owner = str(row["_db_spec_owner"] or "") if db_spec else ""
        tsv_spec_owner = tsv_spec_owners.get(tsv_spec, "") if tsv_spec else ""
        effective_owner = (
            db_spec_owner or tsv_spec_owner or str(row["owner_user_id"] or "")
        )
        return bool(effective_owner) and effective_owner == owner_user_id

    def ensure(
        self,
        isolate_id: str,
        *,
        lineage_id: str | None = None,
        passage: int | None = None,
        specimen_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> None:
        """登记 isolate；已存在时保持不变（幂等，仅插入，不重写既有行）。

        ``specimen_id``（v1.10.27）只在新登记时把菌株挂到样本；为空表示外部
        尚未提供样本信息（后续可用 ``bacmap specimen import`` 补录）。给已有
        菌株补挂/更换样本必须走显式 ``set_specimen``（由调用方做授权检查），
        避免普通“创建菌株”路径静默改写他人菌株的样本归属。
        """
        auto_lineage, auto_passage, _ = parse_isolate_identity(isolate_id)
        now = datetime.now(UTC).isoformat()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self.get(isolate_id)
            if existing is not None:
                if specimen_id and owner_user_id:
                    existing_owner = str(existing.get("owner_user_id") or "")
                    existing_specimen = str(existing.get("specimen_id") or "")
                    if existing_specimen:
                        parent_row = self._conn.execute(
                            "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
                            (existing_specimen,),
                        ).fetchone()
                        if parent_row is not None and str(parent_row[0] or ""):
                            existing_owner = str(parent_row[0])
                    if existing_owner and existing_owner != str(owner_user_id):
                        raise ValueError(
                            f"isolate {isolate_id!r} belongs to another user; "
                            "cannot link it to a specimen"
                        )
                self._conn.execute("COMMIT")
                return
            if specimen_id and owner_user_id:
                parent = self._conn.execute(
                    "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
                    (specimen_id,),
                ).fetchone()
                if (
                    parent is not None
                    and str(parent[0] or "")
                    and str(parent[0]) != str(owner_user_id)
                ):
                    raise ValueError(
                        f"specimen {specimen_id!r} belongs to another user; "
                        "cannot create isolate under it"
                    )
                sibling = self._conn.execute(
                    "SELECT 1 FROM isolates WHERE specimen_id = ?"
                    " AND owner_user_id IS NOT NULL AND owner_user_id != ''"
                    " AND owner_user_id != ? LIMIT 1",
                    (specimen_id, str(owner_user_id)),
                ).fetchone()
                if sibling is not None:
                    raise ValueError(
                        f"specimen {specimen_id!r} has isolate(s) belonging to another user; "
                        "cannot create isolate under it"
                    )
            self._conn.execute(
                "INSERT OR IGNORE INTO isolates"
                " (isolate_id, lineage_id, passage, specimen_id, created_at, updated_at,"
                "  owner_user_id)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    isolate_id,
                    lineage_id if lineage_id is not None else auto_lineage,
                    passage if passage is not None else auto_passage,
                    specimen_id or None,
                    now,
                    now,
                    owner_user_id or None,
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def set_specimen(self, isolate_id: str, specimen_id: str) -> bool:
        """显式设置菌株所属样本；返回是否命中该菌株。

        与样本删除同一写锁下复核目标存在性：并发删除样本后不得把菌株重新
        指向已删除的 specimen_id（历史遗留的悬空重绑链仍允许迁移修复）。
        """
        now = datetime.now(UTC).isoformat()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT specimen_id FROM isolates WHERE isolate_id = ?", (isolate_id,)
            ).fetchone()
            if row is None:
                self._conn.execute("ROLLBACK")
                return False
            target = self._conn.execute(
                "SELECT 1 FROM specimens WHERE specimen_id = ?", (specimen_id,)
            ).fetchone()
            if target is None:
                current = str(row[0] or "")
                legacy_dangling = False
                if current and current != specimen_id:
                    old = self._conn.execute(
                        "SELECT 1 FROM specimens WHERE specimen_id = ?", (current,)
                    ).fetchone()
                    legacy_dangling = old is None
                if not legacy_dangling:
                    self._conn.execute("ROLLBACK")
                    return False
            cur = self._conn.execute(
                "UPDATE isolates SET specimen_id = ?, updated_at = ? WHERE isolate_id = ?",
                (specimen_id, now, isolate_id),
            )
            self._conn.execute("COMMIT")
            return cur.rowcount > 0
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def set_owner(self, isolate_id: str, owner_user_id: str | None) -> bool:
        """显式改菌株归属；返回是否命中该菌株。"""
        cur = self._conn.execute(
            "UPDATE isolates SET owner_user_id = ?, updated_at = ? WHERE isolate_id = ?",
            (owner_user_id or None, datetime.now(UTC).isoformat(), isolate_id),
        )
        return cur.rowcount > 0

    def get(self, isolate_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM isolates WHERE isolate_id = ?", (isolate_id,)
        ).fetchone()
        return dict(row) if row else None

    def list(
        self,
        limit: int = 500,
        offset: int = 0,
        *,
        query: str = "",
        owner_user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        capped = max(1, limit)
        start = max(0, offset)
        if owner_user_id is not None:
            if not owner_user_id:
                return []
            tsv_specs_by_iso = self._tsv_isolate_specimens()
            if tsv_specs_by_iso:
                where, params = _isolate_filters(query, None)
                started_tx = not self._conn.in_transaction
                if started_tx:
                    self._conn.execute("BEGIN")
                try:
                    spec_ids = {
                        specs[0]
                        for specs in tsv_specs_by_iso.values()
                        if len(specs) == 1
                    }
                    tsv_spec_owners = self._specimen_owners_map(spec_ids)
                    rows = self._conn.execute(
                        "SELECT i.*, s.owner_user_id AS _db_spec_owner"  # noqa: S608 — where 片段仅由本模块常量拼装，值参数化
                        " FROM isolates i LEFT JOIN specimens s"
                        f" ON s.specimen_id = i.specimen_id{where}"
                        " ORDER BY i.isolate_id",
                        params,
                    ).fetchall()
                finally:
                    if started_tx and self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                matched: list[dict[str, Any]] = []
                skipped = 0
                for r in rows:
                    if not self._effective_owner_matches(
                        r, owner_user_id, tsv_specs_by_iso, tsv_spec_owners
                    ):
                        continue
                    if skipped < start:
                        skipped += 1
                        continue
                    item = dict(r)
                    item.pop("_db_spec_owner", None)
                    matched.append(item)
                    if len(matched) >= capped:
                        break
                return matched
        where, params = _isolate_filters(query, owner_user_id)
        rows = self._conn.execute(
            f"SELECT i.* FROM isolates i LEFT JOIN specimens s"  # noqa: S608 — where 片段仅由本模块常量拼装，值参数化
            f" ON s.specimen_id = i.specimen_id{where} ORDER BY i.isolate_id LIMIT ? OFFSET ?",
            (*params, capped, start),
        ).fetchall()
        return [dict(r) for r in rows]

    def delete(self, isolate_id: str, *, force: bool = False) -> bool:
        """删除 isolates 行（仅空菌株；关联检查在 workflow/samples_registry）。

        默认 ``force=False`` 时在同一事务内拒绝删除仍有关联元数据或菌株化验结果的菌株；
        同时清掉 ``library_metadata.isolate_id`` 悬空链接，避免只存在于 library_metadata
        的引用在菌株删除后变成孤儿。
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            exists = self._conn.execute(
                "SELECT 1 FROM isolates WHERE isolate_id = ?", (isolate_id,)
            ).fetchone()
            if exists is None:
                self._conn.execute("ROLLBACK")
                return False
            if not force:
                n_meta = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM strain_metadata WHERE strain_id = ?",
                        (isolate_id,),
                    ).fetchone()[0]
                )
                n_lab = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM lab_results"
                        " WHERE COALESCE(subject_type, 'isolate') = 'isolate'"
                        " AND (subject_id = ? OR strain_id = ?)",
                        (isolate_id, isolate_id),
                    ).fetchone()[0]
                )
                if n_meta or n_lab:
                    details = []
                    if n_meta:
                        details.append(f"metadata={n_meta}")
                    if n_lab:
                        details.append(f"lab_results={n_lab}")
                    raise ValueError(
                        f"isolate {isolate_id!r} has linked data ({', '.join(details)}); "
                        "remove or archive those records first"
                    )
            self._conn.execute(
                "UPDATE library_metadata SET isolate_id = NULL WHERE isolate_id = ?",
                (isolate_id,),
            )
            cur = self._conn.execute(
                "DELETE FROM isolates WHERE isolate_id = ?", (isolate_id,)
            )
            if cur.rowcount <= 0:
                raise RuntimeError(f"isolate {isolate_id!r} vanished during delete")
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        return True

    def count(
        self, *, query: str = "", owner_user_id: str | None = None
    ) -> int:
        if owner_user_id is not None:
            if not owner_user_id:
                return 0
            tsv_specs_by_iso = self._tsv_isolate_specimens()
            if tsv_specs_by_iso:
                where, params = _isolate_filters(query, None)
                started_tx = not self._conn.in_transaction
                if started_tx:
                    self._conn.execute("BEGIN")
                try:
                    spec_ids = {
                        specs[0]
                        for specs in tsv_specs_by_iso.values()
                        if len(specs) == 1
                    }
                    tsv_spec_owners = self._specimen_owners_map(spec_ids)
                    rows = self._conn.execute(
                        "SELECT i.isolate_id, i.specimen_id, i.owner_user_id,"  # noqa: S608 — 同上
                        " s.owner_user_id AS _db_spec_owner"
                        " FROM isolates i LEFT JOIN specimens s"
                        f" ON s.specimen_id = i.specimen_id{where}",
                        params,
                    ).fetchall()
                finally:
                    if started_tx and self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                return sum(
                    1
                    for r in rows
                    if self._effective_owner_matches(
                        r, owner_user_id, tsv_specs_by_iso, tsv_spec_owners
                    )
                )
        where, params = _isolate_filters(query, owner_user_id)
        row = self._conn.execute(
            f"SELECT COUNT(*) FROM isolates i LEFT JOIN specimens s"  # noqa: S608 — 同上
            f" ON s.specimen_id = i.specimen_id{where}", params
        ).fetchone()
        return int(row[0]) if row else 0


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _isolate_filters(
    query: str, owner_user_id: str | None
) -> tuple[str, tuple[Any, ...]]:
    clauses: list[str] = []
    params: list[Any] = []
    if owner_user_id is not None:
        clauses.append(
            "COALESCE(NULLIF(s.owner_user_id, ''), NULLIF(i.owner_user_id, '')) = ?"
        )
        params.append(owner_user_id)
    q = query.strip().lower()
    if q:
        like = f"%{_escape_like(q)}%"
        clauses.append(
            "(LOWER(i.isolate_id) LIKE ? ESCAPE '\\'"
            " OR LOWER(COALESCE(i.lineage_id,'')) LIKE ? ESCAPE '\\'"
            " OR LOWER(COALESCE(i.specimen_id,'')) LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like])
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", tuple(params)
