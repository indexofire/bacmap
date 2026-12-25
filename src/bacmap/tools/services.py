"""Service-backed tool handlers.

Covers bio_query_metadata, bio_query_lab_results, bio_snp_tree,
bio_search_samples, bio_describe_schema, bio_cgmlst, bio_compare_runs.
These talk to the SQLite GOM/runs databases and baseline store (lazy imports).
Also retains the retired, unregistered legacy write helpers (``add_metadata`` /
``add_lab_result``); they are deliberately not exported from ``bacmap.tools``
or registered in any MCP/chat surface — writes go through the task/plan layer.
All handlers return JSON strings. Errors are {"error": "..."}.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any

from bacmap.config import BACMAP_HOME as _BACMAP_HOME
from bacmap.config import DATA_DIR as _DATA_DIR
from bacmap.config import DEPLOYED_WORKFLOWS_DIR as _DEPLOYED_WORKFLOWS_DIR
from bacmap.config import GOM_DB as _GOM_DB
from bacmap.config import REFS_DIR as _REFS_DIR
from bacmap.config import RUNS_DB as _RUNS_DB
from bacmap.core.analysis.cgmlst_projection import (
    CgmlstThresholds,
    load_thresholds_from_config,
    project_sample,
)
from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.utils import parse_cgmlst_profile, parse_mlst

from ._common import (
    _DEFAULT_DB_PATH,
    _RESULTS_DIR,
    _validate_sample_id,
    logger,
    tool_handler,
)

# Shigella shares the ecoli_2 scheme with E. coli and cannot be distinguished
# by scheme alone; we resolve to ECO so ecoli thresholds apply. The
# project_sample S. sonnei caveat therefore only fires for samples whose
# species is set to "Shigella" elsewhere (out of scheme-driven scope here).
_CGMLST_SCHEME_CODE: dict[str, str] = {
    "senterica_2": "SAL",
    "ecoli_2": "ECO",
    "vparahaemolyticus_3": "VPA",
}


def _cgmlst_scheme_code(scheme: str) -> str:
    """Resolve cgMLST scheme name to canonical pathogen code (incl. registry schemes)."""
    if scheme in _CGMLST_SCHEME_CODE:
        return _CGMLST_SCHEME_CODE[scheme]
    if not scheme:
        return ""
    try:
        from bacmap.core.pathogen_registry import load_registry

        for code, spec in load_registry().pathogens.items():
            if spec.cgmlst_scheme == scheme:
                return code
    except Exception:
        logger.debug("registry cgmlst scheme lookup failed for %s", scheme, exc_info=True)
    return ""


def _latest_analysis_payloads(
    db_path: Path,
    *,
    strain_id: str | None = None,
    strain_like: str | None = None,
) -> list[tuple[str, int, dict[str, Any]]]:
    """Latest version per ANALYSIS object (newest first), filtered in SQL.

    Avoids loading/paginating every analysis object into Python for targeted
    tool lookups (SNP cohort / cgMLST profile / run summary).
    """
    from bacmap.store.genome_object_service import ensure_gom_schema

    ensure_gom_schema(db_path)
    clauses = ["g.object_type = 'analysis'"]
    params: list[Any] = []
    if strain_id is not None:
        clauses.append("g.strain_id = ?")
        params.append(strain_id)
    if strain_like is not None:
        clauses.append("g.strain_id LIKE ?")
        params.append(strain_like)
    sql = (
        "SELECT g.object_id, g.version, g.payload_json FROM genome_objects g "  # noqa: S608
        f"WHERE {' AND '.join(clauses)} "
        "AND g.version = (SELECT MAX(g2.version) FROM genome_objects g2 "
        "WHERE g2.object_id = g.object_id) "
        "ORDER BY g.created_at DESC"
    )
    with closing(sqlite3.connect(str(db_path))) as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    out: list[tuple[str, int, dict[str, Any]]] = []
    for object_id, version, payload_json in rows:
        payload = json.loads(payload_json)
        if not isinstance(payload, dict):
            continue
        clean = {
            str(k): v for k, v in payload.items() if not str(k).startswith("__gom_")
        }
        out.append((str(object_id), int(version), clean))
    return out


@tool_handler
def query_metadata(args: dict[str, Any], **kwargs: Any) -> str:
    """Query strain background metadata."""
    db_path = _DEFAULT_DB_PATH
    if not db_path.exists():
        return json.dumps({"error": "Database not found. Run analysis first."})

    from bacmap.store.strain_metadata import StrainMetadataService

    strain_id = args.get("strain_id")
    search_kwargs = {}
    for key in (
        "province",
        "outbreak_id",
        "sample_source",
        "isolation_date_from",
        "isolation_date_to",
    ):
        val = args.get(key)
        if val:
            search_kwargs[key] = val

    with StrainMetadataService(db_path) as svc:
        if strain_id:
            meta = svc.get(strain_id)
            if not meta:
                return json.dumps({"error": f"Strain {strain_id} not found"})
            return json.dumps(meta.to_dict(), ensure_ascii=False)
        results = svc.search(**search_kwargs) if search_kwargs else svc.list_all()
        return json.dumps(
            {"count": len(results), "results": [m.to_dict() for m in results]},
            ensure_ascii=False,
        )
# Retired legacy write handler: kept only for direct service tests; never
# registered in bacmap.tools/MCP/chat (writes go through the task layer).
@tool_handler
def add_metadata(args: dict[str, Any], **kwargs: Any) -> str:
    """Add or update strain background metadata."""
    strain_id = args.get("strain_id", "")
    data = args.get("data", {})

    if not strain_id:
        return json.dumps({"error": "strain_id is required"})
    if not data or not isinstance(data, dict):
        return json.dumps({"error": "data dict is required"})

    db_path = _DEFAULT_DB_PATH

    from bacmap.store.strain_metadata import StrainMetadataService

    with StrainMetadataService(db_path) as svc:
        meta = svc.upsert(strain_id, data)
        return json.dumps(
            {
                "strain_id": strain_id,
                "status": "saved",
                "data": meta.to_dict(),
            },
            ensure_ascii=False,
        )
@tool_handler
def query_lab_results(args: dict[str, Any], **kwargs: Any) -> str:
    """Query wet lab experiment results."""
    db_path = _DEFAULT_DB_PATH
    if not db_path.exists():
        return json.dumps({"error": "Database not found."})

    from bacmap.store.lab_results import LabResultService

    sample_id = args.get("sample_id", "")
    category = args.get("category", "")
    interpretation = args.get("interpretation", "")
    test_name = args.get("test_name", "")
    result = args.get("result", "")

    with LabResultService(db_path) as svc:
        if sample_id and not any([interpretation, test_name, result]):
            results = svc.get_by_strain(sample_id, category=category or None)
        elif any([sample_id, category, interpretation, test_name, result]):
            search_kwargs: dict[str, Any] = {}
            if sample_id:
                search_kwargs["strain_ids"] = [sample_id]
            if category:
                search_kwargs["category"] = category
            if interpretation:
                search_kwargs["interpretation"] = interpretation
            if test_name:
                search_kwargs["test_name"] = test_name
            if result:
                search_kwargs["result"] = result
            results = svc.search(**search_kwargs)
        else:
            results = svc.search(limit=200)

        return json.dumps(
            {"count": len(results), "results": [r.to_dict() for r in results]},
            ensure_ascii=False,
        )
# Retired legacy write handler: kept only for direct service tests; never
# registered in bacmap.tools/MCP/chat (writes go through the task layer).
@tool_handler
def add_lab_result(args: dict[str, Any], **kwargs: Any) -> str:
    """Record a wet lab experiment result."""
    strain_id = args.get("strain_id", "")
    category = args.get("category", "")
    test_name = args.get("test_name", "")
    result = args.get("result", "")

    if not all([strain_id, category, test_name, result]):
        return json.dumps({"error": "strain_id, category, test_name, result are required"})

    db_path = _DEFAULT_DB_PATH

    from bacmap.store.lab_results import LabResultService

    optional = {}
    for key in (
        "interpretation",
        "method",
        "unit",
        "standard",
        "tested_date",
        "tested_by",
        "lab",
    ):
        val = args.get(key)
        if val:
            optional[key] = val

    with LabResultService(db_path) as svc:
        lr = svc.add(strain_id, category, test_name, result, **optional)
        return json.dumps(
            {
                "status": "saved",
                "id": lr.id,
                "strain_id": strain_id,
                "category": category,
                "test_name": test_name,
                "result": result,
            },
            ensure_ascii=False,
        )
@tool_handler
def snp_tree(args: dict[str, Any], **kwargs: Any) -> str:
    """Retrieve cohort-level SNP phylogenetic tree and distance matrix."""
    db_path = _GOM_DB
    if db_path.exists():
        try:
            cohort_rows = _latest_analysis_payloads(db_path, strain_like="cohort:%-snp")
            if cohort_rows:
                # 已按 created_at DESC 排序：首个即最新（此前 max(version)
                # 跨 object_id 比较无意义，只是碰巧与排序结果一致）。
                object_id, version, payload = cohort_rows[0]
                defaults: dict[str, Any] = {
                    "analysis_type": None, "samples": [], "n_samples": 0,
                    "n_snp_sites": 0, "missing_rate": 0,
                    "tree_newick": "", "pairwise_distances": {},
                }
                result: dict[str, Any] = {
                    k: payload.get(k, d) for k, d in defaults.items()
                }
                result["source"] = "gom"
                result["object_id"] = object_id
                result["version"] = version
                return json.dumps(result, ensure_ascii=False)
        except Exception:
            logger.exception("GOM SNP lookup failed, falling back to disk")

    snp_dir = _RESULTS_DIR / "snp"
    group_jsons = (
        sorted(
            (p for p in snp_dir.glob("*/snp_summary.json") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if snp_dir.is_dir()
        else []
    )
    snp_json = group_jsons[0] if group_jsons else (snp_dir / "snp_summary.json")
    if not snp_json.exists():
        return json.dumps(
            {
                "error": "SNP tree not available. Run the SNP pipeline first "
                "(snp_calling -> joint_variant_calling -> snp_matrix -> "
                "phylo_tree -> snp_summary), then ingest via "
                "'python scripts/ingest_results.py --snp'."
            }
        )

    try:
        summary = json.loads(snp_json.read_text())
        summary["source"] = "disk"
        return json.dumps(summary, ensure_ascii=False)
    except Exception as e:
        logger.exception("snp_tree failed to read SNP summary")
        return json.dumps({"error": f"Failed to read SNP summary: {e}"})


@tool_handler
def cgmlst_traceback(args: dict[str, Any], **kwargs: Any) -> str:
    """Project a sample's cgMLST profile against the local reference library."""
    sample_id = args.get("sample_id", "")
    if not sample_id:
        return json.dumps({"error": "sample_id is required"})
    if not _validate_sample_id(str(sample_id)):
        return json.dumps({"error": f"invalid sample_id: {sample_id!r}"})

    profile_payload = _load_cgmlst_profile_payload(sample_id)
    if profile_payload is None:
        return json.dumps(
            {"error": (f"no cgmlst profile for {sample_id}, run bio_analyze_pathogen first")}
        )

    scheme = profile_payload.get("scheme", "")
    code = _cgmlst_scheme_code(scheme)
    if not code:
        return json.dumps({"error": f"unknown cgmlst scheme {scheme!r} for {sample_id}"})

    query_profile = _payload_to_cgmlst_profile(profile_payload, sample_id)

    reference = _load_reference_profiles(scheme)
    if isinstance(reference, str):
        return json.dumps({"error": reference})
    if not reference:
        return json.dumps({"error": f"cgmlst reference library is empty for scheme {scheme!r}"})

    thresholds_or_err = _load_species_thresholds(code)
    if isinstance(thresholds_or_err, str):
        return json.dumps({"error": thresholds_or_err})
    thresholds = thresholds_or_err

    try:
        result = project_sample(query_profile, reference, thresholds, species=code)
    except ValueError as e:
        return json.dumps({"error": f"projection failed: {e}"})

    payload_dict = asdict(result)
    payload_dict["source"] = "gom" if profile_payload.get("_from_gom") else "disk"
    return json.dumps(payload_dict, ensure_ascii=False)


def _load_cgmlst_profile_payload(sample_id: str) -> dict[str, Any] | None:
    if not _validate_sample_id(str(sample_id)):
        return None
    db_path = _GOM_DB
    if db_path.exists():
        try:
            for _object_id, _version, payload in _latest_analysis_payloads(
                db_path, strain_id=str(sample_id)
            ):
                if payload.get("analysis_type") == "cgmlst_profile":
                    # 同 snp_tree：排序已保证首个为最新。
                    payload["_from_gom"] = True
                    return payload
        except Exception:
            logger.exception(
                "GOM cgmlst lookup failed for %s, falling back to disk",
                sample_id,
            )

    # v1.10.26：JSON 为规范产物；旧运行目录回退 cgmlst.tsv。
    json_path = _RESULTS_DIR / sample_id / "typing" / "cgmlst.json"
    tsv_path = _RESULTS_DIR / sample_id / "typing" / "cgmlst.tsv"
    path = json_path if json_path.is_file() else tsv_path
    if not path.is_file():
        return None

    try:
        profile = parse_cgmlst_profile(path.read_text())
    except (ValueError, OSError):
        logger.exception("cgmlst profile parse failed for %s", sample_id)
        return None

    if not profile.scheme or profile.n_total == 0:
        return None

    return {
        "analysis_type": "cgmlst_profile",
        "sample_id": profile.sample_id,
        "scheme": profile.scheme,
        "st_raw": profile.st_raw,
        "alleles": dict(profile.alleles),
        "n_called": profile.n_called,
        "n_total": profile.n_total,
        "missing_loci": list(profile.missing_loci),
        "novel_loci": list(profile.novel_loci),
        "ambiguous_loci": list(profile.ambiguous_loci),
        "_from_gom": False,
    }


def _payload_to_cgmlst_profile(payload: dict[str, Any], fallback_sample_id: str) -> CgmlstProfile:
    raw_alleles = payload.get("alleles", {})
    alleles: dict[str, int | None] = {}
    for locus, allele in raw_alleles.items():
        if allele is None:
            alleles[locus] = None
        elif isinstance(allele, int):
            alleles[locus] = allele
        else:
            try:
                alleles[locus] = int(allele)
            except (TypeError, ValueError):
                alleles[locus] = None

    n_total = payload.get("n_total", len(alleles))
    n_called = payload.get("n_called", sum(1 for v in alleles.values() if v is not None))
    return CgmlstProfile(
        sample_id=payload.get("sample_id", fallback_sample_id),
        scheme=payload.get("scheme", ""),
        st_raw=payload.get("st_raw", "-"),
        alleles=alleles,
        n_called=int(n_called),
        n_total=int(n_total),
        missing_loci=list(payload.get("missing_loci", [])),
        novel_loci=list(payload.get("novel_loci", [])),
        ambiguous_loci=list(payload.get("ambiguous_loci", [])),
    )


def _load_reference_profiles(scheme: str) -> list[CgmlstProfile] | str:
    """按 **scheme** 读参考库（``<ref_dir>/cgmlst/<scheme>/``，单一实现）。"""
    from bacmap.core.analysis.cgmlst_reference import (
        load_reference_profiles as _load_ref,
    )
    from bacmap.core.analysis.cgmlst_reference import reference_profiles_path

    ref_dir = _DATA_DIR / "reference"
    profiles = _load_ref(scheme, ref_dir=ref_dir)
    if profiles is None:
        path = reference_profiles_path(scheme, ref_dir=ref_dir)
        return f"cgmlst reference library not found for scheme {scheme!r} (looked at {path})"
    return profiles


def _load_species_thresholds(species_key: str) -> CgmlstThresholds | str:
    config_path = _DEPLOYED_WORKFLOWS_DIR / "config" / "config.yaml"
    try:
        return load_thresholds_from_config(config_path, species_key)
    except (ValueError, RuntimeError, OSError):
        logger.exception("cgmlst threshold load failed for %s", species_key)
        return f"failed to load cgmlst thresholds for species {species_key!r}"


def _search_structured(
    serotype: str, mlst_st: str, amr_gene: str, organism: str, limit: int
) -> str:
    """结构化基因型检索（索引连接由 ``with`` 管理，异常路径不泄漏）。"""
    from bacmap.store.strain_index import StrainGenotypeIndex

    with StrainGenotypeIndex(_GOM_DB) as idx:
        results = idx.search(
            serotype=serotype or None,
            mlst_st=mlst_st or None,
            amr_gene=amr_gene or None,
            organism=organism or None,
            limit=limit,
        )
    return json.dumps(
        {
            "filters": {
                k: v
                for k, v in {
                    "serotype": serotype,
                    "mlst_st": mlst_st,
                    "amr_gene": amr_gene,
                    "organism": organism,
                }.items()
                if v
            },
            "count": len(results),
            "results": [
                {
                    "strain_id": m.strain_id,
                    "organism": m.organism,
                    "species": m.species,
                    "serotype": m.serotype or "N/A",
                    "mlst_st": m.mlst_st or "N/A",
                    "amr_genes": sorted(set(m.amr_genes))[:20],
                    "analysis_date": m.analysis_date,
                }
                for m in results
            ],
        },
        ensure_ascii=False,
    )


def _search_fulltext(query: str, limit: int) -> str:
    r"""GOM FTS 全文检索 + ``ST\d+`` 正则 + 血清型/AMR 逐字段归因。"""
    from bacmap.store.genome_object_service import GenomeObjectService, ObjectType

    with GenomeObjectService(_GOM_DB) as gos:
        fts_results = gos.search(query, object_type=ObjectType.ANALYSIS, limit=limit * 2)

    st_match = re.match(r"^ST\s*(\d+)$", query.strip(), re.IGNORECASE)
    st_number = st_match.group(1) if st_match else None
    query_lower = query.lower()

    matches = []
    seen = set()
    for obj in fts_results:
        if not obj.strain_id:
            continue
        if obj.strain_id in seen or obj.strain_id.startswith("cohort:"):
            continue
        seen.add(obj.strain_id)

        p = obj.payload
        sero = p.get("serotype", {})
        serovar = (
            str(sero.get("value") or sero.get("sistr") or "")
            if isinstance(sero, dict)
            else ""
        )

        mlst_raw = p.get("mlst", "")
        st_val = ""
        if mlst_raw:
            parsed_st = parse_mlst(mlst_raw)["st"]
            if parsed_st != "N/A":
                st_val = parsed_st

        from bacmap.core.utils import summary_amr_genes, summary_virulence_genes

        amr_genes = sorted(
            set(
                summary_amr_genes(p.get("amr"))
                + summary_virulence_genes(p.get("virulence"), p.get("amr"))
            )
        )

        reasons = []
        if serovar and query_lower in serovar.lower():
            reasons.append(f"serotype={serovar}")
        if st_number and st_val == st_number:
            reasons.append(f"MLST ST={st_val}")
        if any(query_lower in g.lower() for g in amr_genes):
            matched = [g for g in amr_genes if query_lower in g.lower()][:3]
            reasons.append(f"AMR: {', '.join(matched)}")
        if not reasons:
            reasons.append("full-text match")

        matches.append(
            {
                "strain_id": obj.strain_id,
                "organism": obj.organism,
                "serotype": serovar or "N/A",
                "mlst_st": f"ST{st_val}" if st_val else "N/A",
                "amr_genes": amr_genes[:20],
                "matched_fields": reasons[:3],
            }
        )

    page = matches[:limit]
    return json.dumps(
        {"query": query, "count": len(page), "total": len(matches), "results": page},
        ensure_ascii=False,
    )


def _parse_limit(args: dict[str, Any], default: int = 50) -> int:
    """``args["limit"]`` → 非负整数；非法值回退默认（两处调用共用口径）。"""
    try:
        return max(0, int(args.get("limit", default)))
    except (TypeError, ValueError):
        return default


@tool_handler
def describe_schema(args: dict[str, Any], **kwargs: Any) -> str:
    """Describe the GOM SQLite schema and results layout (schema only, no rows)."""
    from bacmap.store.schema import read_schema_snapshot

    return json.dumps(
        {
            "gom_sqlite": read_schema_snapshot(_GOM_DB),
            "results_layout": (
                "results/runs/<task_id>/<sample>/... holds one analysis run; "
                "results/<sample> is a flat alias to the latest run"
            ),
            "notes": [
                "strain_genotype_index.strain_id is the opaque sample key",
                "order by analysis_date instead of parsing ID prefixes",
                "strain_amr_genes.database separates card/vfdb/plasmid sources",
            ],
        },
        ensure_ascii=False,
    )


@tool_handler
def search_samples(args: dict[str, Any], **kwargs: Any) -> str:
    """Search ingested samples by structured genotype fields or full-text query.

    编排层：结构化字段走 ``_search_structured``，全文查询走 ``_search_fulltext``；
    未捕获异常由 ``@tool_handler`` 统一转 JSON 错误信封（不在本层重复兜底）。
    """
    query = args.get("query", "").strip()
    serotype = args.get("serotype", "").strip()
    mlst_st = args.get("mlst_st", "").strip()
    amr_gene = args.get("amr_gene", "").strip()
    organism = args.get("organism", "").strip()
    limit = _parse_limit(args)

    if not _GOM_DB.exists():
        return json.dumps(
            {"error": "GOM database not found. Run an analysis first to populate it."}
        )

    if any([serotype, mlst_st, amr_gene, organism]):
        return _search_structured(serotype, mlst_st, amr_gene, organism, limit)
    if not query:
        return json.dumps(
            {"error": "Provide at least one of: query, serotype, mlst_st, amr_gene, organism"}
        )
    return _search_fulltext(query, limit)


@tool_handler
def review_flags(args: dict[str, Any], **kwargs: Any) -> str:
    """List Layer 3 NLI Reflector audit events (nli_reflected) from the GOM.

    Human-review loop read-back: which samples were flagged by the AI
    interpretation self-check (contradiction rate, contradicted claims)."""
    db_path = _GOM_DB
    if not db_path.exists():
        return json.dumps(
            {"events": [], "note": f"GOM DB not found at {db_path}"}, ensure_ascii=False
        )

    limit = _parse_limit(args)
    try:
        from bacmap.store.genome_object_service import ensure_gom_schema

        ensure_gom_schema(db_path)
        with closing(sqlite3.connect(str(db_path))) as conn:
            rows = conn.execute(
                "SELECT object_id, event_payload, timestamp FROM events "
                "WHERE event_type = ? ORDER BY timestamp DESC LIMIT ?",
                ("nli_reflected", limit),
            ).fetchall()
            total_row = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                ("nli_reflected",),
            ).fetchone()
    except sqlite3.Error as exc:
        logger.exception("review_flags query failed")
        return json.dumps(
            {"error": f"failed to read nli_reflected events: {exc}"}, ensure_ascii=False
        )

    events: list[dict[str, Any]] = []
    for object_id, payload_text, timestamp in rows:
        try:
            payload = json.loads(payload_text)
        except ValueError:
            logger.warning("review_flags: skipping malformed event payload for %s", object_id)
            continue
        if not isinstance(payload, dict):
            continue
        events.append(
            {
                # payload 先展开，timestamp/object_id 保持权威不被覆盖
                **payload,
                "timestamp": timestamp,
                "object_id": object_id,
            }
        )
    total = int(total_row[0]) if total_row else 0
    return json.dumps({"events": events, "total": total}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# bio_inspect_dataset —— 沙箱数据集登记查看（A/B，ADR-11）
# ---------------------------------------------------------------------------


@tool_handler
def inspect_dataset(args: dict[str, Any], **kwargs: Any) -> str:
    """列出/查看已登记的可沙箱访问数据集（零拷贝，SHA256 证据链）。"""
    dataset_id = str(args.get("dataset_id", "")).strip()
    verify = bool(args.get("verify", False))
    db_path = _GOM_DB
    if not db_path.is_file():
        if dataset_id:
            return json.dumps(
                {"error": f"unknown dataset: {dataset_id}"}, ensure_ascii=False
            )
        return json.dumps(
            {"count": 0, "datasets": [], "note": "尚无登记数据集"}, ensure_ascii=False
        )

    from bacmap.store.datasets import DatasetRegistry

    with DatasetRegistry(db_path) as reg:
        if dataset_id:
            ds = reg.get(dataset_id)
            if ds is None:
                return json.dumps(
                    {"error": f"unknown dataset: {dataset_id}"}, ensure_ascii=False
                )
            status = ds.status
            if verify:
                _ok, status = reg.check(dataset_id)
            return json.dumps(
                {
                    "dataset_id": ds.dataset_id,
                    "kind": ds.kind,
                    "source_path": ds.source_path,
                    "resolved_path": ds.resolved_path,
                    "total_size": ds.total_size,
                    "manifest_sha256": ds.manifest_sha256,
                    "status": status,
                    "mount": ds.mount_guest,
                    "data_class": ds.data_class,
                    "registered_by": ds.registered_by,
                    "registered_at": ds.registered_at,
                    "n_entries": len(ds.entries),
                    "entries": ds.entries[:200],
                },
                ensure_ascii=False,
            )

        items = [
            {
                "dataset_id": d.dataset_id,
                "kind": d.kind,
                "total_size": d.total_size,
                "status": d.status,
                "source_path": d.source_path,
                "mount": d.mount_guest,
            }
            for d in reg.list_all()
        ]
    return json.dumps({"count": len(items), "datasets": items}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# bio_list_reference_genomes —— 参考基因组清单与供给状态（智能体 skill 支撑）
# ---------------------------------------------------------------------------

_REFERENCE_MANIFEST = "reference_accessions.yaml"


def _reference_manifest_path(
    workflows_dir: Path | None = None,
) -> Path:
    """部署副本优先（站点可改），缺省回退包内模板。"""
    deployed_root = workflows_dir if workflows_dir is not None else _DEPLOYED_WORKFLOWS_DIR
    deployed = deployed_root / "config" / _REFERENCE_MANIFEST
    if deployed.is_file():
        return deployed
    return Path(__file__).resolve().parents[1] / "workflow" / "config" / _REFERENCE_MANIFEST


def _portable_path(path: Path, *, home: Path | None = None) -> str:
    """Return a host-path-free display path for D0 tool responses."""
    try:
        resolved = path.expanduser().resolve()
        home_root = Path(home if home is not None else _BACMAP_HOME).expanduser().resolve()
    except OSError:
        return path.name
    if resolved == home_root:
        return "$BACMAP_HOME"
    if resolved.is_relative_to(home_root):
        return "$BACMAP_HOME/" + resolved.relative_to(home_root).as_posix()
    package_root = Path(__file__).resolve().parents[1]
    if resolved.is_relative_to(package_root):
        return resolved.relative_to(package_root).as_posix()
    return path.name


@tool_handler
def list_reference_genomes(
    args: dict[str, Any], *, home: Path | str | None = None, **kwargs: Any
) -> str:
    """列出参考基因组清单与供给状态（供智能体判断 SNP cohort 就绪度）。"""
    import yaml

    wanted = str(args.get("group", "")).strip()
    if home is not None:
        effective_home = Path(home).expanduser().resolve()
        workflows_dir = effective_home / "workflows" / "bacmap"
        data_dir = effective_home / "data"
        refs_dir = effective_home / "refs"
    else:
        effective_home = Path(_BACMAP_HOME)
        workflows_dir = _DEPLOYED_WORKFLOWS_DIR
        data_dir = _DATA_DIR
        refs_dir = _REFS_DIR
    manifest_path = _reference_manifest_path(workflows_dir)
    genomes_dir = data_dir / "reference" / "genomes"
    manifest_display = _portable_path(manifest_path, home=effective_home)
    if not manifest_path.is_file():
        return json.dumps(
            {"error": f"reference manifest not found: {manifest_display}"}, ensure_ascii=False
        )
    try:
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError) as exc:
        return json.dumps(
            {"error": f"manifest parse failed: {type(exc).__name__}"}, ensure_ascii=False
        )

    registered: dict[str, dict[str, Any]] = {}
    refs_manifest = refs_dir / "manifest.json"
    if refs_manifest.is_file():
        try:
            payload = json.loads(refs_manifest.read_text(encoding="utf-8"))
            for entry in payload.get("databases") or []:
                if isinstance(entry, dict) and str(entry.get("name", "")).startswith("ref:"):
                    registered[str(entry["name"])] = entry
        except (OSError, ValueError):
            pass

    genomes: list[dict[str, Any]] = []
    for group, spec in (manifest.get("genomes") or {}).items():
        if wanted and group != wanted:
            continue
        out_path = genomes_dir / str(spec.get("out", ""))
        rec = registered.get(f"ref:{group}", {})
        genomes.append(
            {
                "group": group,
                "out": _portable_path(out_path, home=effective_home),
                "organism": spec.get("organism", ""),
                "accessions": [str(a) for a in (spec.get("accessions") or [])],
                "version": spec.get("version", ""),
                "present": out_path.is_file(),
                "registered": bool(rec),
                "registered_checksum": rec.get("checksum", ""),
            }
        )
    genomes_display = _portable_path(genomes_dir, home=effective_home)
    refs_display = _portable_path(refs_dir, home=effective_home)
    fetch_command = (
        "python workflows/bacmap/scripts/fetch_reference_genomes.py "
        f"--manifest {manifest_display} --out-dir {genomes_display} "
        f"--refs-dir {refs_display}"
    )
    return json.dumps(
        {
            "manifest": manifest_display,
            "genomes_dir": genomes_display,
            "n_total": len(genomes),
            "n_present": sum(1 for g in genomes if g["present"]),
            "genomes": genomes,
            "fetch_command": fetch_command,
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# bio_compare_runs —— 运行比较（ADR-18）
# ---------------------------------------------------------------------------


def _diff_mapping(a: Any, b: Any, prefix: str = "") -> list[dict[str, Any]]:
    """递归逐字段比较两个映射（summary 结构），返回差异列表。"""
    out: list[dict[str, Any]] = []
    if not isinstance(a, dict) or not isinstance(b, dict):
        return out
    for key in sorted(set(a) | set(b)):
        va, vb = a.get(key), b.get(key)
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(va, dict) and isinstance(vb, dict):
            out.extend(_diff_mapping(va, vb, path))
        elif va != vb:
            out.append({"path": path, "a": va, "b": vb})
    return out


def _gom_summary_for_run(sample_id: str, run_id: str) -> dict[str, Any] | None:
    """从 GOM 取某样本某次运行的 summary（ANALYSIS 对象 payload:{summary,run_id}）。"""
    if not _GOM_DB.is_file():
        return None
    for _object_id, _version, payload in _latest_analysis_payloads(
        _GOM_DB, strain_id=sample_id
    ):
        if payload.get("run_id") == run_id:
            summary = payload.get("summary")
            return summary if isinstance(summary, dict) else None
    return None


@tool_handler
def compare_runs(args: dict[str, Any], **kwargs: Any) -> str:
    """比较同一样本的两次运行（ADR-18）：来源逐字段归因 + 结果比对。

    若来源（参数/数据库/工具/输入/工作流）全部相同而结果不同 → NOT_REPRODUCIBLE；
    否则把差异归因到变化的类别；结果一致 → IDENTICAL。
    """
    from bacmap.store import runs as runs_store

    sample_id = str(args.get("sample_id", ""))
    run_a = str(args.get("run_a", ""))
    run_b = str(args.get("run_b", ""))
    if not (sample_id and run_a and run_b):
        return json.dumps({"error": "sample_id, run_a, run_b are required"}, ensure_ascii=False)
    if not _validate_sample_id(sample_id):
        return json.dumps({"error": f"invalid sample_id: {sample_id!r}"})

    rec_a = runs_store.read_run(run_a, _RUNS_DB)
    rec_b = runs_store.read_run(run_b, _RUNS_DB)
    missing = [r for r, rec in ((run_a, rec_a), (run_b, rec_b)) if rec is None]
    if missing:
        return json.dumps({"error": f"run not found: {missing}"}, ensure_ascii=False)
    if rec_a is None or rec_b is None:  # pragma: no cover — 上面 missing 已拦截
        raise RuntimeError("unreachable: both records checked above")

    provenance = runs_store.compare_runs(rec_a, rec_b)
    summary_a = _gom_summary_for_run(sample_id, run_a)
    summary_b = _gom_summary_for_run(sample_id, run_b)
    if summary_a is None or summary_b is None:
        # 任一侧结果摘要缺失都无法据此判定“结果一致”；两个空 dict 的零差异
        # 不能让缺结果的运行被误报为 IDENTICAL。
        result_diffs: list[dict[str, Any]] = []
        verdict = "RESULTS_MISSING"
    else:
        result_diffs = _diff_mapping(summary_a, summary_b)
        if provenance["same_provenance"] and not result_diffs:
            verdict = "IDENTICAL"
        elif provenance["same_provenance"]:
            verdict = "NOT_REPRODUCIBLE"
        else:
            verdict = "DIFF_ATTRIBUTED"

    return json.dumps(
        {
            "sample_id": sample_id,
            "run_a": run_a,
            "run_b": run_b,
            "verdict": verdict,
            "same_provenance": provenance["same_provenance"],
            "changed_categories": provenance["changed_categories"],
            "provenance_diffs": provenance["diffs"],
            "result_change_count": len(result_diffs),
            "result_diffs": result_diffs[:100],
            "summary_a_found": summary_a is not None,
            "summary_b_found": summary_b is not None,
        },
        ensure_ascii=False,
    )
