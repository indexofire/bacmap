"""Strain genotype index and results-catalogue facade (``gom.sqlite``).

Coordinates four cohesive, strictly acyclic sibling modules:

* ``_strain_extract``: pure domain extraction, label normalization, numeric
  coercion, and payload metric helpers (zero ``sqlite3`` dependency).
* ``_strain_owners``: O(1) owner-sync fingerprinting cache, read-only MVCC
  snapshot helper, and identity-chain ownership reconciliation mixin.
* ``_strain_queries``: SQL search, server-side pagination, species/specimen/
  isolate summaries, and similarity search mixin.
* ``_strain_rebuild``: deterministic single-transaction GOM projection rebuild
  mixin and CheckM2 red-QC ``red_strain_ids`` helper.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar

from bacmap.store._sqlite import connect_sqlite
from bacmap.store._strain_extract import (
    _AMRFINDER_LABEL,
    GenotypeMatch,
    _append_gene_hits,
    _chunked,
    _coerce_gene_pct,
    _escape_like,
    _extract_amr_genes,
    _extract_genotype,
    _extract_mlst,
    _extract_plasmid_types,
    _extract_serotype,
    _genotype_view_from_payload,
    _parse_iso_epoch,
    _safe_float,
    _summary_metrics_from_payload,
    extract_gene_hits,
    gene_database_category,
    normalize_gene_database,
)
from bacmap.store._strain_owners import (
    _OWNER_SYNC_CACHE_MAX,
    _OWNER_SYNC_LOCK,
    _SYNCED_OWNER_FP,
    _file_stat_sig,
    _isolate_tsv_specimens_from_map,
    _owner_sync_fingerprint,
    _ro_snapshot,
    _sqlite_file_fingerprint,
    _store_owner_sync_fp,
    _StrainOwnerSyncMixin,
)
from bacmap.store._strain_queries import _StrainQueryMixin
from bacmap.store._strain_rebuild import _StrainRebuildMixin, red_strain_ids
from bacmap.store.schema import STRAIN_INDEX_DDL

DDL_STATEMENTS = STRAIN_INDEX_DDL


class StrainGenotypeIndex(
    _StrainOwnerSyncMixin,
    _StrainQueryMixin,
    _StrainRebuildMixin,
):
    _BACKFILL_CLEARABLE: ClassVar[frozenset[str]] = frozenset(
        {
            "specimen_id",
            "isolate_id",
            "genome_size",
            "contigs",
            "gc_pct",
            "n_card",
            "n_vfdb",
            "n_plasmid",
            "owner_user_id",
        }
    )

    def __init__(self, db_path: str | Path) -> None:
        from bacmap.store.genome_object_service import GOM_MIGRATIONS, ensure_gom_schema

        self._db_path = Path(db_path)
        # 索引与 GOM 同库（gom.sqlite）：先迁移后开连接——迁移走独立连接并
        # 推进 user_version/WAL，先开连接会持有迁移前的陈旧视图。
        ensure_gom_schema(db_path)
        self._conn: sqlite3.Connection = connect_sqlite(
            db_path,
            timeout=30.0,
            wal=True,
            foreign_keys=True,
            isolation_level=None,
            row_factory=True,
        )
        if str(db_path) == ":memory:":
            for migration in GOM_MIGRATIONS:
                for ddl in migration.statements:
                    self._conn.execute(ddl)

    def _open_ro_snapshot(
        self, db_path: Path, *, timeout: float = 30.0
    ) -> AbstractContextManager[sqlite3.Connection]:
        # 动态走模块级 _ro_snapshot，兼容测试 monkeypatch.setattr(strain_index, "_ro_snapshot", ...)
        return _ro_snapshot(db_path, timeout=timeout)

    @contextmanager
    def _immediate(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def upsert(
        self,
        *,
        strain_id: str,
        organism: str = "",
        species: str = "",
        serotype: str = "",
        serotype_method: str = "",
        mlst_scheme: str = "",
        mlst_st: str = "",
        plasmid_types: list[str] | None = None,
        amr_genes: list[dict[str, Any]] | None = None,
        object_id: str = "",
        analysis_date: str = "",
        pipeline_version: str = "",
        specimen_id: str = "",
        isolate_id: str = "",
        genome_size: int | None = None,
        contigs: int | None = None,
        gc_pct: float | None = None,
        n_card: int = 0,
        n_vfdb: int = 0,
        n_plasmid: int = 0,
        owner_user_id: str | None = None,
        prelim: bool = False,
        qc_status: str | None = None,
        checkm2_completeness: float | None = None,
        checkm2_contamination: float | None = None,
        qc_reasons: list[str] | None = None,
    ) -> None:
        """写入/更新特征索引行。

        ``owner_user_id=None`` 表示调用方未提供归属（冲突时保留既有值）；
        显式传入字符串（含空串）则按调用方给出的权威投影更新/清空。
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()  # noqa: UP017
        owner_provided = 1 if owner_user_id is not None else 0
        qc_provided = 1 if qc_status is not None else 0
        norm_qc_status = qc_status.strip().lower() if qc_status is not None else None
        qc_reasons_json = (
            json.dumps(qc_reasons or [], ensure_ascii=False) if qc_provided else None
        )
        with self._immediate():
            self._conn.execute(
                """INSERT INTO strain_genotype_index
                   (strain_id, organism, species, serotype, serotype_method,
                    mlst_scheme, mlst_st, plasmid_types, object_id,
                    analysis_date, pipeline_version, updated_at,
                    specimen_id, isolate_id, genome_size, contigs, gc_pct,
                    n_card, n_vfdb, n_plasmid, owner_user_id, prelim,
                    qc_status, checkm2_completeness, checkm2_contamination, qc_reasons)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(strain_id) DO UPDATE SET
                     organism=excluded.organism,
                     species=excluded.species,
                     serotype=excluded.serotype,
                     serotype_method=excluded.serotype_method,
                     mlst_scheme=excluded.mlst_scheme,
                     mlst_st=excluded.mlst_st,
                     plasmid_types=excluded.plasmid_types,
                     object_id=excluded.object_id,
                     analysis_date=excluded.analysis_date,
                     pipeline_version=excluded.pipeline_version,
                     updated_at=excluded.updated_at,
                     specimen_id=COALESCE(
                         excluded.specimen_id, strain_genotype_index.specimen_id
                     ),
                     isolate_id=COALESCE(
                         excluded.isolate_id, strain_genotype_index.isolate_id
                     ),
                     genome_size=COALESCE(
                         excluded.genome_size, strain_genotype_index.genome_size
                     ),
                     contigs=COALESCE(
                         excluded.contigs, strain_genotype_index.contigs
                     ),
                     gc_pct=COALESCE(
                         excluded.gc_pct, strain_genotype_index.gc_pct
                     ),
                     n_card=excluded.n_card,
                     n_vfdb=excluded.n_vfdb,
                     n_plasmid=excluded.n_plasmid,
                     owner_user_id=CASE WHEN ?
                         THEN excluded.owner_user_id
                         ELSE strain_genotype_index.owner_user_id END,
                     prelim=excluded.prelim,
                     qc_status=CASE WHEN ?
                         THEN excluded.qc_status
                         ELSE strain_genotype_index.qc_status END,
                     checkm2_completeness=CASE WHEN ?
                         THEN excluded.checkm2_completeness
                         ELSE strain_genotype_index.checkm2_completeness END,
                     checkm2_contamination=CASE WHEN ?
                         THEN excluded.checkm2_contamination
                         ELSE strain_genotype_index.checkm2_contamination END,
                     qc_reasons=CASE WHEN ?
                         THEN excluded.qc_reasons
                         ELSE strain_genotype_index.qc_reasons END""",
                (
                    strain_id,
                    organism,
                    species,
                    serotype,
                    serotype_method,
                    mlst_scheme,
                    mlst_st,
                    json.dumps(plasmid_types or []),
                    object_id,
                    analysis_date,
                    pipeline_version,
                    now,
                    specimen_id or None,
                    isolate_id or None,
                    genome_size,
                    contigs,
                    gc_pct,
                    int(n_card),
                    int(n_vfdb),
                    int(n_plasmid),
                    owner_user_id or None,
                    1 if prelim else 0,
                    norm_qc_status,
                    checkm2_completeness,
                    checkm2_contamination,
                    qc_reasons_json,
                    owner_provided,
                    qc_provided,
                    qc_provided,
                    qc_provided,
                    qc_provided,
                ),
            )
            self._replace_genes_no_commit(strain_id, amr_genes)

    @staticmethod
    def _coerce_gene_pct(raw: Any) -> float:
        return _coerce_gene_pct(raw)

    def _replace_genes_no_commit(
        self, strain_id: str, amr_genes: list[dict[str, Any]] | None
    ) -> None:
        self._conn.execute(
            "DELETE FROM strain_amr_genes WHERE strain_id = ?",
            (strain_id,),
        )
        if amr_genes:
            for g in amr_genes:
                if not isinstance(g, dict):
                    continue
                gene = str(g.get("gene") or "").strip()
                if not gene:
                    continue
                self._conn.execute(
                    """INSERT OR IGNORE INTO strain_amr_genes
                       (strain_id, gene_name, database, coverage, identity, product)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        strain_id,
                        gene,
                        normalize_gene_database(str(g.get("database") or "")),
                        self._coerce_gene_pct(g.get("coverage")),
                        self._coerce_gene_pct(g.get("identity")),
                        str(g.get("product") or "")[:200],
                    ),
                )

    def backfill_metadata(
        self,
        *,
        strain_id: str,
        specimen_id: str = "",
        isolate_id: str = "",
        genome_size: int | None = None,
        contigs: int | None = None,
        gc_pct: float | None = None,
        n_card: int | None = None,
        n_vfdb: int | None = None,
        n_plasmid: int | None = None,
        owner_user_id: str = "",
        clear_fields: Iterable[str] | None = None,
    ) -> bool:
        """增量补全结果目录新增列，绝不用空默认值覆盖既有值。"""
        clear = {str(name) for name in (clear_fields or ())}
        unknown = sorted(clear - self._BACKFILL_CLEARABLE)
        if unknown:
            raise ValueError(f"unknown clear_fields: {unknown}")
        with self._immediate():
            row = self._conn.execute(
                "SELECT * FROM strain_genotype_index WHERE strain_id = ?", (strain_id,)
            ).fetchone()
            if row is None:
                return False

            def _merge_text(field: str, incoming: str) -> str | None:
                if field in clear:
                    return None
                if incoming:
                    return incoming
                return row[field]

            def _merge_number(field: str, incoming: int | float | None) -> Any:
                if field in clear:
                    return None
                if incoming is not None:
                    return incoming
                return row[field]

            def _merge_count(field: str, incoming: int | None) -> Any:
                if field in clear:
                    return None
                existing = row[field]
                if incoming is None:
                    return existing
                if incoming == 0 and existing not in (None, 0):
                    return existing
                return int(incoming)

            resolved_isolate = isolate_id
            if (
                resolved_isolate
                and resolved_isolate == strain_id
                and row["isolate_id"]
                and str(row["isolate_id"]) != resolved_isolate
                and "isolate_id" not in clear
            ):
                resolved_isolate = ""

            values = (
                _merge_text("specimen_id", specimen_id),
                _merge_text("isolate_id", resolved_isolate),
                _merge_number("genome_size", genome_size),
                _merge_number("contigs", contigs),
                _merge_number("gc_pct", gc_pct),
                _merge_count("n_card", n_card),
                _merge_count("n_vfdb", n_vfdb),
                _merge_count("n_plasmid", n_plasmid),
                _merge_text("owner_user_id", owner_user_id),
                datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),  # noqa: UP017
                strain_id,
            )
            self._conn.execute(
                "UPDATE strain_genotype_index SET specimen_id = ?, isolate_id = ?,"
                " genome_size = ?, contigs = ?, gc_pct = ?, n_card = ?, n_vfdb = ?,"
                " n_plasmid = ?, owner_user_id = ?, updated_at = ? WHERE strain_id = ?",
                values,
            )
        return True

    def count_indexed(self) -> int:
        return self.count()

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM strain_genotype_index").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            conn.close()
            del self._conn

    def __enter__(self) -> StrainGenotypeIndex:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()


__all__ = [
    "DDL_STATEMENTS",
    "_AMRFINDER_LABEL",
    "_OWNER_SYNC_CACHE_MAX",
    "_OWNER_SYNC_LOCK",
    "_SYNCED_OWNER_FP",
    "GenotypeMatch",
    "StrainGenotypeIndex",
    "_append_gene_hits",
    "_chunked",
    "_escape_like",
    "_extract_amr_genes",
    "_extract_genotype",
    "_extract_mlst",
    "_extract_plasmid_types",
    "_extract_serotype",
    "_file_stat_sig",
    "_genotype_view_from_payload",
    "_isolate_tsv_specimens_from_map",
    "_owner_sync_fingerprint",
    "_parse_iso_epoch",
    "_ro_snapshot",
    "_safe_float",
    "_sqlite_file_fingerprint",
    "_store_owner_sync_fp",
    "_summary_metrics_from_payload",
    "extract_gene_hits",
    "gene_database_category",
    "normalize_gene_database",
    "red_strain_ids",
]
