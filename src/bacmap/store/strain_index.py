from __future__ import annotations

import json
import math
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any, ClassVar

from bacmap.core.analysis.database_panels import (
    AMR_PANEL_DATABASES,
    PLASMID_PANEL_DATABASES,
    VIRULENCE_PANEL_DATABASES,
)
from bacmap.core.summary_schema import SummaryView
from bacmap.core.utils import parse_mlst
from bacmap.store._sqlite import connect_sqlite, sqlite_session
from bacmap.store.schema import STRAIN_INDEX_DDL

_AMRFINDER_LABEL = "amrfinderplus"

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


def normalize_gene_database(database: str) -> str:
    """统一数据库标签：旧 ``amrfinder`` 归一为 ``amrfinderplus``。"""
    label = str(database or "").strip().lower()
    if label in ("amrfinder", _AMRFINDER_LABEL):
        return _AMRFINDER_LABEL
    return label


def gene_database_category(database: str) -> str | None:
    """基因命中数据库 → 面板分组 (amr / virulence / plasmid)；未知返回 None。"""
    label = normalize_gene_database(database)
    if label == _AMRFINDER_LABEL or label in AMR_PANEL_DATABASES:
        return "amr"
    if label in VIRULENCE_PANEL_DATABASES:
        return "virulence"
    if label in PLASMID_PANEL_DATABASES:
        return "plasmid"
    return None


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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


def _chunked(values: list[str], size: int = 500) -> list[list[str]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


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


@dataclass
class GenotypeMatch:
    strain_id: str
    organism: str
    species: str
    serotype: str
    serotype_method: str
    mlst_scheme: str
    mlst_st: str
    amr_genes: list[str] = field(default_factory=list)
    match_reasons: list[str] = field(default_factory=list)
    object_id: str = ""
    analysis_date: str = ""


DDL_STATEMENTS = STRAIN_INDEX_DDL


class StrainGenotypeIndex:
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
        qc_reasons_json = json.dumps(qc_reasons or [], ensure_ascii=False) if qc_provided else None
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
        if raw is None or isinstance(raw, bool):
            return 0.0
        if isinstance(raw, str):
            text = raw.strip()
            if not text or text.lower() in {"-", "na", "n/a", "none", "null"}:
                return 0.0
            val = float(text)
        else:
            val = float(raw)
        return val if math.isfinite(val) else 0.0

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

    def search(
        self,
        *,
        serotype: str | None = None,
        mlst_st: str | None = None,
        amr_gene: str | None = None,
        organism: str | None = None,
        species: str | None = None,
        limit: int = 50,
    ) -> list[GenotypeMatch]:
        conditions: list[str] = []
        params: list[Any] = []
        amr_join = ""

        if serotype:
            conditions.append("g.serotype = ?")
            params.append(serotype)
        if mlst_st:
            normalized_st = mlst_st.upper().replace(" ", "")
            if not normalized_st.startswith("ST"):
                normalized_st = "ST" + normalized_st
            conditions.append("UPPER(g.mlst_st) = ?")
            params.append(normalized_st)
        if organism:
            conditions.append("g.organism LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(organism)}%")
        if species:
            conditions.append("g.species = ?")
            params.append(species)
        if amr_gene:
            amr_join = " INNER JOIN strain_amr_genes ag ON ag.strain_id = g.strain_id"
            conditions.append("ag.gene_name = ?")
            params.append(amr_gene)

        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        sql = (
            "SELECT DISTINCT g.* FROM strain_genotype_index g"  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
            + amr_join
            + where
            + " ORDER BY g.analysis_date DESC LIMIT ?"
        )
        params.append(limit)

        rows = self._conn.execute(sql, params).fetchall()
        genes_by_strain = self._genes_by_strains(
            [str(row["strain_id"]) for row in rows]
        )
        results: list[GenotypeMatch] = []
        for row in rows:
            genes = genes_by_strain.get(str(row["strain_id"]), [])
            results.append(
                GenotypeMatch(
                    strain_id=row["strain_id"],
                    organism=row["organism"] or "",
                    species=row["species"] or "",
                    serotype=row["serotype"] or "",
                    serotype_method=row["serotype_method"] or "",
                    mlst_scheme=row["mlst_scheme"] or "",
                    mlst_st=row["mlst_st"] or "",
                    amr_genes=genes,
                    object_id=row["object_id"] or "",
                    analysis_date=row["analysis_date"] or "",
                )
            )
        return results

    # ---- 结果目录（v1.10.x）：服务端分页/检索，替代逐请求扫描 summary JSON ----

    _SORT_FIELDS: ClassVar[dict[str, str]] = {
        "sample_id": "g.strain_id",
        "species": "COALESCE(NULLIF(g.organism,''), g.species)",
        "qc_status": (
            "CASE LOWER(TRIM(COALESCE(g.qc_status, '')))"
            " WHEN 'red' THEN '0' WHEN 'yellow' THEN '1'"
            " WHEN 'green' THEN '2' ELSE NULL END"
        ),
        "checkm2_completeness": "g.checkm2_completeness",
        "checkm2_contamination": "g.checkm2_contamination",
        "st": "g.mlst_st",
        "serovar": "g.serotype",
        "genome_size": "g.genome_size",
        "contigs": "g.contigs",
        "gc_pct": "g.gc_pct",
        "analysis_date": "g.analysis_date",
        "n_card": "g.n_card",
        "n_vfdb": "g.n_vfdb",
        "n_plasmid": "g.n_plasmid",
    }

    def sample_page(
        self,
        *,
        query: str = "",
        species: str = "",
        serotype: str = "",
        mlst_st: str = "",
        amr_gene: str = "",
        qc_status: str = "",
        owner_user_id: str | None = None,
        offset: int = 0,
        limit: int = 50,
        sort: str = "sample_id",
        order: str = "asc",
    ) -> tuple[list[dict[str, Any]], int]:
        """按结果索引分页；返回 (rows, total)。过滤条件全部在 SQL 内完成。"""
        self.sync_owners_from_data_db()
        where, params = self._sample_filters(
            query=query,
            species=species,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
            qc_status=qc_status,
            owner_user_id=owner_user_id,
        )
        column = self._SORT_FIELDS.get(sort)
        if column is None:
            raise ValueError(f"unknown sort field: {sort}")
        direction = "DESC" if order == "desc" else "ASC"
        total_row = self._conn.execute(
            f"SELECT COUNT(*) FROM strain_genotype_index g{where}", params  # noqa: S608 — 同上
        ).fetchone()
        total = int(total_row[0]) if total_row else 0
        rows = self._conn.execute(
            "SELECT g.* FROM strain_genotype_index g"  # noqa: S608 — 排序字段白名单 + 值参数化
            f"{where} ORDER BY ({column} IS NULL OR {column} = '') ASC,"
            f" {column} {direction},"
            " g.strain_id ASC LIMIT ? OFFSET ?",
            (*params, max(1, min(limit, 500)), max(0, offset)),
        ).fetchall()
        items = [self._sample_dict(row) for row in rows]
        self._attach_genes(items)
        return items, total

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
        """增量补全结果目录新增列，绝不用空默认值覆盖既有值。

        用于 v1.10.49 升级：旧索引行已有 GOM 关联，不能用 ``--force`` 全量重写。
        非空/非 None/非 0 的显式值会更新对应列；空值保留既有值；只有
        ``clear_fields`` 显式列出的字段才会被清空为 NULL。
        """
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
                # 0 在旧调用约定里是"未提供"的空默认；保留既有非零计数，
                # 仅当旧值为 NULL 时补 0。显式清空/置零走 clear_fields 或 SQL。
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
                # catalog.library_identity 在映射缺失时的遗留默认 isolate=sample_id：
                # 不得把已关联的菌株身份覆盖回样本 ID。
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
        with _ro_snapshot(data_db) as conn:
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
        with _ro_snapshot(data_db) as conn:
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
        """全量对账 data 库身份链归属到索引投影（更新/转移/清空）。

        - data 库不存在：无法判定，保持既有值不变；
        - 按 ``(gom.sqlite, data/bacmap.sqlite, samples.tsv)`` 的 O(1) 文件头/WAL/SHM
          指纹跳过未变化的重复全表扫描；任意一侧提交写入（含 WAL/RESTART checkpoint/
          原位修改/TSV 变更）均立即失效并重新对账；
        - 先只读比对，已在同步态时直接返回 0（不在读路径上申请 BEGIN IMMEDIATE 写锁）；
        - 仅在存在差异行时进入 BEGIN IMMEDIATE 复核并落盘；
        - 身份行存在：specimen.owner_user_id > isolate.owner_user_id > 空（明确无主，
          旧值必须清空）；
        - 身份行已不存在（删除/孤儿）：视为明确无主并清空索引里的陈旧 owner；
        - 无 specimen_id/isolate_id 的行（无法由身份链判定）保持既有值。

        denormalized 索引 owner 只是缓存，不构成授权权威源。
        """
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

    def count_indexed(self) -> int:
        return self.count()

    def species_summary(
        self, *, owner_user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """物种维度聚合（物种页/筛选器）；按结果数降序。"""
        self.sync_owners_from_data_db()
        where, params = self._sample_filters(owner_user_id=owner_user_id)
        rows = self._conn.execute(
            "SELECT COALESCE(NULLIF(g.organism,''), NULLIF(g.species,''), 'Unknown') AS species,"  # noqa: S608
            " COUNT(*) AS n_samples,"
            " COUNT(DISTINCT g.specimen_id) AS n_specimens,"
            " COUNT(DISTINCT g.isolate_id) AS n_isolates,"
            " MAX(g.analysis_date) AS last_analysis,"
            " COUNT(g.genome_size) AS n_with_metrics"
            " FROM strain_genotype_index g"
            f"{where} GROUP BY 1 ORDER BY n_samples DESC, 1 ASC",
            params,
        ).fetchall()
        return [
            {
                "species": str(r["species"] or "Unknown"),
                "n_samples": int(r["n_samples"]),
                "n_specimens": int(r["n_specimens"] or 0),
                "n_isolates": int(r["n_isolates"] or 0),
                "last_analysis": str(r["last_analysis"] or ""),
                "n_with_metrics": int(r["n_with_metrics"] or 0),
            }
            for r in rows
        ]

    def specimen_summary(self, specimen_ids: list[str]) -> dict[str, dict[str, Any]]:
        """样本 → 物种/结果数/最近分析（批量查，供样本列表补列）。"""
        ids = list(dict.fromkeys(str(sid) for sid in specimen_ids if sid))
        if not ids:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for chunk in _chunked(ids):
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                "SELECT specimen_id,"  # noqa: S608 — IN 占位符数量由列表长度决定，值全部参数化
                " GROUP_CONCAT(DISTINCT"
                " COALESCE(NULLIF(organism,''), NULLIF(species,''))) AS species,"
                " COUNT(*) AS n_results, MAX(analysis_date) AS last_analysis"
                " FROM strain_genotype_index"
                f" WHERE specimen_id IN ({marks}) GROUP BY specimen_id",
                tuple(chunk),
            ).fetchall()
            for r in rows:
                out[str(r["specimen_id"])] = {
                    "species": str(r["species"] or ""),
                    "n_results": int(r["n_results"]),
                    "last_analysis": str(r["last_analysis"] or ""),
                }
        return out

    def isolate_summary(self, isolate_ids: list[str]) -> dict[str, dict[str, Any]]:
        """菌株 → 物种/型别/结果数/最近分析（批量查）。"""
        ids = list(dict.fromkeys(str(iid) for iid in isolate_ids if iid))
        if not ids:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for chunk in _chunked(ids):
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                "SELECT isolate_id,"  # noqa: S608 — IN 占位符数量由列表长度决定，值全部参数化
                " GROUP_CONCAT(DISTINCT"
                " COALESCE(NULLIF(organism,''), NULLIF(species,''))) AS species,"
                " json_group_array(DISTINCT serotype) AS serotypes,"
                " json_group_array(DISTINCT mlst_st) AS sts,"
                " COUNT(*) AS n_results, MAX(analysis_date) AS last_analysis"
                " FROM strain_genotype_index"
                f" WHERE isolate_id IN ({marks}) GROUP BY isolate_id",
                tuple(chunk),
            ).fetchall()
            for r in rows:
                raw_serotypes = json.loads(str(r["serotypes"] or "[]"))
                raw_sts = json.loads(str(r["sts"] or "[]"))
                out[str(r["isolate_id"])] = {
                    "species": str(r["species"] or ""),
                    "serotypes": [str(s) for s in raw_serotypes if s],
                    "sts": [str(s) for s in raw_sts if s],
                    "n_results": int(r["n_results"]),
                    "last_analysis": str(r["last_analysis"] or ""),
                }
        return out

    def get_sample(self, sample_id: str) -> dict[str, Any] | None:
        self._sync_owner_for_strain(sample_id)
        row = self._conn.execute(
            "SELECT * FROM strain_genotype_index WHERE strain_id = ?", (sample_id,)
        ).fetchone()
        if row is None:
            return None
        item = self._sample_dict(row)
        self._attach_genes([item])
        return item

    def _sample_filters(
        self,
        *,
        query: str = "",
        species: str = "",
        serotype: str = "",
        mlst_st: str = "",
        amr_gene: str = "",
        qc_status: str = "",
        owner_user_id: str | None = None,
    ) -> tuple[str, tuple[Any, ...]]:
        clauses: list[str] = []
        params: list[Any] = []
        if owner_user_id is not None:
            clauses.append("g.owner_user_id = ?")
            params.append(owner_user_id)
        if species:
            clauses.append("(g.organism = ? OR g.species = ?)")
            params.extend([species, species])
        if qc_status:
            norm_qc = qc_status.strip().lower()
            if norm_qc in {"green", "yellow", "red"}:
                clauses.append("LOWER(TRIM(COALESCE(g.qc_status, ''))) = ?")
                params.append(norm_qc)
            elif norm_qc == "unchecked":
                clauses.append(
                    "LOWER(TRIM(COALESCE(g.qc_status, ''))) IN ('', 'unchecked')"
                )
            else:
                raise ValueError(f"unknown qc_status filter: {qc_status!r}")
        if serotype:
            clauses.append("g.serotype LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(serotype)}%")
        if mlst_st:
            normalized = mlst_st.strip().upper()
            if normalized and not normalized.startswith("ST"):
                normalized = "ST" + normalized
            clauses.append("UPPER(g.mlst_st) = ?")
            params.append(normalized)
        if amr_gene:
            clauses.append(
                "EXISTS (SELECT 1 FROM strain_amr_genes a"
                " WHERE a.strain_id = g.strain_id AND a.gene_name = ?)"
            )
            params.append(amr_gene)
        q = query.strip().lower()
        if q:
            like = f"%{_escape_like(q)}%"
            clauses.append(
                "(LOWER(g.strain_id) LIKE ? ESCAPE '\\'"
                " OR LOWER(COALESCE(g.organism,'')) LIKE ? ESCAPE '\\'"
                " OR LOWER(COALESCE(g.species,'')) LIKE ? ESCAPE '\\'"
                " OR LOWER(COALESCE(g.serotype,'')) LIKE ? ESCAPE '\\'"
                " OR LOWER(COALESCE(g.mlst_st,'')) LIKE ? ESCAPE '\\'"
                " OR LOWER(COALESCE(g.specimen_id,'')) LIKE ? ESCAPE '\\'"
                " OR LOWER(COALESCE(g.isolate_id,'')) LIKE ? ESCAPE '\\'"
                " OR EXISTS (SELECT 1 FROM strain_amr_genes a"
                "   WHERE a.strain_id = g.strain_id"
                "   AND LOWER(a.gene_name) LIKE ? ESCAPE '\\'))"
            )
            params.extend([like] * 8)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, tuple(params)

    @staticmethod
    def _sample_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        raw_qc_status = str(row["qc_status"] or "").strip().lower() if "qc_status" in keys else ""
        qc_status = (
            raw_qc_status
            if raw_qc_status in {"green", "yellow", "red", "unchecked"}
            else ""
        )
        raw_reasons = row["qc_reasons"] if "qc_reasons" in keys else None
        qc_reasons: list[str] = []
        if isinstance(raw_reasons, str) and raw_reasons.strip():
            try:
                parsed = json.loads(raw_reasons)
                if isinstance(parsed, list):
                    qc_reasons = [str(item) for item in parsed if str(item).strip()]
            except ValueError:
                qc_reasons = []
        return {
            "sample_id": str(row["strain_id"]),
            "verdict": str(row["organism"] or row["species"] or "N/A"),
            "species_code": str(row["species"] or ""),
            "genome_size": row["genome_size"],
            "contigs": row["contigs"],
            "gc_pct": row["gc_pct"],
            "qc_status": qc_status or None,
            "checkm2_completeness": (
                row["checkm2_completeness"] if "checkm2_completeness" in keys else None
            ),
            "checkm2_contamination": (
                row["checkm2_contamination"] if "checkm2_contamination" in keys else None
            ),
            "qc_reasons": qc_reasons,
            "qc_blocked": qc_status == "red",
            "st": str(row["mlst_st"] or "N/A"),
            "serovar": str(row["serotype"] or "N/A"),
            "n_card": int(row["n_card"]) if row["n_card"] is not None else None,
            "n_vfdb": int(row["n_vfdb"]) if row["n_vfdb"] is not None else None,
            "n_plasmid": int(row["n_plasmid"]) if row["n_plasmid"] is not None else None,
            "specimen_id": str(row["specimen_id"] or ""),
            "isolate_id": str(row["isolate_id"] or ""),
            "owner_user_id": str(row["owner_user_id"] or ""),
            "analysis_date": str(row["analysis_date"] or ""),
            "prelim": bool(row["prelim"]),
            "plasmid_types": row["plasmid_types"] or "[]",
        }

    def _genes_by_strains(self, strain_ids: list[str]) -> dict[str, list[str]]:
        ids = list(dict.fromkeys(str(sid) for sid in strain_ids if sid))
        if not ids:
            return {}
        grouped: dict[str, list[str]] = {}
        for chunk in _chunked(ids):
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                "SELECT strain_id, gene_name FROM strain_amr_genes"  # noqa: S608 — IN 占位符数量由列表长度决定，值全部参数化
                f" WHERE strain_id IN ({marks}) ORDER BY gene_name",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                grouped.setdefault(str(row["strain_id"]), []).append(
                    str(row["gene_name"])
                )
        return grouped

    def _attach_genes(self, items: list[dict[str, Any]]) -> None:
        ids = list(dict.fromkeys(str(item["sample_id"]) for item in items if item.get("sample_id")))
        if not ids:
            return
        grouped: dict[str, list[dict[str, str]]] = {}
        for chunk in _chunked(ids):
            marks = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                "SELECT strain_id, gene_name, database FROM strain_amr_genes"  # noqa: S608 — IN 占位符数量由列表长度决定，值全部参数化
                f" WHERE strain_id IN ({marks}) ORDER BY gene_name",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                grouped.setdefault(str(row["strain_id"]), []).append(
                    {"gene": str(row["gene_name"]), "database": str(row["database"] or "")}
                )
        for item in items:
            genes = grouped.get(str(item["sample_id"]), [])
            item["card_genes"] = sorted(
                {
                    g["gene"]
                    for g in genes
                    if gene_database_category(g["database"]) == "amr"
                }
            )
            item["vfdb_genes"] = sorted(
                {
                    g["gene"]
                    for g in genes
                    if gene_database_category(g["database"]) == "virulence"
                }
            )
            try:
                plasmids = json.loads(str(item.get("plasmid_types") or "[]"))
            except ValueError:
                plasmids = []
            item["plasmids"] = sorted(
                {str(p) for p in plasmids if str(p).strip()}
            ) if isinstance(plasmids, list) else []
            if item["n_card"] is None:
                item["n_card"] = len(item["card_genes"])
            if item["n_vfdb"] is None:
                item["n_vfdb"] = len(item["vfdb_genes"])
            if item["n_plasmid"] is None:
                item["n_plasmid"] = len(item["plasmids"])

    def find_similar(
        self,
        strain_id: str,
        *,
        match_serotype: bool = True,
        match_mlst: bool = True,
        match_amr: bool = False,
        limit: int = 50,
    ) -> list[GenotypeMatch]:
        row = self._conn.execute(
            "SELECT * FROM strain_genotype_index WHERE strain_id = ?",
            (strain_id,),
        ).fetchone()
        if not row:
            return []

        conditions: list[str] = ["g.strain_id != ?"]
        params: list[Any] = [strain_id]

        if match_serotype and row["serotype"]:
            conditions.append("g.serotype = ?")
            params.append(row["serotype"])
        if match_mlst and row["mlst_st"]:
            conditions.append("UPPER(g.mlst_st) = ?")
            params.append(row["mlst_st"].upper())

        if len(conditions) == 1:
            return []  # 无可用分型键（血清型/MLST 均空）：不得把全库其余菌株当"相似"
        sql = (
            "SELECT DISTINCT g.* FROM strain_genotype_index g"  # noqa: S608 — 片段为模块内常量/占位符拼装，值一律 ? 绑定
            + " WHERE "
            + " AND ".join(conditions)
            + " ORDER BY g.analysis_date DESC LIMIT ?"
        )
        params.append(limit)

        rows = self._conn.execute(sql, params).fetchall()
        genes_by_strain = self._genes_by_strains(
            [str(r["strain_id"]) for r in rows] + [strain_id]
        )
        my_genes = set(genes_by_strain.get(strain_id, []))
        results: list[GenotypeMatch] = []
        for r in rows:
            reasons: list[str] = []
            if match_serotype and r["serotype"] == row["serotype"]:
                reasons.append(f"serotype={r['serotype']}")
            if match_mlst and (r["mlst_st"] or "").upper() == (row["mlst_st"] or "").upper():
                reasons.append(f"MLST ST={r['mlst_st']}")

            genes = genes_by_strain.get(str(r["strain_id"]), [])
            if match_amr:
                shared = set(genes) & my_genes
                if shared:
                    reasons.append(f"shared AMR: {', '.join(sorted(shared)[:5])}")

            results.append(
                GenotypeMatch(
                    strain_id=r["strain_id"],
                    organism=r["organism"] or "",
                    species=r["species"] or "",
                    serotype=r["serotype"] or "",
                    serotype_method=r["serotype_method"] or "",
                    mlst_scheme=r["mlst_scheme"] or "",
                    mlst_st=r["mlst_st"] or "",
                    amr_genes=genes,
                    match_reasons=reasons,
                    object_id=r["object_id"] or "",
                    analysis_date=r["analysis_date"] or "",
                )
            )
        return results

    def get_profile(self, strain_id: str) -> dict[str, Any] | None:
        self._sync_owner_for_strain(strain_id)
        row = self._conn.execute(
            "SELECT * FROM strain_genotype_index WHERE strain_id = ?",
            (strain_id,),
        ).fetchone()
        if not row:
            return None
        genes = [
            {
                "gene": r["gene_name"],
                "database": r["database"],
                "coverage": r["coverage"],
                "identity": r["identity"],
            }
            for r in self._conn.execute(
                "SELECT * FROM strain_amr_genes WHERE strain_id = ? ORDER BY gene_name",
                (strain_id,),
            ).fetchall()
        ]
        try:
            parsed_plasmids = json.loads(row["plasmid_types"] or "[]")
        except (TypeError, ValueError):
            parsed_plasmids = []
        if not isinstance(parsed_plasmids, list):
            parsed_plasmids = []
        return {
            "strain_id": row["strain_id"],
            "organism": row["organism"],
            "species": row["species"],
            "serotype": row["serotype"],
            "serotype_method": row["serotype_method"],
            "mlst_scheme": row["mlst_scheme"],
            "mlst_st": row["mlst_st"],
            "plasmid_types": parsed_plasmids,
            "amr_genes": genes,
            "object_id": row["object_id"],
            "analysis_date": row["analysis_date"],
            "pipeline_version": row["pipeline_version"],
            "specimen_id": row["specimen_id"],
            "isolate_id": row["isolate_id"],
            "genome_size": row["genome_size"],
            "contigs": row["contigs"],
            "gc_pct": row["gc_pct"],
            "owner_user_id": row["owner_user_id"],
        }

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM strain_genotype_index").fetchone()
        return int(row[0]) if row else 0

    def _upsert_genotype_preserve_metadata_no_commit(
        self,
        *,
        strain_id: str,
        organism: str,
        extracted: dict[str, Any],
        object_id: str,
        analysis_date: str,
        pipeline_version: str,
        metrics: dict[str, Any] | None = None,
        specimen_id: str | None = None,
        isolate_id: str | None = None,
        owner_user_id: str | None = None,
        owner_authoritative: bool = False,
        qc_blocked: bool = False,
        qc_authoritative: bool = False,
        qc_status: str | None = None,
        checkm2_completeness: float | None = None,
        checkm2_contamination: float | None = None,
        qc_reasons: list[str] | None = None,
        card_authoritative: bool = False,
        vfdb_authoritative: bool = False,
        plasmid_authoritative: bool = False,
    ) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()  # noqa: UP017
        metrics = metrics or {}
        genes = extracted["amr_genes"]
        qc_provided = 1 if (qc_authoritative or qc_status is not None) else 0
        norm_qc_status = qc_status.strip().lower() if qc_status is not None else None
        qc_reasons_json = (
            json.dumps(qc_reasons or [], ensure_ascii=False)
            if qc_status is not None
            else None
        )
        n_card = len(
            {
                str(g.get("gene") or "").strip()
                for g in genes
                if str(g.get("gene") or "").strip()
                and gene_database_category(str(g.get("database", ""))) == "amr"
            }
        )
        n_vfdb = len(
            {
                str(g.get("gene") or "").strip()
                for g in genes
                if str(g.get("gene") or "").strip()
                and gene_database_category(str(g.get("database", ""))) == "virulence"
            }
        )
        n_plasmid = len(extracted.get("plasmid_types") or [])
        qc_blocked_flag = 1 if qc_blocked else 0
        card_auth_flag = 1 if (qc_blocked or card_authoritative) else 0
        vfdb_auth_flag = 1 if (qc_blocked or vfdb_authoritative) else 0
        plasmid_auth_flag = 1 if (qc_blocked or plasmid_authoritative) else 0
        self._conn.execute(
            """INSERT INTO strain_genotype_index
               (strain_id, organism, species, serotype, serotype_method,
                mlst_scheme, mlst_st, plasmid_types, object_id,
                analysis_date, pipeline_version, updated_at,
                specimen_id, isolate_id, genome_size, contigs, gc_pct,
                n_card, n_vfdb, n_plasmid, owner_user_id, prelim,
                qc_status, checkm2_completeness, checkm2_contamination, qc_reasons)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                       ?, 0, ?, ?, ?, ?)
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
                 specimen_id=CASE WHEN ?
                     THEN excluded.specimen_id
                     ELSE COALESCE(
                         NULLIF(excluded.specimen_id, ''),
                         strain_genotype_index.specimen_id
                     ) END,
                 isolate_id=COALESCE(
                     NULLIF(excluded.isolate_id, ''),
                     strain_genotype_index.isolate_id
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
                 n_card=CASE
                     WHEN ? THEN 0
                     WHEN ? THEN excluded.n_card
                     WHEN strain_genotype_index.n_card IS NOT NULL
                      AND strain_genotype_index.n_card > excluded.n_card
                     THEN strain_genotype_index.n_card
                     ELSE excluded.n_card END,
                 n_vfdb=CASE
                     WHEN ? THEN 0
                     WHEN ? THEN excluded.n_vfdb
                     WHEN strain_genotype_index.n_vfdb IS NOT NULL
                      AND strain_genotype_index.n_vfdb > excluded.n_vfdb
                     THEN strain_genotype_index.n_vfdb
                     ELSE excluded.n_vfdb END,
                 n_plasmid=CASE
                     WHEN ? THEN 0
                     WHEN ? THEN excluded.n_plasmid
                     WHEN strain_genotype_index.n_plasmid IS NOT NULL
                      AND strain_genotype_index.n_plasmid > excluded.n_plasmid
                     THEN strain_genotype_index.n_plasmid
                     ELSE excluded.n_plasmid END,
                 owner_user_id=CASE WHEN ?
                     THEN excluded.owner_user_id
                     ELSE strain_genotype_index.owner_user_id END,
                 prelim=0,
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
                extracted["species"],
                extracted["serotype"],
                extracted["serotype_method"],
                extracted["mlst_scheme"],
                extracted["mlst_st"],
                json.dumps(extracted["plasmid_types"] or []),
                object_id,
                analysis_date,
                pipeline_version,
                now,
                specimen_id or None,
                isolate_id or None,
                metrics.get("genome_size"),
                metrics.get("contigs"),
                metrics.get("gc_pct"),
                int(n_card),
                int(n_vfdb),
                int(n_plasmid),
                owner_user_id or None,
                norm_qc_status,
                checkm2_completeness,
                checkm2_contamination,
                qc_reasons_json,
                1 if owner_authoritative else 0,
                qc_blocked_flag,
                card_auth_flag,
                qc_blocked_flag,
                vfdb_auth_flag,
                qc_blocked_flag,
                plasmid_auth_flag,
                1 if owner_authoritative else 0,
                qc_provided,
                qc_provided,
                qc_provided,
                qc_provided,
            ),
        )
        self._replace_genes_no_commit(strain_id, genes)

    def _run_started_at_map(self) -> dict[str, str]:
        runs_db = self._db_path.parent / "runs.sqlite"
        if not runs_db.is_file():
            return {}
        try:
            with sqlite_session(
                runs_db,
                timeout=30.0,
                wal=False,
                foreign_keys=False,
                row_factory=False,
                read_only=True,
            ) as conn:
                rows = conn.execute(
                    "SELECT run_id, started_at FROM analysis_runs"
                ).fetchall()
        except sqlite3.Error:
            return {}
        return {str(r[0]): str(r[1] or "") for r in rows}

    @staticmethod
    def _genotype_view_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
        """兼容完整 summary-only payload：顶层扁平分型缺失时从 summary.steps 回退。"""
        summary = payload.get("summary")
        steps = summary.get("steps") if isinstance(summary, dict) else None
        if not isinstance(steps, dict):
            return payload
        view = dict(payload)
        if not view.get("species_verdict"):
            sp = steps.get("species")
            if isinstance(sp, dict):
                view["species_verdict"] = sp.get("verdict") or sp.get("species") or ""
            elif sp:
                view["species_verdict"] = str(sp)
        if not view.get("serotype"):
            view["serotype"] = steps.get("serotype") or {}
        if not view.get("mlst"):
            view["mlst"] = steps.get("mlst") or ""
        if not view.get("amr"):
            view["amr"] = steps.get("amr") or {}
        if not view.get("virulence"):
            view["virulence"] = steps.get("virulence") or {}
        if not view.get("dec"):
            view["dec"] = steps.get("dec") or {}
        if not view.get("plasmid"):
            view["plasmid"] = steps.get("plasmid") or {}
        return view

    @staticmethod
    def _summary_metrics_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
        summary = payload.get("summary")
        steps: Any = None
        if isinstance(summary, dict):
            raw_steps = summary.get("steps")
            if isinstance(raw_steps, dict):
                steps = raw_steps
            elif summary:
                steps = summary
        elif isinstance(payload.get("steps"), dict):
            steps = payload["steps"]
        if not isinstance(steps, dict):
            return {}
        try:
            view = SummaryView.from_payload({"steps": steps})
        except (TypeError, ValueError):
            return {}
        return {
            "genome_size": view.genome_size,
            "contigs": view.contig_count,
            "gc_pct": view.gc_percent,
        }

    @staticmethod
    def _fetch_data_db_owners(
        data_db: Path,
        isolate_ids: set[str],
        specimen_ids: set[str],
    ) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
        isolates_map: dict[str, tuple[str, str]] = {}
        specimens_map: dict[str, str] = {}
        with _ro_snapshot(data_db) as conn:
            for chunk in _chunked(sorted(isolate_ids)):
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT isolate_id, specimen_id, owner_user_id FROM isolates"  # noqa: S608 — IN 占位符数量由列表长度决定
                    f" WHERE isolate_id IN ({marks})",
                    tuple(chunk),
                ).fetchall():
                    db_spec = str(row["specimen_id"] or "")
                    db_owner = str(row["owner_user_id"] or "")
                    isolates_map[str(row["isolate_id"])] = (db_spec, db_owner)
                    if db_spec:
                        specimen_ids.add(db_spec)
            for chunk in _chunked(sorted(specimen_ids)):
                marks = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT specimen_id, owner_user_id FROM specimens"  # noqa: S608 — IN 占位符数量由列表长度决定
                    f" WHERE specimen_id IN ({marks})",
                    tuple(chunk),
                ).fetchall():
                    specimens_map[str(row["specimen_id"])] = str(
                        row["owner_user_id"] or ""
                    )
        return isolates_map, specimens_map

    def _preload_rebuild_identity(
        self,
        strain_ids: list[str],
        existing_map: dict[str, sqlite3.Row],
    ) -> tuple[
        dict[str, dict[str, str]],
        bool,
        dict[str, tuple[str, str]],
        dict[str, str],
        dict[str, str],
    ]:
        """一次性批量加载 samples.tsv 与 data/bacmap.sqlite 的身份/归属表。

        身份冲突（``IdentityConflictError``）必须向上抛出，绝不静默降级为空映射。
        """
        from bacmap.store.catalog import IdentityConflictError, identity_index

        home = self._db_path.parent
        try:
            identity_map = identity_index(home)
        except IdentityConflictError:
            raise
        except (OSError, sqlite3.Error):
            identity_map = {}

        isolate_ids: set[str] = set()
        specimen_ids: set[str] = set()
        for strain_id in strain_ids:
            existing = existing_map.get(strain_id)
            iso = str(existing["isolate_id"] or "") if existing is not None else ""
            spec = str(existing["specimen_id"] or "") if existing is not None else ""
            mapped = identity_map.get(strain_id)
            if mapped is not None:
                iso = str(mapped.get("isolate_id") or "") or iso
                spec = str(mapped.get("specimen_id") or "") or spec
            if not iso and not spec:
                iso = strain_id
            if iso:
                isolate_ids.add(iso)
            if spec:
                specimen_ids.add(spec)

        isolate_tsv_specimens = _isolate_tsv_specimens_from_map(
            identity_map,
            target_isolates=isolate_ids,
            strict=True,
        )
        specimen_ids.update(isolate_tsv_specimens.values())

        data_db = home / "data" / "bacmap.sqlite"
        if not data_db.is_file():
            return identity_map, False, {}, {}, isolate_tsv_specimens

        isolates_map, specimens_map = self._fetch_data_db_owners(
            data_db, isolate_ids, specimen_ids
        )
        return (
            identity_map,
            True,
            isolates_map,
            specimens_map,
            isolate_tsv_specimens,
        )

    def _resolve_rebuild_identity(
        self,
        strain_id: str,
        existing: sqlite3.Row | None,
        *,
        preloaded: tuple[
            dict[str, dict[str, str]],
            bool,
            dict[str, tuple[str, str]],
            dict[str, str],
            dict[str, str],
        ]
        | None = None,
    ) -> tuple[str | None, str | None, str | None, bool]:
        """从 samples.tsv/data 库身份链还原身份与 owner。

        返回 ``(specimen_id, isolate_id, owner_user_id, owner_authoritative)``。
        data 库不存在时 owner 不可判定，保留既有行值。
        """
        existing_specimen = (
            str(existing["specimen_id"] or "") if existing is not None else ""
        )
        existing_isolate = (
            str(existing["isolate_id"] or "") if existing is not None else ""
        )
        existing_owner = (
            str(existing["owner_user_id"] or "") if existing is not None else ""
        )
        if preloaded is None:
            preloaded = self._preload_rebuild_identity(
                [strain_id],
                {strain_id: existing} if existing is not None else {},
            )
        (
            identity_map,
            has_data_db,
            isolates_map,
            specimens_map,
            isolate_tsv_specimens,
        ) = preloaded

        from bacmap.store.catalog import IdentityConflictError

        specimen_id = existing_specimen
        isolate_id = existing_isolate
        tsv_specimen = ""
        mapped = identity_map.get(strain_id)
        if mapped is not None:
            if str(mapped.get("isolate_id") or ""):
                isolate_id = str(mapped["isolate_id"])
            if str(mapped.get("specimen_id") or ""):
                tsv_specimen = str(mapped["specimen_id"])
                specimen_id = tsv_specimen
        if not isolate_id and not specimen_id:
            isolate_id = strain_id
        if isolate_id:
            iso_tsv_spec = isolate_tsv_specimens.get(isolate_id, "")
            if iso_tsv_spec:
                if tsv_specimen and tsv_specimen != iso_tsv_spec:
                    raise IdentityConflictError(
                        f"conflicting specimen link for isolate {isolate_id!r}: "
                        f"library={tsv_specimen!r}, samples.tsv={iso_tsv_spec!r}"
                    )
                tsv_specimen = iso_tsv_spec
                specimen_id = iso_tsv_spec

        if not has_data_db:
            return (
                specimen_id or None,
                isolate_id or None,
                existing_owner or None,
                False,
            )
        iso_owner = ""
        spec_owner = ""
        if isolate_id and isolate_id in isolates_map:
            db_specimen, iso_owner = isolates_map[isolate_id]
            if tsv_specimen and db_specimen and tsv_specimen != db_specimen:
                raise IdentityConflictError(
                    f"conflicting specimen link for isolate {isolate_id!r}: "
                    f"samples.tsv={tsv_specimen!r}, isolates={db_specimen!r}"
                )
            specimen_id = db_specimen or (
                tsv_specimen if tsv_specimen in specimens_map else ""
            )
        if specimen_id:
            if specimen_id in specimens_map:
                spec_owner = specimens_map[specimen_id]
            else:
                # specimens 行已删除：清理陈旧的 specimen_id
                specimen_id = ""
        owner = (spec_owner or iso_owner) or None
        return specimen_id or None, isolate_id or None, owner, True

    def rebuild_from_gom(self, gom_conn: sqlite3.Connection) -> int:
        """从 GOM 单样本分析对象确定性重建结果投影（单事务、幂等）。

        每个 strain 只取运行开始时间（runs.sqlite started_at，回退对象 created_at）
        最新的一条；重建补齐组装指标/基因计数/身份与 owner，并保留既有行中无法
        由 GOM 推导的字段（如非零历史计数）。旧索引行不在 GOM 中则删除。
        """
        started_map = self._run_started_at_map()
        with self._immediate():
            rows = gom_conn.execute(
                """SELECT g.object_id, g.strain_id, g.organism, g.payload_json,
                          g.created_at, g.pipeline_version, g.version
                   FROM genome_objects g
                   INNER JOIN (
                       SELECT object_id, MAX(version) AS max_v
                       FROM genome_objects WHERE object_type = 'analysis'
                       GROUP BY object_id
                   ) latest ON g.object_id = latest.object_id
                            AND g.version = latest.max_v
                   WHERE g.object_type = 'analysis'
                     AND g.strain_id NOT LIKE 'cohort:%'
                   ORDER BY g.strain_id ASC, g.object_id ASC, g.version ASC"""
            ).fetchall()

            selected: dict[
                str, tuple[tuple[Any, ...], sqlite3.Row, dict[str, Any], str]
            ] = {}
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                strain_id = str(row["strain_id"])
                if not strain_id or strain_id.startswith("cohort:"):
                    continue
                # 仅纳入单样本分析对象；逐样本 cgmlst_profile / 队列对象（可能同 strain_id）
                # 不得污染特征索引。
                if payload.get("analysis_type") not in (None, "sample_analysis"):
                    continue
                run_id = str(payload.get("run_id") or "")
                summary = payload.get("summary")
                if not run_id and isinstance(summary, dict):
                    run_id = str(summary.get("run_id") or "")
                started_at = started_map.get(run_id, "") if run_id else ""
                if not started_at:
                    started_at = str(
                        payload.get("run_started_at")
                        or payload.get("started_at")
                        or ""
                    )
                created_at = str(row["created_at"] or "")
                effective = started_at or created_at
                sort_key = (
                    _parse_iso_epoch(effective),
                    effective,
                    run_id,
                    str(row["object_id"]),
                    int(row["version"]),
                )
                current = selected.get(strain_id)
                if current is None or sort_key > current[0]:
                    analysis_date = started_at or created_at
                    selected[strain_id] = (sort_key, row, payload, analysis_date)

            existing_map: dict[str, sqlite3.Row] = {
                str(r["strain_id"]): r
                for r in self._conn.execute(
                    "SELECT * FROM strain_genotype_index"
                ).fetchall()
            }
            sorted_ids = sorted(selected)
            preloaded = self._preload_rebuild_identity(sorted_ids, existing_map)

            kept: set[str] = set()
            for strain_id in sorted_ids:
                _key, row, payload, analysis_date = selected[strain_id]
                kept.add(strain_id)
                extracted = _extract_genotype(
                    self._genotype_view_from_payload(payload)
                )
                metrics = self._summary_metrics_from_payload(payload)
                existing = existing_map.get(strain_id)
                specimen_id, isolate_id, owner, owner_auth = (
                    self._resolve_rebuild_identity(
                        strain_id, existing, preloaded=preloaded
                    )
                )
                from bacmap.core.analysis.genome_qc import (
                    extract_genome_qc_from_summary,
                    is_red_genome_summary,
                )

                summary_obj = payload.get("summary")
                summary_steps = (
                    summary_obj.get("steps") if isinstance(summary_obj, dict) else None
                )
                has_summary_amr = isinstance(summary_steps, dict) and isinstance(
                    summary_steps.get("amr"), dict
                )
                has_summary_vir = isinstance(summary_steps, dict) and isinstance(
                    summary_steps.get("virulence"), dict
                )
                has_summary_plasmid = isinstance(summary_steps, dict) and isinstance(
                    summary_steps.get("plasmid"), dict
                )
                is_new_object = (
                    existing is not None
                    and bool(existing["object_id"])
                    and str(existing["object_id"]) != str(row["object_id"])
                )
                has_top_amr = isinstance(payload.get("amr"), dict)
                has_top_vir = isinstance(payload.get("virulence"), dict)
                has_top_plasmid = isinstance(payload.get("plasmid"), dict)
                gqc = (
                    extract_genome_qc_from_summary(summary_obj)
                    if isinstance(summary_obj, dict)
                    else None
                )
                if gqc is None:
                    gqc = extract_genome_qc_from_summary(payload)
                qc_blocked = (
                    bool(payload.get("qc_blocked"))
                    or (isinstance(summary_obj, dict) and is_red_genome_summary(summary_obj))
                    or (gqc is not None and gqc.status == "red")
                )
                self._upsert_genotype_preserve_metadata_no_commit(
                    strain_id=strain_id,
                    organism="" if qc_blocked else (row["organism"] or ""),
                    extracted=(
                        {
                            "species": "",
                            "serotype": "",
                            "serotype_method": "",
                            "mlst_scheme": "",
                            "mlst_st": "",
                            "plasmid_types": [],
                            "amr_genes": [],
                        }
                        if qc_blocked
                        else extracted
                    ),
                    object_id=row["object_id"],
                    analysis_date=analysis_date,
                    pipeline_version=row["pipeline_version"] or "",
                    metrics=metrics,
                    specimen_id=specimen_id,
                    isolate_id=isolate_id,
                    owner_user_id=owner,
                    owner_authoritative=owner_auth,
                    qc_blocked=qc_blocked,
                    qc_authoritative=True,
                    qc_status=(
                        gqc.status if gqc is not None else ("red" if qc_blocked else None)
                    ),
                    checkm2_completeness=gqc.completeness if gqc is not None else None,
                    checkm2_contamination=gqc.contamination if gqc is not None else None,
                    qc_reasons=list(gqc.reasons) if gqc is not None else [],
                    card_authoritative=has_summary_amr or (is_new_object and has_top_amr),
                    vfdb_authoritative=(
                        has_summary_amr
                        or has_summary_vir
                        or (is_new_object and (has_top_amr or has_top_vir))
                    ),
                    plasmid_authoritative=(
                        has_summary_plasmid or (is_new_object and has_top_plasmid)
                    ),
                )
            for stale in sorted(set(existing_map) - kept):
                self._conn.execute(
                    "DELETE FROM strain_amr_genes WHERE strain_id = ?", (stale,)
                )
                self._conn.execute(
                    "DELETE FROM strain_genotype_index WHERE strain_id = ?", (stale,)
                )
        return len(selected)

    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            conn.close()
            del self._conn  # 幂等关闭：再次 close 时 getattr 取不到即跳过

    def __enter__(self) -> StrainGenotypeIndex:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()


def red_strain_ids(
    home: Path | str,
    candidate_ids: Iterable[str] | None = None,
) -> set[str]:
    """返回 ``gom.sqlite::strain_genotype_index`` 中被 CheckM2 判为红色的菌株/样本 ID 集合。

    同时匹配 ``strain_id`` 与 ``isolate_id``；库缺失或旧库尚无 ``qc_status`` 列时返回空集。
    """
    db = Path(home) / "gom.sqlite"
    if not db.is_file():
        return set()
    wanted = {str(x).strip() for x in (candidate_ids or ()) if str(x).strip()}
    try:
        with sqlite_session(
            db,
            timeout=10.0,
            wal=False,
            foreign_keys=False,
            row_factory=True,
            read_only=True,
        ) as conn:
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(strain_genotype_index)").fetchall()
            }
            if "qc_status" not in cols:
                return set()
            has_iso = "isolate_id" in cols
            select_sql = (
                "SELECT strain_id, isolate_id FROM strain_genotype_index"
                if has_iso
                else "SELECT strain_id FROM strain_genotype_index"
            )
            rows = conn.execute(
                select_sql + " WHERE LOWER(TRIM(COALESCE(qc_status, ''))) = 'red'"
            ).fetchall()
    except sqlite3.Error:
        return set()
    out: set[str] = set()
    for row in rows:
        sid = str(row["strain_id"] or "").strip()
        iso = str(row["isolate_id"] or "").strip() if has_iso else ""
        if not wanted:
            if sid:
                out.add(sid)
            if iso:
                out.add(iso)
        else:
            if sid and sid in wanted:
                out.add(sid)
            if iso and iso in wanted:
                out.add(iso)
    return out


def _parse_iso_epoch(value: Any) -> float:
    text = str(value or "").strip()
    if not text:
        return float("-inf")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _extract_serotype(payload: dict[str, Any]) -> tuple[str, str]:
    """血清型 (值, 方法)：统一 value 优先，其次 SISTR，最后回退 DEC 主血清型。"""
    serotype_val = ""
    serotype_method = ""
    serotype_data = payload.get("serotype", {})
    if isinstance(serotype_data, str):
        serotype_val = serotype_data
    elif isinstance(serotype_data, dict):
        # gspec shi_sero / sinh_sero 等统一写入 value+method；旧 summary 只有 sistr。
        serotype_val = str(serotype_data.get("value") or "").strip()
        if serotype_val and serotype_val != "N/A":
            serotype_method = str(serotype_data.get("method") or "gspec")
        else:
            sistr = str(serotype_data.get("sistr") or "").strip()
            if sistr and sistr != "N/A":
                serotype_val = sistr
                serotype_method = "SISTR"
    if not serotype_val or serotype_val == "N/A":
        dec = payload.get("dec", {})
        if isinstance(dec, dict):
            primary = str(dec.get("primary_serotype") or "").strip()
            method = str(dec.get("serotype_method") or "").strip()
            if primary and primary not in ("N/A", "-:-", "Undetermined"):
                serotype_val = primary
                serotype_method = method
    return serotype_val, serotype_method


def _extract_mlst(payload: dict[str, Any]) -> tuple[str, str]:
    """MLST (scheme, ST)：归一 JSON/dict 或旧 TSV 串经 parse_mlst 统一。"""
    mlst_scheme = ""
    mlst_st = ""
    mlst_raw = payload.get("mlst", "")
    if mlst_raw:
        parsed = parse_mlst(mlst_raw)
        mlst_scheme = str(parsed.get("scheme") or parsed["alleles"].get("scheme", ""))
        raw_st = parsed["st"]
        if raw_st and raw_st not in ("N/A", "-", ""):
            mlst_st = f"ST{raw_st}" if not raw_st.upper().startswith("ST") else raw_st
    return mlst_scheme, mlst_st


def extract_gene_hits(amr_data: Any) -> list[dict[str, Any]]:
    """summary 的 amr/virulence 段 → 归一基因命中（含覆盖率/一致度/产物）。

    兼容通用面板 ``databases`` 映射与旧固定键（abricate_card/abricate_vfdb/
    victors/gspec_ncbi/amrfinderplus），数据库标签统一归一。
    """
    amr_genes: list[dict[str, Any]] = []
    if not isinstance(amr_data, dict):
        return amr_genes
    databases = amr_data.get("databases")
    if not isinstance(databases, dict):
        databases = {}
    seen: set[tuple[str, str]] = set()
    for db_label, hits in databases.items():
        _append_gene_hits(amr_genes, str(db_label), hits, seen)
    legacy_keys = (
        ("abricate_card", "card"),
        ("abricate_vfdb", "vfdb"),
        ("victors", "victors"),
        ("gspec_ncbi", "ncbi"),
        ("amrfinderplus", _AMRFINDER_LABEL),
        ("amrfinder", _AMRFINDER_LABEL),
    )
    for db_name, label in legacy_keys:
        _append_gene_hits(amr_genes, label, amr_data.get(db_name, []), seen)
    return amr_genes


def _extract_amr_genes(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """基因命中（CARD/VFDB/Victors/NCBI/MEGARes/…；含覆盖率/一致度/产物）。"""
    hits = extract_gene_hits(payload.get("amr", {}))
    vir = payload.get("virulence")
    if isinstance(vir, dict):
        seen = {(h["gene"], h["database"]) for h in hits}
        for hit in extract_gene_hits(vir):
            key = (hit["gene"], hit["database"])
            if key not in seen:
                seen.add(key)
                hits.append(hit)
    return hits


def _append_gene_hits(
    out: list[dict[str, Any]],
    db_label: str,
    hits: Any,
    seen: set[tuple[str, str]] | None = None,
) -> None:
    if not isinstance(hits, list):
        return
    normalized_label = normalize_gene_database(db_label)
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        gene = str(hit.get("GENE") or hit.get("Gene symbol") or "").strip()
        if not gene:
            continue
        key = (gene, normalized_label)
        if seen is not None:
            if key in seen:
                continue
            seen.add(key)
        out.append(
            {
                "gene": gene,
                "database": normalized_label,
                "coverage": _safe_float(
                    hit.get("%COVERAGE")
                    or hit.get("% Coverage of reference sequence")
                    or 0
                ),
                "identity": _safe_float(
                    hit.get("%IDENTITY")
                    or hit.get("% Identity to reference sequence")
                    or 0
                ),
                "product": hit.get("PRODUCT") or hit.get("Description", ""),
            }
        )


def _extract_plasmid_types(payload: dict[str, Any]) -> list[str]:
    """质粒复制子类型（plasmidfinder 与 v1.10.72 plasmid.databases 命中基因名）。"""
    plasmid_types: list[str] = []
    seen: set[str] = set()
    plasmid_data = payload.get("plasmid", {})
    if isinstance(plasmid_data, dict):
        hit_lists: list[Any] = [plasmid_data.get("plasmidfinder", [])]
        databases = plasmid_data.get("databases")
        if isinstance(databases, dict):
            hit_lists.extend(databases.values())
        for hits in hit_lists:
            if isinstance(hits, list):
                for hit in hits:
                    if isinstance(hit, dict):
                        gene = str(hit.get("GENE") or hit.get("gene") or "").strip()
                        if gene and gene not in seen:
                            seen.add(gene)
                            plasmid_types.append(gene)
    return plasmid_types


def _extract_genotype(payload: dict[str, Any]) -> dict[str, Any]:
    """summary payload → 索引列（各字段提取器单独可测）。"""
    serotype_val, serotype_method = _extract_serotype(payload)
    mlst_scheme, mlst_st = _extract_mlst(payload)
    return {
        "species": payload.get("species_verdict", ""),
        "serotype": serotype_val,
        "serotype_method": serotype_method,
        "mlst_scheme": mlst_scheme,
        "mlst_st": mlst_st,
        "amr_genes": _extract_amr_genes(payload),
        "plasmid_types": _extract_plasmid_types(payload),
    }
