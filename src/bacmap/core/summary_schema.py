"""Typed normalized view over ``*_summary.json`` payloads (legacy + v1.10.72+).

Single-source parser in the bottom ``core`` layer: consumes raw summary JSON
dicts (or GOM envelopes containing a nested ``summary`` mapping) and produces
strongly typed fields without crashing on missing or malformed sections.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from bacmap.core.analysis.assembly_qc import (
    is_usable,
    quast_metrics,
    summary_metrics,
)
from bacmap.core.analysis.database_panels import (
    PLASMID_PANEL_DATABASES,
    VIRULENCE_PANEL_DATABASES,
)
from bacmap.core.analysis.species_canon import resolve_species_code
from bacmap.core.utils import (
    gene_rows_names,
    parse_mlst,
    summary_amr_genes,
    summary_plasmid_genes,
    summary_virulence_genes,
)

_PLACEHOLDER_STRINGS = frozenset(
    {
        "",
        "n/a",
        "na",
        "-",
        "none",
        "null",
        "undetermined",
        "-:-",
        "unknown",
        "unk",
        "unidentified",
        "unclassified",
        "pending_gside",
        "pending_gspec",
    }
)


def _clean_text(value: Any) -> str:
    if value is None or isinstance(value, (bool, dict, list)):
        return ""
    text = str(value).strip()
    return "" if text.casefold() in _PLACEHOLDER_STRINGS else text


def _to_int(value: Any) -> int | None:
    num = _to_float(value)
    if num is None:
        return None
    return int(num)


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _to_nonneg_int(value: Any) -> int | None:
    val = _to_int(value)
    return val if val is not None and val >= 0 else None


def _to_gc_percent(value: Any) -> float | None:
    val = _to_float(value)
    return val if val is not None and 0.0 <= val <= 100.0 else None


def _extract_sample_id(payload: Mapping[str, Any], inner: Mapping[str, Any]) -> str:
    for source in (inner, payload):
        for key in ("sample", "sample_id", "strain_id"):
            raw = source.get(key)
            if isinstance(raw, (str, int)) and not isinstance(raw, bool):
                text = str(raw).strip()
                if text:
                    return text
    return ""


def _extract_species(
    payload: Mapping[str, Any], steps: Mapping[str, Any]
) -> tuple[str, str]:
    raw_name = ""
    explicit_code = ""
    sp = steps.get("species")
    if isinstance(sp, Mapping):
        raw_name = _clean_text(sp.get("species")) or _clean_text(sp.get("verdict"))
        if not raw_name:
            raw_verdict = sp.get("verdict")
            if isinstance(raw_verdict, Mapping):
                raw_name = _clean_text(raw_verdict.get("species"))
        if not raw_name:
            gside_raw = sp.get("gside_raw")
            if isinstance(gside_raw, Mapping):
                nested_verdict = gside_raw.get("verdict")
                if isinstance(nested_verdict, Mapping):
                    raw_name = _clean_text(nested_verdict.get("species"))
        explicit_code = _clean_text(sp.get("species_code")) or _clean_text(sp.get("code"))
    elif isinstance(sp, str):
        raw_name = _clean_text(sp)

    if not raw_name:
        for key in ("species_verdict", "species", "organism"):
            candidate = _clean_text(payload.get(key))
            if candidate:
                raw_name = candidate
                break

    code = ""
    if explicit_code:
        code = resolve_species_code(explicit_code) or ""
    if not code and raw_name:
        code = resolve_species_code(raw_name) or ""
    if not code and explicit_code:
        code = explicit_code.upper()
    return raw_name, code


def _extract_serotype(
    payload: Mapping[str, Any], steps: Mapping[str, Any]
) -> str:
    for container in (steps, payload):
        sero = container.get("serotype")
        if isinstance(sero, str):
            cleaned = _clean_text(sero)
            if cleaned:
                return cleaned
        elif isinstance(sero, Mapping):
            for key in ("value", "sistr", "serovar"):
                cleaned = _clean_text(sero.get(key))
                if cleaned:
                    return cleaned

    for container in (steps, payload):
        dec = container.get("dec")
        if isinstance(dec, Mapping):
            primary = _clean_text(dec.get("primary_serotype"))
            if primary:
                return primary

    vpa = steps.get("vpa_serotype")
    if isinstance(vpa, Mapping):
        predicted = _clean_text(vpa.get("predicted_serotype"))
        if predicted:
            return predicted
    return ""


def _extract_mlst_st(
    payload: Mapping[str, Any], steps: Mapping[str, Any]
) -> str:
    mlst_raw = steps.get("mlst") if "mlst" in steps else payload.get("mlst")
    if isinstance(mlst_raw, Mapping):
        parsed = parse_mlst(dict(mlst_raw))
    elif isinstance(mlst_raw, str):
        parsed = parse_mlst(mlst_raw)
    else:
        return ""
    return _clean_text(parsed.get("st"))


def _extract_gene_sets(
    payload: Mapping[str, Any], steps: Mapping[str, Any]
) -> tuple[list[str], list[str], list[str]]:
    amr_section = steps.get("amr") if isinstance(steps.get("amr"), Mapping) else payload.get("amr")
    vir_section = (
        steps.get("virulence")
        if isinstance(steps.get("virulence"), Mapping)
        else payload.get("virulence")
    )
    plasmid_section = (
        steps.get("plasmid")
        if isinstance(steps.get("plasmid"), Mapping)
        else payload.get("plasmid")
    )

    amr_dict = dict(amr_section) if isinstance(amr_section, Mapping) else {}
    vir_dict = dict(vir_section) if isinstance(vir_section, Mapping) else {}
    plasmid_dict = dict(plasmid_section) if isinstance(plasmid_section, Mapping) else {}

    amr_set: set[str] = set()
    vir_set: set[str] = set()
    plasmid_set: set[str] = set()

    # Route databases inside steps.amr cleanly in case virulence/plasmid DBs appear there.
    raw_amr_dbs = amr_dict.get("databases")
    filtered_amr_dict = dict(amr_dict)
    if isinstance(raw_amr_dbs, Mapping):
        amr_only_dbs: dict[str, Any] = {}
        for db_name, rows in raw_amr_dbs.items():
            label = str(db_name).strip().lower()
            if label in VIRULENCE_PANEL_DATABASES:
                vir_set.update(gene_rows_names(rows))
            elif label in PLASMID_PANEL_DATABASES:
                plasmid_set.update(gene_rows_names(rows))
            else:
                amr_only_dbs[str(db_name)] = rows
        filtered_amr_dict["databases"] = amr_only_dbs

    amr_set.update(summary_amr_genes(filtered_amr_dict))
    amr_set.update(gene_rows_names(amr_dict.get("amrfinder")))
    vir_set.update(summary_virulence_genes(vir_dict, amr_dict))
    plasmid_set.update(summary_plasmid_genes(plasmid_dict))

    return sorted(amr_set), sorted(vir_set), sorted(plasmid_set)


def _extract_assembly_metrics(
    steps: Mapping[str, Any],
) -> tuple[int | None, int | None, float | None, int | None]:
    steps_dict = dict(steps)
    metrics = summary_metrics(steps_dict)
    contig_count = _to_nonneg_int(metrics.get("contigs"))
    genome_size = _to_nonneg_int(metrics.get("genome_size"))
    gc_percent = _to_gc_percent(metrics.get("gc_pct"))

    n50: int | None = None
    contig_stats = steps.get("assembly_contig_stats")
    if isinstance(contig_stats, Mapping) and is_usable(dict(contig_stats)):
        n50 = _to_nonneg_int(contig_stats.get("n50"))
    if n50 is None and steps.get("assembly_quast"):
        quast = quast_metrics(str(steps.get("assembly_quast") or ""))
        n50 = _to_nonneg_int(quast.get("N50"))

    # Structured assembly dict fallback (e.g. minimal/synthetic payloads).
    asm = steps.get("assembly")
    if isinstance(asm, Mapping):
        if contig_count is None:
            raw_c = (
                asm.get("contigs")
                if asm.get("contigs") is not None
                else asm.get("contig_count")
            )
            contig_count = _to_nonneg_int(raw_c)
        if genome_size is None:
            raw_g = (
                asm.get("genome_size")
                if asm.get("genome_size") is not None
                else asm.get("total_length")
            )
            genome_size = _to_nonneg_int(raw_g)
        if gc_percent is None:
            raw_gc = (
                asm.get("gc_percent")
                if asm.get("gc_percent") is not None
                else asm.get("gc_pct")
            )
            gc_percent = _to_gc_percent(raw_gc)
        if n50 is None:
            raw_n50 = asm.get("n50") if asm.get("n50") is not None else asm.get("N50")
            n50 = _to_nonneg_int(raw_n50)

    return contig_count, genome_size, gc_percent, n50


def _extract_taxonomy_validation(
    payload: Mapping[str, Any], steps: Mapping[str, Any]
) -> dict[str, Any] | None:
    raw = (
        steps.get("taxonomy_validation")
        if "taxonomy_validation" in steps
        else payload.get("taxonomy_validation")
    )
    if isinstance(raw, Mapping) and raw:
        return dict(raw)
    return None


class SummaryView(BaseModel):
    """Canonical normalized summary model for legacy and v1.10.72+ summary JSON."""

    model_config = ConfigDict(extra="ignore")

    sample_id: str = ""
    species_name: str = ""
    species_code: str = ""
    serotype: str = ""
    mlst_st: str = ""
    amr_genes: list[str] = Field(default_factory=list)
    virulence_genes: list[str] = Field(default_factory=list)
    plasmid_types: list[str] = Field(default_factory=list)
    contig_count: int | None = None
    genome_size: int | None = None
    gc_percent: float | None = None
    n50: int | None = None
    taxonomy_validation: dict[str, Any] | None = None
    checkm2: dict[str, Any] | None = None
    snv: dict[str, Any] | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> SummaryView:
        """Parse a legacy or v1.10.72 ``*_summary.json`` payload into a ``SummaryView``."""
        if not isinstance(payload, Mapping):
            return cls()
        summary_obj = payload.get("summary")
        inner: Mapping[str, Any] = (
            summary_obj if isinstance(summary_obj, Mapping) else payload
        )
        merged: Mapping[str, Any] = (
            {**payload, **inner} if inner is not payload else payload
        )
        raw_steps = inner.get("steps")
        if not isinstance(raw_steps, Mapping):
            raw_steps = payload.get("steps")
        steps: Mapping[str, Any] = raw_steps if isinstance(raw_steps, Mapping) else {}

        sample_id = _extract_sample_id(payload, inner)
        species_name, species_code = _extract_species(merged, steps)
        serotype = _extract_serotype(merged, steps)
        mlst_st = _extract_mlst_st(merged, steps)
        amr_genes, virulence_genes, plasmid_types = _extract_gene_sets(merged, steps)
        contig_count, genome_size, gc_percent, n50 = _extract_assembly_metrics(steps)
        taxonomy_validation = _extract_taxonomy_validation(merged, steps)
        raw_checkm2 = steps.get("checkm2")
        checkm2 = dict(raw_checkm2) if isinstance(raw_checkm2, Mapping) and raw_checkm2 else None
        raw_snv = steps.get("snv")
        snv = dict(raw_snv) if isinstance(raw_snv, Mapping) and raw_snv else None

        return cls(
            sample_id=sample_id,
            species_name=species_name,
            species_code=species_code,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_genes=amr_genes,
            virulence_genes=virulence_genes,
            plasmid_types=plasmid_types,
            contig_count=contig_count,
            genome_size=genome_size,
            gc_percent=gc_percent,
            n50=n50,
            taxonomy_validation=taxonomy_validation,
            checkm2=checkm2,
            snv=snv,
        )
