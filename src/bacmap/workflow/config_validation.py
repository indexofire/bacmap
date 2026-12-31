"""Workflow configuration validation (fail closed before DAG construction).

Snakemake interpolates workflow config values into rule shell commands and
resource declarations.  User-editable ``config.local.yaml`` / ``--config``
overrides therefore must be validated as typed scalars before any rule can run.
Free-form strings that are legitimately passed to external tools are still
shell-quoted in the rules themselves; this module rejects wrong types,
out-of-range numbers, invalid enum values and control characters early.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from bacmap.core.analysis.species_modes import (
    SPECIES_MODES,
    parse_species_dbs,
    parse_species_mode,
)

_INT_RE = re.compile(r"^[+-]?\d+$")
_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_GENOME_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?[kKmMgG]?$")
_SPECIES_MODES = set(SPECIES_MODES)
_SENSMODES = {
    "fast", "mid-sensitive", "sensitive", "very-sensitive",
    "default", "auto",
}


class ConfigError(ValueError):
    """Invalid workflow configuration value."""


def _fail(path: str, message: str) -> None:
    raise ConfigError(f"invalid workflow config {path}: {message}")


def _control_free(path: str, value: str) -> str:
    text = value
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        _fail(path, "must not contain NUL/newline characters")
    return text


def _int(path: str, value: Any, *, minimum: int | None = None, allow_str: bool = False) -> int:
    if isinstance(value, bool):
        _fail(path, f"expected integer, got boolean {value!r}")
    if isinstance(value, int):
        out = value
    elif allow_str and isinstance(value, str):
        _control_free(path, value)
        raw = value.strip()
        if not _INT_RE.match(raw):
            _fail(path, f"expected integer, got {type(value).__name__} {value!r}")
        out = int(raw)
    else:
        _fail(path, f"expected integer, got {type(value).__name__} {value!r}")
    if minimum is not None and out < minimum:
        _fail(path, f"must be >= {minimum}, got {out}")
    return out


def _number(
    path: str,
    value: Any,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    allow_str: bool = False,
) -> float | int:
    if isinstance(value, bool):
        _fail(path, f"expected number, got boolean {value!r}")
    if isinstance(value, (int, float)):
        out: float | int = value
    elif allow_str and isinstance(value, str):
        _control_free(path, value)
        raw = value.strip()
        if not _NUM_RE.match(raw):
            _fail(path, f"expected number, got {type(value).__name__} {value!r}")
        out = int(raw) if _INT_RE.match(raw) else float(raw)
    else:
        _fail(path, f"expected number, got {type(value).__name__} {value!r}")
    if not math.isfinite(out):
        _fail(path, "must be a finite number")
    if minimum is not None and out < minimum:
        _fail(path, f"must be >= {minimum}, got {out}")
    if maximum is not None and out > maximum:
        _fail(path, f"must be <= {maximum}, got {out}")
    return out


def _bool(path: str, value: Any) -> bool:
    if not isinstance(value, bool):
        _fail(path, f"expected boolean, got {type(value).__name__} {value!r}")
    return value


def _mapping(path: str, value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        _fail(path, f"expected mapping, got {type(value).__name__}")
    return value


def _str(path: str, value: Any, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        _fail(path, f"expected string, got {type(value).__name__} {value!r}")
    _control_free(path, value)
    if not allow_empty and not value.strip():
        _fail(path, "must not be empty")
    return value


def _enum(path: str, value: Any, allowed: set[str]) -> str:
    raw = _str(path, value, allow_empty=False)
    text = raw.strip()
    if raw != text or text not in allowed:
        _fail(path, f"value {raw!r} is not one of {sorted(allowed)}")
    return text


def _safe_name(path: str, value: Any, *, allow_empty: bool = True) -> str:
    raw = _str(path, value)
    text = raw.strip()
    if not text and allow_empty:
        return text
    if raw != text or not _SAFE_NAME_RE.match(text):
        _fail(path, f"unsafe name {raw!r}")
    return text


def _validate_tools(tools: Mapping[str, Any]) -> None:  # noqa: C901
    def section(name: str) -> Mapping[str, Any]:
        raw = tools.get(name, {})
        return _mapping(f"tools.{name}", raw) if raw is not None else {}

    fastp = section("fastp")
    if "qualified_quality_phred" in fastp:
        _int("tools.fastp.qualified_quality_phred", fastp["qualified_quality_phred"], minimum=0)
    if "length_required" in fastp:
        _int("tools.fastp.length_required", fastp["length_required"], minimum=0)
    if "detect_adapter_for_pe" in fastp:
        _bool("tools.fastp.detect_adapter_for_pe", fastp["detect_adapter_for_pe"])

    spades = section("spades")
    if "min_contig_len" in spades:
        _int("tools.spades.min_contig_len", spades["min_contig_len"], minimum=0)
    if "cov_cutoff" in spades:
        _number("tools.spades.cov_cutoff", spades["cov_cutoff"], minimum=0)

    shovill = section("shovill")
    if "minlen" in shovill:
        _int("tools.shovill.minlen", shovill["minlen"], minimum=0)
    if "ram" in shovill:
        _number("tools.shovill.ram", shovill["ram"], minimum=1)
    if "depth" in shovill:
        _int("tools.shovill.depth", shovill["depth"], minimum=1)

    flye = section("flye")
    if "minlen" in flye and flye["minlen"] is not None:
        ml = _int("tools.flye.minlen", flye["minlen"], minimum=0)
        if 0 < ml < 1000 or ml > 10000:
            _fail(
                "tools.flye.minlen",
                f"expected 0 (auto) or integer in [1000, 10000], got {ml}",
            )
    if "min_overlap" in flye and flye["min_overlap"] is not None:
        ov = _int("tools.flye.min_overlap", flye["min_overlap"], minimum=0)
        if 0 < ov < 1000 or ov > 10000:
            _fail(
                "tools.flye.min_overlap",
                f"expected 0 (auto) or integer in [1000, 10000], got {ov}",
            )
    if "ont_mode" in flye:
        _enum("tools.flye.ont_mode", flye["ont_mode"], {"hq", "corr", "raw"})
    if "genome_size" in flye and flye["genome_size"] is not None:
        value = _str("tools.flye.genome_size", flye["genome_size"]).strip()
        if value and not _GENOME_SIZE_RE.match(value):
            _fail("tools.flye.genome_size", f"invalid genome size {value!r}")
    if "iterations" in flye and flye["iterations"] is not None:
        it = _int("tools.flye.iterations", flye["iterations"], minimum=0)
        if it > 10:
            _fail("tools.flye.iterations", f"must be <= 10, got {it}")
    if "meta" in flye and flye["meta"] is not None:
        _bool("tools.flye.meta", flye["meta"])

    unicycler = section("unicycler")
    if "mode" in unicycler:
        _enum("tools.unicycler.mode", unicycler["mode"], {"normal", "bold", "conservative"})

    trycycler = section("trycycler")
    if "min_identity" in trycycler:
        _number("tools.trycycler.min_identity", trycycler["min_identity"], minimum=0, maximum=100)

    quast = section("quast")
    if "min_contig" in quast:
        _int("tools.quast.min_contig", quast["min_contig"], minimum=0)

    blastn = section("blastn")
    if "evalue" in blastn:
        _number("tools.blastn.evalue", blastn["evalue"], minimum=0, allow_str=True)
    if "word_size" in blastn:
        _int("tools.blastn.word_size", blastn["word_size"], minimum=1)
    if "min_identity" in blastn:
        _number("tools.blastn.min_identity", blastn["min_identity"], minimum=0, maximum=100)
    if "min_coverage" in blastn:
        _number("tools.blastn.min_coverage", blastn["min_coverage"], minimum=0, maximum=100)

    mlst = section("mlst")
    if "scheme" in mlst:
        _safe_name("tools.mlst.scheme", mlst["scheme"])

    amr = section("amrfinderplus")
    if "organism" in amr:
        _str("tools.amrfinderplus.organism", amr["organism"])
    if "min_coverage" in amr:
        _number("tools.amrfinderplus.min_coverage", amr["min_coverage"], minimum=0, maximum=1)

    abricate = section("abricate")
    if "minid" in abricate:
        _number("tools.abricate.minid", abricate["minid"], minimum=0, maximum=100)
    if "mincov" in abricate:
        _number("tools.abricate.mincov", abricate["mincov"], minimum=0, maximum=100)

    annotation = section("annotation")
    if "enabled" in annotation:
        _bool("tools.annotation.enabled", annotation["enabled"])
    bakta_raw = annotation.get("bakta", {})
    bakta = _mapping("tools.annotation.bakta", bakta_raw) if bakta_raw is not None else {}
    if "db" in bakta:
        _str("tools.annotation.bakta.db", bakta["db"])
    if "min_contig_length" in bakta:
        _int("tools.annotation.bakta.min_contig_length", bakta["min_contig_length"], minimum=0)
    if "skip_plot" in bakta:
        _bool("tools.annotation.bakta.skip_plot", bakta["skip_plot"])
    eggnog_raw = annotation.get("eggnog", {})
    eggnog = _mapping("tools.annotation.eggnog", eggnog_raw) if eggnog_raw is not None else {}
    if "data_dir" in eggnog:
        _str("tools.annotation.eggnog.data_dir", eggnog["data_dir"])
    if "tax_scope" in eggnog:
        _str("tools.annotation.eggnog.tax_scope", eggnog["tax_scope"])
    if "mode" in eggnog:
        _safe_name("tools.annotation.eggnog.mode", eggnog["mode"], allow_empty=False)
    if "sensmode" in eggnog:
        value = _str("tools.annotation.eggnog.sensmode", eggnog["sensmode"]).strip()
        if value and value not in _SENSMODES:
            _fail(
                "tools.annotation.eggnog.sensmode",
                f"value {value!r} is not one of {sorted(_SENSMODES)}",
            )
    if "iterate" in eggnog:
        _bool("tools.annotation.eggnog.iterate", eggnog["iterate"])
    if "usemem" in eggnog:
        _bool("tools.annotation.eggnog.usemem", eggnog["usemem"])


def _validate_threshold_block(path: str, block: Any) -> None:
    data = _mapping(path, block)
    for key, value in data.items():
        key_path = f"{path}.{key}"
        if not isinstance(key, str) or not key.strip():
            _fail(path, f"invalid threshold key {key!r}")
        if key == "serotype_specific":
            nested = _mapping(key_path, value)
            for serotype, threshold in nested.items():
                if not isinstance(serotype, str) or not serotype.strip():
                    _fail(key_path, f"invalid serotype key {serotype!r}")
                if threshold is None:
                    continue
                _number(f"{key_path}.{serotype}", threshold, minimum=0)
            continue
        if value is None:
            continue
        _number(key_path, value, minimum=0)


def _validate_thresholds(thresholds: Any) -> None:
    data = _mapping("cgmlst.thresholds", thresholds)
    for species, block in data.items():
        if not isinstance(species, str) or not species.strip():
            _fail("cgmlst.thresholds", f"invalid species key {species!r}")
        _validate_threshold_block(f"cgmlst.thresholds.{species}", block)


def validate_workflow_config(config: Mapping[str, Any]) -> None:  # noqa: C901
    """Validate the merged workflow config; raise ``ConfigError`` on violation."""
    cfg = _mapping("config", config)

    if "threads" in cfg:
        _int("threads", cfg["threads"], minimum=1, allow_str=True)
    if "cores" in cfg:
        _int("cores", cfg["cores"], minimum=1, allow_str=True)
    if "iqtree_seed" in cfg:
        _int("iqtree_seed", cfg["iqtree_seed"], minimum=0, allow_str=True)
    if "mem_budget_mb" in cfg:
        _int("mem_budget_mb", cfg["mem_budget_mb"], minimum=0, allow_str=True)
    if "workdir" in cfg:
        _str("workdir", cfg["workdir"], allow_empty=False)
    if "project_root" in cfg:
        _str("project_root", cfg["project_root"], allow_empty=False)
    if "samples_file" in cfg:
        _str("samples_file", cfg["samples_file"], allow_empty=False)
    if "species_mode" in cfg:
        try:
            parse_species_mode(cfg["species_mode"])
        except ValueError as exc:
            _fail("species_mode", str(exc))
    if "species_mode_max" in cfg:
        _enum("species_mode_max", cfg["species_mode_max"], _SPECIES_MODES)
    if "species_escalation" in cfg:
        _bool("species_escalation", cfg["species_escalation"])
    if "species_db" in cfg and cfg["species_db"] is not None:
        raw_sdb = cfg["species_db"]
        if not isinstance(raw_sdb, (str, list)):
            _fail(
                "species_db",
                f"expected string or list of strings, got {type(raw_sdb).__name__}",
            )
        try:
            parse_species_dbs(raw_sdb)
        except ValueError as exc:
            _fail("species_db", str(exc))
    if "species_ncbi_metadata" in cfg:
        _str("species_ncbi_metadata", cfg["species_ncbi_metadata"])
    if "species_threads" in cfg:
        _int("species_threads", cfg["species_threads"], minimum=1)
    if "taxonomy_threads" in cfg:
        _int("taxonomy_threads", cfg["taxonomy_threads"], minimum=1)
    if "taxonomy_validation" in cfg:
        _bool("taxonomy_validation", cfg["taxonomy_validation"])
    if "kraken2_prefilter" in cfg:
        _bool("kraken2_prefilter", cfg["kraken2_prefilter"])
    if "tool_selection" in cfg:
        _str("tool_selection", cfg["tool_selection"])
    if "db_selection" in cfg:
        _str("db_selection", cfg["db_selection"])
    if "seeds" in cfg:
        seeds = _mapping("seeds", cfg["seeds"])
        for key, value in seeds.items():
            _int(f"seeds.{key}", value)
    if "nondeterministic_steps" in cfg:
        steps = cfg["nondeterministic_steps"]
        if not isinstance(steps, list):
            _fail("nondeterministic_steps", f"expected list, got {type(steps).__name__}")
        for index, item in enumerate(steps):
            if not isinstance(item, str):
                _fail(f"nondeterministic_steps.{index}", f"expected string, got {item!r}")

    if "resources" in cfg:
        resources = _mapping("resources", cfg["resources"])
        for key, value in resources.items():
            if not isinstance(key, str):
                _fail("resources", f"invalid key {key!r}")
            _int(f"resources.{key}", value, minimum=0)

    if "tools" in cfg:
        tools = _mapping("tools", cfg["tools"])
        _validate_tools(tools)

    if "cgmlst" in cfg:
        cgmlst = _mapping("cgmlst", cfg["cgmlst"])
        if "run_cgmlst_cohort" in cgmlst:
            _bool("cgmlst.run_cgmlst_cohort", cgmlst["run_cgmlst_cohort"])
        if "allow_degraded_cohort" in cgmlst:
            _bool("cgmlst.allow_degraded_cohort", cgmlst["allow_degraded_cohort"])
        if "batch_max_workers" in cgmlst:
            _int("cgmlst.batch_max_workers", cgmlst["batch_max_workers"], minimum=1)
        if "candidate_max_alleles" in cgmlst:
            _int("cgmlst.candidate_max_alleles", cgmlst["candidate_max_alleles"], minimum=0)
        if "thresholds" in cgmlst:
            _validate_thresholds(cgmlst["thresholds"])
        if "projection" in cgmlst:
            projection = _mapping("cgmlst.projection", cgmlst["projection"])
            if "top_n" in projection:
                _int("cgmlst.projection.top_n", projection["top_n"], minimum=1)

    if "genome_qc" in cfg:
        _validate_genome_qc(cfg["genome_qc"])

    if "snv" in cfg:
        _validate_snv(cfg["snv"])


def _validate_genome_qc(raw: Any) -> None:
    gqc = _mapping("genome_qc", raw)
    if "enabled" in gqc and gqc["enabled"] is not None:
        _bool("genome_qc.enabled", gqc["enabled"])
    if "block_red_downstream" in gqc:
        _bool("genome_qc.block_red_downstream", gqc["block_red_downstream"])
    green_comp = (
        float(
            _number(
                "genome_qc.green_min_completeness",
                gqc["green_min_completeness"],
                minimum=0.0,
                maximum=100.0,
            )
        )
        if "green_min_completeness" in gqc
        else 95.0
    )
    green_cont = (
        float(
            _number(
                "genome_qc.green_max_contamination",
                gqc["green_max_contamination"],
                minimum=0.0,
                maximum=100.0,
            )
        )
        if "green_max_contamination" in gqc
        else 10.0
    )
    yellow_comp = (
        float(
            _number(
                "genome_qc.yellow_min_completeness",
                gqc["yellow_min_completeness"],
                minimum=0.0,
                maximum=100.0,
            )
        )
        if "yellow_min_completeness" in gqc
        else 90.0
    )
    yellow_cont = (
        float(
            _number(
                "genome_qc.yellow_max_contamination",
                gqc["yellow_max_contamination"],
                minimum=0.0,
                maximum=100.0,
            )
        )
        if "yellow_max_contamination" in gqc
        else 20.0
    )
    if yellow_comp > green_comp:
        _fail(
            "genome_qc.yellow_min_completeness",
            f"must be <= green_min_completeness ({green_comp}), got {yellow_comp}",
        )
    if green_cont > yellow_cont:
        _fail(
            "genome_qc.green_max_contamination",
            f"must be <= yellow_max_contamination ({yellow_cont}), got {green_cont}",
        )


def _validate_snv(raw: Any) -> None:
    snv = _mapping("snv", raw)
    if "enabled" in snv:
        _bool("snv.enabled", snv["enabled"])
    if "kmer_size" in snv:
        k = _int("snv.kmer_size", snv["kmer_size"], minimum=15)
        if k > 63 or k % 2 == 0:
            _fail("snv.kmer_size", f"expected odd integer in [15, 63], got {k}")
    if "threads" in snv:
        _int("snv.threads", snv["threads"], minimum=1)
    if "checkm2_min_completeness" in snv:
        _number(
            "snv.checkm2_min_completeness",
            snv["checkm2_min_completeness"],
            minimum=0.0,
            maximum=100.0,
        )
    if "checkm2_max_contamination" in snv:
        _number(
            "snv.checkm2_max_contamination",
            snv["checkm2_max_contamination"],
            minimum=0.0,
            maximum=100.0,
        )
    if "min_shared_fraction" in snv:
        _number(
            "snv.min_shared_fraction",
            snv["min_shared_fraction"],
            minimum=0.0,
            maximum=1.0,
        )
    if "alert_snp_threshold" in snv:
        _int("snv.alert_snp_threshold", snv["alert_snp_threshold"], minimum=0)
    if "alert_thresholds" in snv:
        thresholds = _mapping("snv.alert_thresholds", snv["alert_thresholds"])
        for species_key, value in thresholds.items():
            if not isinstance(species_key, str) or not species_key.strip():
                _fail("snv.alert_thresholds", f"invalid species key {species_key!r}")
            _int(f"snv.alert_thresholds.{species_key}", value, minimum=0)
