"""Owner-sync fingerprinting, read-only snapshot helper, and ownership mixin."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import sqlite_session
from bacmap.store._strain_extract import _chunked

_OWNER_SYNC_LOCK = threading.Lock()
_SYNCED_OWNER_FP: dict[str, tuple[Any, ...]] = {}
_OWNER_SYNC_CACHE_MAX = 64


def _file_stat_sig(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (
        st.st_mtime_ns,
        st.st_ctime_ns,
        st.st_size,
        int(st.st_dev),
        int(st.st_ino),
    )


def _sqlite_file_fingerprint(db_path: Path) -> tuple[Any, ...]:
    """O(1) on-disk mutation fingerprint for a SQLite DB (main header + WAL + SHM)."""
    parts: list[Any] = []
    for suffix, nbytes in (("", 100), ("-wal", 32), ("-shm", 96)):
        p = Path(f"{db_path}{suffix}")
        try:
            st = p.stat()
            with p.open("rb") as fh:
                hdr = fh.read(nbytes)
            parts.append(
                (
                    st.st_mtime_ns,
                    st.st_ctime_ns,
                    st.st_size,
                    int(st.st_dev),
                    int(st.st_ino),
                    hdr,
                )
            )
        except OSError:
            parts.append(None)
    return tuple(parts)


def _owner_sync_fingerprint(
    gom_db: Path, data_db: Path, tsv_path: Path
) -> tuple[Any, ...]:
    return (
        _sqlite_file_fingerprint(gom_db),
        _sqlite_file_fingerprint(data_db),
        _file_stat_sig(tsv_path),
    )


def _store_owner_sync_fp(cache_key: str, fp: tuple[Any, ...]) -> None:
    with _OWNER_SYNC_LOCK:
        if (
            len(_SYNCED_OWNER_FP) >= _OWNER_SYNC_CACHE_MAX
            and cache_key not in _SYNCED_OWNER_FP
        ):
            _SYNCED_OWNER_FP.clear()
        _SYNCED_OWNER_FP[cache_key] = fp


def _isolate_tsv_specimens_from_map(
    identity_map: dict[str, dict[str, str]],
    *,
    target_isolates: set[str] | None = None,
    strict: bool,
) -> dict[str, str]:
    by_iso: dict[str, set[str]] = {}
    for info in identity_map.values():
        iso = str(info.get("isolate_id") or "")
        spec = str(info.get("specimen_id") or "")
        if iso and spec:
            by_iso.setdefault(iso, set()).add(spec)
    out: dict[str, str] = {}
    candidates = target_isolates if target_isolates is not None else set(by_iso)
    for iso in sorted(candidates):
        specs = by_iso.get(iso)
        if not specs:
            continue
        if len(specs) > 1:
            if strict:
                from bacmap.store.catalog import IdentityConflictError

                raise IdentityConflictError(
                    f"isolate {iso!r} is linked to multiple specimens in "
                    f"samples.tsv: {', '.join(sorted(specs))}"
                )
            continue
        out[iso] = next(iter(specs))
    return out


@contextmanager
def _ro_snapshot(
    db_path: Path, *, timeout: float = 30.0
) -> Iterator[sqlite3.Connection]:
    """Open a read-only SQLite connection pinned to a single MVCC read snapshot."""
    with sqlite_session(
        db_path,
        timeout=timeout,
        wal=False,
        foreign_keys=False,
        row_factory=True,
        read_only=True,
    ) as conn:
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.rollback()


class _StrainOwnerSyncMixin:
    """Identity-chain ownership resolution and cached O(1) reconciliation."""

    _db_path: Path
    _conn: sqlite3.Connection

    def _immediate(self) -> AbstractContextManager[None]:
        raise NotImplementedError

    def _open_ro_snapshot(
        self, db_path: Path, *, timeout: float = 30.0
    ) -> AbstractContextManager[sqlite3.Connection]:
        return _ro_snapshot(db_path, timeout=timeout)

    def _resolve_owner_for_identity(
        self, specimen_id: str, isolate_id: str
    ) -> str | None:
        """按 identity 层级解析归属（specimen > isolate）。

        返回 ``None`` 表示没有可读的 data 库（保持既有 owner，不做破坏性清空）；
        否则返回解析到的 owner（未登记/无主为空字符串，调用方写 NULL）。
        """
        data_db = self._db_path.parent / "data" / "bacmap.sqlite"
        if not data_db.is_file():
            return None
        with self._open_ro_snapshot(data_db) as conn:
            specimen_owner = ""
            isolate_owner = ""
            effective_specimen = specimen_id
            if isolate_id:
                row = conn.execute(
                    "SELECT specimen_id, owner_user_id FROM isolates WHERE isolate_id = ?",
                    (isolate_id,),
                ).fetchone()
                if row is not None:
                    isolate_owner = str(row["owner_user_id"] or "")
                    if not effective_specimen:
                        effective_specimen = str(row["specimen_id"] or "")
            if effective_specimen:
                row = conn.execute(
                    "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
                    (effective_specimen,),
                ).fetchone()
                if row is not None:
                    specimen_owner = str(row["owner_user_id"] or "")
        return specimen_owner or isolate_owner or ""

    def _compute_owner_updates(  # noqa: C901
        self, data_db: Path, *, strain_id: str | None = None
    ) -> list[tuple[str | None, str | None, str]]:
        """Read-only diff between strain_genotype_index and data_db ownership."""
        if strain_id is not None:
            rows = self._conn.execute(
                "SELECT strain_id, specimen_id, isolate_id, owner_user_id"
                " FROM strain_genotype_index WHERE strain_id = ?",
                (strain_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT strain_id, specimen_id, isolate_id, owner_user_id"
                " FROM strain_genotype_index"
            ).fetchall()
        if not rows:
            return []
        specimen_ids = sorted(
            {str(r["specimen_id"]) for r in rows if r["specimen_id"]}
        )
        isolate_ids = sorted(
            {str(r["isolate_id"]) for r in rows if r["isolate_id"]}
        )
        if not specimen_ids and not isolate_ids:
            return []
        from bacmap.store.catalog import IdentityConflictError, identity_index

        home_root = self._db_path.parent
        tsv_spec_by_isolate: dict[str, str] = {}
        if isolate_ids:
            try:
                tsv_map = identity_index(home_root)
            except (IdentityConflictError, OSError, sqlite3.Error):
                tsv_map = {}
            if tsv_map:
                tsv_spec_by_isolate = _isolate_tsv_specimens_from_map(
                    tsv_map,
                    target_isolates=set(isolate_ids),
                    strict=False,
                )
        specimen_rows: dict[str, str] = {}
        # isolate_id -> (specimen_id, owner_user_id)
        isolate_rows: dict[str, tuple[str, str]] = {}
        with self._open_ro_snapshot(data_db) as conn:
            for chunk in _chunked(isolate_ids):
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT isolate_id, specimen_id, owner_user_id FROM isolates"  # noqa: S608 — IN 占位符数量由列表长度决定，值全部参数化
                    f" WHERE isolate_id IN ({marks})",
                    tuple(chunk),
                ):
                    isolate_rows[str(row["isolate_id"])] = (
                        str(row["specimen_id"] or ""),
                        str(row["owner_user_id"] or ""),
                    )
            all_specimen_ids = sorted(
                set(specimen_ids)
                | {spec for spec, _ in isolate_rows.values() if spec}
                | set(tsv_spec_by_isolate.values())
            )
            for chunk in _chunked(all_specimen_ids):
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT specimen_id, owner_user_id FROM specimens"  # noqa: S608 — IN 占位符数量由列表长度决定，值全部参数化
                    f" WHERE specimen_id IN ({marks})",
                    tuple(chunk),
                ):
                    specimen_rows[str(row["specimen_id"])] = str(
                        row["owner_user_id"] or ""
                    )
        updates: list[tuple[str | None, str | None, str]] = []
        for row in rows:
            specimen_id = str(row["specimen_id"] or "")
            isolate_id = str(row["isolate_id"] or "")
            if not specimen_id and not isolate_id:
                continue
            iso_entry = isolate_rows.get(isolate_id) if isolate_id else None
            tsv_spec = tsv_spec_by_isolate.get(isolate_id, "") if isolate_id else ""
            if iso_entry is not None:
                db_specimen = iso_entry[0]
                if db_specimen:
                    effective_specimen = db_specimen
                elif tsv_spec and tsv_spec in specimen_rows:
                    effective_specimen = tsv_spec
                else:
                    effective_specimen = ""
            else:
                effective_specimen = specimen_id or (
                    tsv_spec if tsv_spec in specimen_rows else ""
                )
            spec_owner = (
                specimen_rows.get(effective_specimen)
                if effective_specimen
                else None
            )
            iso_owner = iso_entry[1] if iso_entry is not None else None
            if spec_owner is None and iso_owner is None:
                resolved: str | None = None
            else:
                resolved = (spec_owner or "") or (iso_owner or "") or None
            existing = str(row["owner_user_id"] or "") or None
            if (
                iso_entry is None
                and effective_specimen
                and effective_specimen not in specimen_rows
            ):
                effective_specimen = ""
            next_specimen = effective_specimen or None
            existing_specimen = specimen_id or None
            if existing == resolved and existing_specimen == next_specimen:
                continue
            updates.append((next_specimen, resolved, str(row["strain_id"])))
        return updates

    def _sync_owner_for_strain(self, strain_id: str) -> int:
        """单样本按主键对账 data 库归属（O(1)，避免 get_sample/get_profile 全表扫描）。"""
        data_db = self._db_path.parent / "data" / "bacmap.sqlite"
        if not data_db.is_file():
            return 0
        if not self._compute_owner_updates(data_db, strain_id=strain_id):
            return 0
        with self._immediate():
            updates = self._compute_owner_updates(data_db, strain_id=strain_id)
            for next_specimen, resolved, sid in updates:
                self._conn.execute(
                    "UPDATE strain_genotype_index SET specimen_id = ?, owner_user_id = ?"
                    " WHERE strain_id = ?",
                    (next_specimen, resolved, sid),
                )
            return len(updates)

    def sync_owners_from_data_db(self) -> int:
        """全量对账 data 库身份链归属到索引投影（更新/转移/清空）。"""
        data_db = self._db_path.parent / "data" / "bacmap.sqlite"
        if not data_db.is_file():
            return 0
        can_cache = str(self._db_path) != ":memory:" and not self._conn.in_transaction
        cache_key = ""
        tsv_path = (
            self._db_path.parent / "workflows" / "bacmap" / "config" / "samples.tsv"
        )
        fp_before: tuple[Any, ...] | None = None
        if can_cache:
            cache_key = str(self._db_path.resolve())
            fp_before = _owner_sync_fingerprint(self._db_path, data_db, tsv_path)
            with _OWNER_SYNC_LOCK:
                if _SYNCED_OWNER_FP.get(cache_key) == fp_before:
                    return 0
        if not self._compute_owner_updates(data_db):
            if can_cache and fp_before is not None:
                fp_after = _owner_sync_fingerprint(self._db_path, data_db, tsv_path)
                if fp_after == fp_before:
                    _store_owner_sync_fp(cache_key, fp_before)
            return 0
        inputs_in_tx: tuple[Any, Any] | None = None
        with self._immediate():
            if can_cache:
                inputs_in_tx = (
                    _sqlite_file_fingerprint(data_db),
                    _file_stat_sig(tsv_path),
                )
            updates = self._compute_owner_updates(data_db)
            for next_specimen, resolved, strain_id in updates:
                self._conn.execute(
                    "UPDATE strain_genotype_index SET specimen_id = ?, owner_user_id = ?"
                    " WHERE strain_id = ?",
                    (next_specimen, resolved, strain_id),
                )
            updated = len(updates)
        if can_cache and inputs_in_tx is not None:
            fp_post = _owner_sync_fingerprint(self._db_path, data_db, tsv_path)
            if (fp_post[1], fp_post[2]) == inputs_in_tx:
                _store_owner_sync_fp(cache_key, fp_post)
        return updated

    def set_identity(
        self,
        *,
        sample_id: str | None = None,
        isolate_id: str | None = None,
        specimen_id: str = "",
        new_isolate_id: str = "",
    ) -> int:
        """同步 samples.tsv 变更后的 specimen/isolate 映射（关联/回填后调用）。"""
        if not sample_id and not isolate_id:
            return 0
        with self._immediate():
            if sample_id:
                existing = self._conn.execute(
                    "SELECT isolate_id FROM strain_genotype_index WHERE strain_id = ?",
                    (sample_id,),
                ).fetchone()
                existing_isolate = (
                    str(existing["isolate_id"] or "") if existing is not None else ""
                )
                resolved_isolate = new_isolate_id or existing_isolate
                owner = self._resolve_owner_for_identity(specimen_id, resolved_isolate)
                if owner is None:
                    cur = self._conn.execute(
                        "UPDATE strain_genotype_index SET specimen_id = ?,"
                        " isolate_id = COALESCE(NULLIF(?, ''), isolate_id)"
                        " WHERE strain_id = ?",
                        (specimen_id or None, new_isolate_id, sample_id),
                    )
                else:
                    cur = self._conn.execute(
                        "UPDATE strain_genotype_index SET specimen_id = ?,"
                        " isolate_id = COALESCE(NULLIF(?, ''), isolate_id),"
                        " owner_user_id = ? WHERE strain_id = ?",
                        (specimen_id or None, new_isolate_id, owner or None, sample_id),
                    )
            elif isolate_id is not None:
                resolved_isolate = new_isolate_id or isolate_id
                owner = self._resolve_owner_for_identity(specimen_id, resolved_isolate)
                if owner is None:
                    cur = self._conn.execute(
                        "UPDATE strain_genotype_index SET specimen_id = ?, isolate_id = ?"
                        " WHERE isolate_id = ?",
                        (specimen_id or None, resolved_isolate, isolate_id),
                    )
                else:
                    cur = self._conn.execute(
                        "UPDATE strain_genotype_index SET specimen_id = ?, isolate_id = ?,"
                        " owner_user_id = ? WHERE isolate_id = ?",
                        (
                            specimen_id or None,
                            resolved_isolate,
                            owner or None,
                            isolate_id,
                        ),
                    )
            return int(cur.rowcount)

    def set_owner(
        self,
        owner_user_id: str | None,
        *,
        specimen_id: str | None = None,
        isolate_id: str | None = None,
    ) -> int:
        """把样本/菌株下所有结果行改归属；返回更新行数。"""
        if not specimen_id and not isolate_id:
            return 0
        with self._immediate():
            if specimen_id and isolate_id:
                cur = self._conn.execute(
                    "UPDATE strain_genotype_index SET owner_user_id = ?"
                    " WHERE specimen_id = ? OR isolate_id = ?",
                    (owner_user_id or None, specimen_id, isolate_id),
                )
            elif specimen_id:
                cur = self._conn.execute(
                    "UPDATE strain_genotype_index SET owner_user_id = ?"
                    " WHERE specimen_id = ?",
                    (owner_user_id or None, specimen_id),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE strain_genotype_index SET owner_user_id = ?"
                    " WHERE isolate_id = ?",
                    (owner_user_id or None, isolate_id),
                )
            return int(cur.rowcount)
