"""Deterministic GOM projection rebuild mixin and red-QC lookup helper."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bacmap.store._sqlite import sqlite_session
from bacmap.store._strain_extract import (
    _chunked,
    _extract_genotype,
    _genotype_view_from_payload,
    _parse_iso_epoch,
    _summary_metrics_from_payload,
    gene_database_category,
)
from bacmap.store._strain_owners import (
    _isolate_tsv_specimens_from_map,
    _ro_snapshot,
)


class _StrainRebuildMixin:
    """Single-transaction idempotent rebuild of ``strain_genotype_index`` from GOM."""

    _db_path: Path
    _conn: sqlite3.Connection

    def _immediate(self) -> AbstractContextManager[None]:
        raise NotImplementedError

    def _replace_genes_no_commit(
        self, strain_id: str, amr_genes: list[dict[str, Any]] | None
    ) -> None:
        raise NotImplementedError

    def _open_ro_snapshot(
        self, db_path: Path, *, timeout: float = 30.0
    ) -> AbstractContextManager[sqlite3.Connection]:
        return _ro_snapshot(db_path, timeout=timeout)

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
        return _genotype_view_from_payload(payload)

    @staticmethod
    def _summary_metrics_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
        return _summary_metrics_from_payload(payload)

    def _fetch_data_db_owners(
        self,
        data_db: Path,
        isolate_ids: set[str],
        specimen_ids: set[str],
    ) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
        isolates_map: dict[str, tuple[str, str]] = {}
        specimens_map: dict[str, str] = {}
        with self._open_ro_snapshot(data_db) as conn:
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
        """一次性批量加载 samples.tsv 与 data/bacmap.sqlite 的身份/归属表。"""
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
        """从 samples.tsv/data 库身份链还原身份与 owner。"""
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
                specimen_id = ""
        owner = (spec_owner or iso_owner) or None
        return specimen_id or None, isolate_id or None, owner, True

    def rebuild_from_gom(self, gom_conn: sqlite3.Connection) -> int:
        """从 GOM 单样本分析对象确定性重建结果投影（单事务、幂等）。"""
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
                    or (
                        isinstance(summary_obj, dict)
                        and is_red_genome_summary(summary_obj)
                    )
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
