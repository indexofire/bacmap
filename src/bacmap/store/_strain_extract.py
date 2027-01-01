"""Pure domain genotype extraction, normalization, and payload helpers.

Zero ``sqlite3`` dependency: handles database-label normalization, numeric
coercion, SQL LIKE escaping, ISO timestamp parsing, and extracting species,
serotype, MLST, AMR/virulence genes, plasmids, and assembly metrics from
summary/GOM payloads.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bacmap.core.analysis.database_panels import (
    AMR_PANEL_DATABASES,
    PLASMID_PANEL_DATABASES,
    VIRULENCE_PANEL_DATABASES,
)
from bacmap.core.summary_schema import SummaryView
from bacmap.core.utils import parse_mlst

_AMRFINDER_LABEL = "amrfinderplus"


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


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _chunked(values: list[str], size: int = 500) -> list[list[str]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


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
