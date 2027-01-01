"""Read/query, aggregation, pagination, and similarity search mixin."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, ClassVar

from bacmap.store._strain_extract import (
    GenotypeMatch,
    _chunked,
    _escape_like,
    gene_database_category,
)


class _StrainQueryMixin:
    """SQL search, server-side pagination, summaries, and similarity queries."""

    _conn: sqlite3.Connection

    def sync_owners_from_data_db(self) -> int:
        raise NotImplementedError

    def _sync_owner_for_strain(self, strain_id: str) -> int:
        raise NotImplementedError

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
        raw_qc_status = (
            str(row["qc_status"] or "").strip().lower() if "qc_status" in keys else ""
        )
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
        ids = list(
            dict.fromkeys(
                str(item["sample_id"]) for item in items if item.get("sample_id")
            )
        )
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
            item["plasmids"] = (
                sorted({str(p) for p in plasmids if str(p).strip()})
                if isinstance(plasmids, list)
                else []
            )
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
