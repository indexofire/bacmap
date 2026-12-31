"""Wave 12 regression tests (S01, S02, S03, S04)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

import bacmap.core.analysis.trace_bundle as tb
import bacmap.store.datasets as ds_mod
from bacmap.core.analysis.assembly_qc import (
    from_seqkit_tsv,
    is_usable,
    load,
    summarize,
    summary_metrics,
)
from bacmap.core.analysis.genome_qc import (
    GenomeQcConfig,
    evaluate_genome_qc,
    extract_genome_qc_from_summary,
    is_red_genome_summary,
)
from bacmap.core.analysis.snv_gate import (
    SnvGateConfig,
    compute_snp_addresses,
    evaluate_gside_gate,
)
from bacmap.core.analysis.species_modes import (
    _is_identified_label,
    _labels_compatible,
    extract_species_diagnostics,
    is_species_hard_conflict,
)
from bacmap.core.analysis.trace_bundle import (
    TraceBundleManifest,
    inspect_trace_bundle,
    load_trace_bundle_for_compare,
    sha256_bytes,
    write_trace_bundle,
)
from bacmap.core.engine.backends.kma import KmaBackend
from bacmap.core.engine.backends.kmer import SourmashBackend
from bacmap.core.engine.backends.skani import SkaniBackend
from bacmap.core.engine.read_mapper import (
    BwaReadMapper,
    Minimap2ReadMapper,
    _run_align_and_sort,
    _safe_extra_args,
)
from bacmap.core.pathogen_registry import (
    _CODE_RE,
    RegistryError,
    get_workflow_tables,
    load_registry,
)
from bacmap.core.summary_schema import SummaryView
from bacmap.core.tool_selection import (
    SelectionError,
    ToolSelection,
    load_selection,
    write_selection,
)
from bacmap.core.tool_selection_validate import build_options, parse_catalog
from bacmap.core.verify.nli_reflector import StrainFacts, decompose_claims, reflect
from bacmap.store import baseline, personal, results_layout, runs, wetlab_targets
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.catalog import IdentityConflictError
from bacmap.store.datasets import DatasetRegistry
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    ObjectType,
)
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.library_metadata import LibraryMetadataService
from bacmap.store.migrations import migrate, schema_version
from bacmap.store.schema import ensure_data_schema
from bacmap.store.snv_index import SNV_MIGRATIONS, SnvIndexStore
from bacmap.store.specimen_metadata import SpecimenMetadataService
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex, red_strain_ids
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService, hash_password
from bacmap.tasks.spec import TASKS_MIGRATIONS

# ==========================================================================
# Slice S01
# ==========================================================================

def _s01_write_raw_trace_zip(
    path: Path,
    manifest: dict[str, Any],
    *,
    cgmlst_bytes: bytes | None = None,
    skf_bytes: bytes | None = None,
) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        if cgmlst_bytes is not None:
            zf.writestr("cgmlst_profile.json", cgmlst_bytes)
        if skf_bytes is not None:
            zf.writestr("sketch.skf", skf_bytes)
    return path


# ---------------------------------------------------------------------------
# W12-S01-1: species_modes N/A sentinel, GTDB genus-split, sp., empty s__
# ---------------------------------------------------------------------------


def test_w12_s01_1_na_not_identified_and_no_false_hard_conflict() -> None:
    for non_id in (
        "N/A",
        "n/a",
        " N/A ",
        "N/A (no hits)",
        "s__",
        "d__Bacteria",
        "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__",
        "a/b",
        "1/a",
    ):
        assert _is_identified_label(non_id) is False, f"{non_id!r} must not be identified"

    assert _is_identified_label("Salmonella_enterica") is True
    assert _is_identified_label("s__Bacillus_A anthracis") is True
    assert _is_identified_label(
        "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__Salmonella enterica"
    ) is True

    # ani=N/A alongside marker=Salmonella_enterica must NOT trigger hard_conflict
    na_payload: dict[str, Any] = {
        "species": "Salmonella_enterica",
        "confidence": "high",
        "gside_raw": {
            "verdict": {"species": "Salmonella_enterica", "basis": ["marker"]},
            "methods": {
                "marker": {"species": "Salmonella_enterica", "confidence": "high"},
                "ani": {"species": "N/A", "confidence": "none"},
            },
        },
    }
    diag = extract_species_diagnostics(na_payload)
    assert diag.conflict_level == "none"
    assert is_species_hard_conflict(na_payload) is False
    by_tier = {tr.tier: tr for tr in diag.tier_results}
    assert by_tier["marker"].status == "ok"
    assert by_tier["ani"].status == "unknown"

    gside_ok, code, _, reasons = evaluate_gside_gate(na_payload)
    assert gside_ok is True
    assert code == "SEN"
    assert reasons == []

    # gtdbtk ncbi_species="N/A" must NOT clobber a valid GTDB species verdict
    gtdb_na: dict[str, Any] = {
        "species": "Salmonella_enterica",
        "gside_raw": {
            "verdict": {"species": "Salmonella_enterica", "basis": ["gtdbtk"]},
            "methods": {
                "gtdbtk": {
                    "result": {
                        "species": "Salmonella_enterica",
                        "ncbi_species": "N/A",
                        "confidence": "high",
                    }
                }
            },
        },
    }
    gtdb_diag = extract_species_diagnostics(gtdb_na)
    assert gtdb_diag.tier_results[0].species == "Salmonella_enterica"
    assert gtdb_diag.tier_results[0].status == "ok"


def test_w12_s01_1_gtdb_genus_splits_and_sp_placeholder_compatibility() -> None:
    assert _labels_compatible("s__Bacillus_A anthracis", "Bacillus_anthracis") is True
    assert _labels_compatible("Bacillus_A anthracis", "Bacillus_anthracis") is True
    assert _labels_compatible("s__Pseudomonas_E aeruginosa", "Pseudomonas_aeruginosa") is True
    assert _labels_compatible("s__Clostridium_P perfringens", "Clostridium_perfringens") is True
    assert _labels_compatible("s__Bacillus_A cereus", "Bacillus_anthracis") is False
    assert _labels_compatible("Salmonella_enterica", "Salmonella sp.") is True
    assert _labels_compatible("Salmonella_enterica", "Salmonella spp.") is True
    assert _labels_compatible("Escherichia_coli", "Salmonella sp.") is False
    assert _labels_compatible(
        "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__Salmonella enterica",
        "Salmonella_enterica",
    ) is True

    # Multi-tier Bacillus_anthracis vs s__Bacillus_A anthracis must NOT conflict
    bac_payload: dict[str, Any] = {
        "species": "Bacillus_anthracis",
        "confidence": "high",
        "gside_raw": {
            "verdict": {"species": "Bacillus_anthracis", "basis": ["marker", "sourmash"]},
            "methods": {
                "marker": {"species": "Bacillus_anthracis", "confidence": "high"},
                "sourmash": {"species": "s__Bacillus_A anthracis", "confidence": "high"},
            },
        },
    }
    assert extract_species_diagnostics(bac_payload).conflict_level == "none"


# ---------------------------------------------------------------------------
# W12-S01-2: snv_gate GTDB routing/rank-guard & SnvGateConfig/SNP thresholds
# ---------------------------------------------------------------------------


def test_w12_s01_2_gside_gate_gtdb_species_routing_and_rank_rejection() -> None:
    # GTDB s__ species strings map to true species codes (never SEN collision!)
    ok_efa, code_efa, sp_efa, reasons_efa = evaluate_gside_gate(
        {"species": "s__Enterococcus_faecalis"}
    )
    assert ok_efa is True
    assert code_efa == "EFA"
    assert sp_efa == "Enterococcus_faecalis"
    assert reasons_efa == []

    ok_sen, code_sen, sp_sen, _ = evaluate_gside_gate({"species": "s__Salmonella_enterica"})
    assert ok_sen is True
    assert code_sen == "SEN"
    assert sp_sen == "Salmonella_enterica"

    ok_ban, code_ban, sp_ban, _ = evaluate_gside_gate({"species": "s__Bacillus_A anthracis"})
    assert ok_ban is True
    assert code_ban == "BAN"
    assert sp_ban == "Bacillus anthracis"

    ok_lin, code_lin, sp_lin, _ = evaluate_gside_gate(
        {"species": "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__Salmonella enterica"}
    )
    assert ok_lin is True
    assert code_lin == "SEN"
    assert sp_lin == "Salmonella enterica"

    # Non-species or empty-species GTDB labels MUST be rejected
    for non_species in (
        "s__",
        "g__Salmonella",
        "d__Bacteria",
        "p__Pseudomonadota",
        "f__Enterobacteriaceae",
        "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__",
        "d__Bacteria;p__Pseudomonadota;g__Salmonella",
        "s__Salmonella sp.",
    ):
        ok, code, _, reasons = evaluate_gside_gate({"species": non_species})
        assert ok is False, f"{non_species!r} must fail gside gate"
        assert code == ""
        assert reasons


def test_w12_s01_2_snv_config_and_snp_address_threshold_validation() -> None:
    bad_configs: list[dict[str, Any]] = [
        {"alert_thresholds": {"SAL": float("inf")}},
        {"alert_thresholds": {"SAL": float("-inf")}},
        {"alert_thresholds": {"SAL": float("nan")}},
        {"alert_thresholds": {"SAL": 5.9}},
        {"snp_address_thresholds": [float("inf")]},
        {"snp_address_thresholds": [10.9]},
    ]
    for bad_cfg in bad_configs:
        with pytest.raises(ValidationError):
            SnvGateConfig.model_validate(bad_cfg)

    valid_cfg = SnvGateConfig.model_validate(
        {"alert_thresholds": {"SAL": 5.0}, "snp_address_thresholds": [25, 5.0, 0]}
    )
    assert valid_cfg.alert_thresholds["SAL"] == 5
    assert valid_cfg.snp_address_thresholds == (25, 5, 0)

    bad_threshold_lists: list[list[Any]] = [[True], [False], [-5], [float("inf")], [5.5]]
    for bad_thresholds in bad_threshold_lists:
        with pytest.raises(ValueError):
            compute_snp_addresses([], ["S1", "S2"], thresholds=bad_thresholds)


# ---------------------------------------------------------------------------
# W12-S01-3: genome_qc RED-gate fail-closed hardening & error status handling
# ---------------------------------------------------------------------------


def test_w12_s01_3_genome_qc_red_gate_integrity_and_error_status() -> None:
    # 1) Failed checkm2 without metrics must NOT shadow RED taxonomy_validation or snv.checkm2
    shadow_tax = {
        "steps": {
            "checkm2": {"status": "failed", "reason": "timeout"},
            "taxonomy_validation": {
                "status": "ok",
                "checkm2": {"completeness": 65.0, "contamination": 35.0},
            },
        }
    }
    v_tax = extract_genome_qc_from_summary(shadow_tax)
    assert v_tax is not None and v_tax.status == "red" and v_tax.blocks_downstream is True
    assert is_red_genome_summary(shadow_tax) is True

    shadow_snv = {
        "steps": {
            "checkm2": {"status": "error", "reason": "diamond crash"},
            "snv": {
                "checkm2": {"completeness": 70.0, "contamination": 28.0},
            },
        }
    }
    assert is_red_genome_summary(shadow_snv) is True

    # Failed checkm2 with no other steps still returns yellow warning
    only_failed = {"steps": {"checkm2": {"status": "failed", "reason": "timeout"}}}
    v_only = extract_genome_qc_from_summary(only_failed)
    assert v_only is not None and v_only.status == "yellow" and v_only.warning is True

    # 2) Cached RED verdict with null optional fields must NEVER be dropped
    for null_red in (
        {"genome_qc": {"status": "red", "reasons": None}},
        {"genome_qc": {"status": "RED", "source": None, "thresholds": None, "tool_status": None}},
        {"genome_qc": {"status": "red", "blocks_downstream": None, "warning": None}},
        {"genome_qc": {"status": "red", "thresholds": "corrupt-type"}},
    ):
        v_red = extract_genome_qc_from_summary(null_red)
        assert v_red is not None and v_red.status == "red" and v_red.blocks_downstream is True
        assert is_red_genome_summary(null_red) is True

    # 3) status="error" handled consistently with status="failed"
    err_no_metrics = evaluate_genome_qc({"status": "error", "reason": "diamond crash"})
    assert err_no_metrics.status == "yellow"
    assert err_no_metrics.warning is True
    assert err_no_metrics.tool_status == "error"

    err_with_green = evaluate_genome_qc(
        {"status": "error", "completeness": 99.0, "contamination": 0.5}
    )
    assert err_with_green.status == "yellow"
    assert err_with_green.warning is True
    assert err_with_green.tool_status == "error"

    err_with_red = evaluate_genome_qc(
        {"status": "error", "completeness": 70.0, "contamination": 30.0}
    )
    assert err_with_red.status == "red"
    assert err_with_red.blocks_downstream is True

    # 4) Explicit cfg.enabled=False respected even for metric-less cached skipped_gate
    disabled = extract_genome_qc_from_summary(
        {"genome_qc": {"status": "red", "tool_status": "skipped_gate"}},
        GenomeQcConfig(enabled=False),
    )
    assert disabled is not None
    assert disabled.status == "unchecked"
    assert disabled.tool_status == "disabled"


# ---------------------------------------------------------------------------
# W12-S01-4: trace_bundle strict JSON, size caps, safe IDs, temp cleanup
# ---------------------------------------------------------------------------


def test_w12_s01_4_trace_bundle_rejects_infinity_nan_and_enforces_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Infinity/NaN in cgmlst_profile.json must raise ValueError (never OverflowError)
    cg_bytes = (
        b'{"scheme":"senterica_2","alleles":{"L1":Infinity},"n_called":Infinity,"n_total":1}\n'
    )
    inf_zip = _s01_write_raw_trace_zip(
        tmp_path / "inf.bacmap-trace.zip",
        {
            "schema": "bacmap.trace_bundle/1",
            "bundle_id": "trc_inf",
            "sample_id": "S1",
            "modalities": {
                "cgmlst": {
                    "included": True,
                    "file": "cgmlst_profile.json",
                    "sha256": sha256_bytes(cg_bytes),
                    "size_bytes": len(cg_bytes),
                    "scheme": "senterica_2",
                    "n_called": 1,
                    "n_total": 1,
                }
            },
        },
        cgmlst_bytes=cg_bytes,
    )
    with pytest.raises(ValueError, match="non-finite"):
        inspect_trace_bundle(inf_zip)
    with pytest.raises(ValueError, match="non-finite"):
        load_trace_bundle_for_compare(inf_zip, tmp_path / "ext_inf")

    # 2) write_trace_bundle sanitizes inf/fractional/negative alleles cleanly without OverflowError
    clean_zip = tmp_path / "clean.bacmap-trace.zip"
    write_trace_bundle(
        clean_zip,
        TraceBundleManifest(bundle_id="trc_clean", sample_id="S1"),
        cgmlst_payload={
            "scheme": "senterica_2",
            "alleles": {
                "L_inf": float("inf"),
                "L_ninf": float("-inf"),
                "L_nan": float("nan"),
                "L_frac": 1.9,
                "L_neg": -5,
                "L_ok": 7,
                "L_fint": 8.0,
            },
            "n_called": float("inf"),
            "n_total": float("-inf"),
        },
    )
    insp = inspect_trace_bundle(clean_zip, include_alleles=True)
    assert insp["cgmlst"]["alleles"] == {
        "L_fint": 8,
        "L_frac": None,
        "L_inf": None,
        "L_nan": None,
        "L_neg": None,
        "L_ninf": None,
        "L_ok": 7,
    }
    assert insp["cgmlst"]["n_called"] == 2
    assert insp["cgmlst"]["n_total"] == 7

    # 3) Combined uncompressed size enforced by write_trace_bundle
    monkeypatch.setattr(tb, "MAX_BUNDLE_UNCOMPRESSED_BYTES", 1024)
    skf = tmp_path / "near_limit.skf"
    skf.write_bytes(os.urandom(900))
    with pytest.raises(ValueError, match=r"size limit|max uncompressed"):
        write_trace_bundle(
            tmp_path / "oversized_combo.bacmap-trace.zip",
            TraceBundleManifest(bundle_id="trc_combo", sample_id="S1"),
            cgmlst_payload={"scheme": "senterica_2", "alleles": {"L1": 1, "L2": 2}},
            skf_path=skf,
        )
    assert not (tmp_path / "oversized_combo.bacmap-trace.zip").exists()

    # 4) Leading-dash / dotfile IDs and negative modality fields rejected
    for bad_kw in (
        {"bundle_id": "--evil", "sample_id": "S1"},
        {"bundle_id": ".hidden", "sample_id": "S1"},
        {"bundle_id": "trc_1", "sample_id": "--help"},
        {"bundle_id": "trc_1", "sample_id": ".bashrc"},
        {
            "bundle_id": "trc_1",
            "sample_id": "S1",
            "modalities": {
                "skf": {
                    "included": True,
                    "file": "sketch.skf",
                    "sha256": "a" * 64,
                    "size_bytes": -10,
                    "kmer_size": 31,
                }
            },
        },
        {
            "bundle_id": "trc_1",
            "sample_id": "S1",
            "modalities": {
                "skf": {
                    "included": True,
                    "file": "sketch.skf",
                    "sha256": "a" * 64,
                    "size_bytes": 10,
                    "kmer_size": -1,
                }
            },
        },
    ):
        with pytest.raises(ValidationError):
            TraceBundleManifest.model_validate(bad_kw)


def test_w12_s01_4_trace_bundle_temp_cleanup_on_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _interrupt(_src: Any, _dst: Any) -> None:
        raise KeyboardInterrupt("simulated interrupt")

    monkeypatch.setattr(tb.os, "replace", _interrupt)
    out = tmp_path / "interrupted.bacmap-trace.zip"
    with pytest.raises(KeyboardInterrupt):
        write_trace_bundle(
            out,
            TraceBundleManifest(bundle_id="trc_ki", sample_id="S1"),
            cgmlst_payload={"scheme": "s", "alleles": {"L1": 1}},
        )
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers == []
    assert not out.exists()


# ---------------------------------------------------------------------------
# W12-S01-5: pathogen_registry cache isolation/mtime & registry/selection contracts
# ---------------------------------------------------------------------------


def test_w12_s01_5_registry_cache_isolation_mtime_and_malformed_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Mutating get_workflow_tables() must NOT poison subsequent calls
    t1 = get_workflow_tables()
    t1.gspec_screens["SAL"].append("POISON_DB")
    t1.recombination_groups.append("POISON_GROUP")
    t1.snp_groups["salmonella"]["species"].append("POISON_SP")

    t2 = get_workflow_tables()
    assert "POISON_DB" not in t2.gspec_screens["SAL"]
    assert "POISON_GROUP" not in t2.recombination_groups
    assert "POISON_SP" not in t2.snp_groups["salmonella"]["species"]

    # 2) Modifying BACMAP_PATHOGEN_REGISTRY file at same path invalidates cache
    reg_file = tmp_path / "custom_pathogens.yaml"
    reg_file.write_text(
        "pathogens:\n  SAL:\n    display_name: v1\n    gside_labels: [Salmonella]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BACMAP_PATHOGEN_REGISTRY", str(reg_file))
    r1 = load_registry()
    assert r1.pathogens["SAL"].display_name == "v1"

    reg_file.write_text(
        "pathogens:\n  SAL:\n    display_name: v2_reloaded\n    gside_labels: [Salmonella]\n",
        encoding="utf-8",
    )
    r2 = load_registry()
    assert r2.pathogens["SAL"].display_name == "v2_reloaded"
    assert get_workflow_tables().signature == r2.signature()

    # 3) Strict regex (no trailing newline), UNK rejected, malformed YAML raises RegistryError
    assert _CODE_RE.fullmatch("SAL\n") is None
    bad_yamls = [
        "pathogens:\n  SAL: null\n",
        "pathogens:\n  - SAL\n",
        "pathogens:\n  123:\n    display_name: x\n    gside_labels: [Salmonella]\n",
        'pathogens:\n  "SAL\\n":\n    display_name: x\n    gside_labels: [Salmonella]\n',
        "pathogens:\n  UNK:\n    display_name: x\n    gside_labels: [Unknown]\n",
        (
            "pathogens:\n  SAL:\n    display_name: x\n"
            '    gside_labels: [Salmonella]\n    enabled: "false"\n'
        ),
        (
            "pathogens:\n  SAL:\n    display_name: x\n"
            '    gside_labels: [Salmonella]\n    plan:\n      snp: "false"\n'
        ),
        "pathogens: {}\nsnp_groups:\n  - bad\n",
        "pathogens: {}\nsnp_groups:\n  sal: null\n",
        "pathogens: {}\nsnp_groups:\n  sal:\n    ref: null\n    organism: Salmonella\n",
    ]
    for idx, content in enumerate(bad_yamls):
        p = tmp_path / f"bad_reg_{idx}.yaml"
        p.write_text(content, encoding="utf-8")
        with pytest.raises(RegistryError):
            load_registry(p)

    bad_utf8 = tmp_path / "bad_utf8.yaml"
    bad_utf8.write_bytes(b"\xff\xfeinvalid")
    with pytest.raises(RegistryError):
        load_registry(bad_utf8)


def test_w12_s01_5_tool_selection_and_catalog_contracts(tmp_path: Path) -> None:
    bad_utf8 = tmp_path / "bad_sel.yaml"
    bad_utf8.write_bytes(b"\xff\xfeinvalid")
    with pytest.raises(SelectionError):
        load_selection(bad_utf8)

    blocker = tmp_path / "file_blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    with pytest.raises(SelectionError):
        write_selection(ToolSelection(), blocker / "sub" / "tool_selection.yaml")

    with pytest.raises(SelectionError):
        parse_catalog({"providers": [{"name": "x", "kind": "invalid_kind"}]})

    cat = parse_catalog({"providers": [{"name": " card ", "records": True}]})
    assert "card" in cat
    assert cat["card"].name == "card"
    assert cat["card"].records is None

    doc = build_options(ToolSelection(), species=" unk ")
    assert [row.code for row in doc.species] == ["UNK"]

# ==========================================================================
# Slice S02
# ==========================================================================

def _s02_pid_is_running(pid: int) -> bool:
    """Return True only if *pid* is alive and not a dead zombie (state Z/X)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat_file = Path(f"/proc/{pid}/stat")
    if not Path("/proc").is_dir():
        return True
    try:
        stat_text = stat_file.read_text(encoding="utf-8")
    except OSError:
        return False
    after_comm = stat_text.rsplit(")", 1)[-1].split()
    return bool(after_comm) and after_comm[0] not in {"Z", "X"}


def _s02_random_dna(seed: int, length: int) -> str:
    # Deterministic synthetic DNA via LCG (avoids S311 non-crypto RNG lint).
    bases = "ACGT"
    state = seed & 0xFFFFFFFF
    out: list[str] = []
    for _ in range(length):
        state = (1664525 * state + 1013904223) & 0xFFFFFFFF
        out.append(bases[(state >> 16) & 3])
    return "".join(out)


def _s02_reference_summarize(
    contigs: list[tuple[str, int, float | None]],
) -> dict[str, object]:
    """Reference multi-pass implementation for exact equivalence checking."""
    from bacmap.core.analysis.assembly_qc import GC_BINS, LENGTH_BINS

    rows = [
        (name, length, gc)
        for name, length, gc in contigs
        if isinstance(length, int) and not isinstance(length, bool) and length > 0
    ]
    if not rows:
        return {}
    lengths = sorted((length for _n, length, _g in rows), reverse=True)
    total = sum(lengths)

    def nx(x: int) -> tuple[int, int]:
        target = total * x / 100
        acc = 0
        for idx, length in enumerate(lengths, 1):
            acc += length
            if acc >= target:
                return length, idx
        return lengths[-1], len(lengths)

    n50, l50 = nx(50)
    n75, l75 = nx(75)
    n90, l90 = nx(90)
    length_bins = [
        {
            "label": label,
            "count": sum(1 for L in lengths if low <= L and (high is None or high > L)),
            "bp": sum(L for L in lengths if low <= L and (high is None or high > L)),
        }
        for low, high, label in LENGTH_BINS
    ]
    gc_values = [
        (float(gc), length)
        for _n, length, gc in rows
        if gc is not None
        and not isinstance(gc, bool)
        and isinstance(gc, (int, float))
        and 0.0 <= float(gc) <= 100.0
    ]
    gc_bins = [
        {
            "label": label,
            "count": sum(1 for gc, _L in gc_values if low <= gc < high),
            "bp": sum(L for gc, L in gc_values if low <= gc < high),
        }
        for low, high, label in GC_BINS
    ]
    gc_bases = sum(L for _gc, L in gc_values)
    gc_mean = (
        round(sum(gc * L for gc, L in gc_values) / gc_bases, 2) if gc_bases else None
    )
    top = sorted(rows, key=lambda item: item[1], reverse=True)[:8]
    return {
        "source": "seqkit fx2tab",
        "count": len(rows),
        "total_length": total,
        "largest": lengths[0],
        "n50": n50,
        "l50": l50,
        "n75": n75,
        "l75": l75,
        "n90": n90,
        "l90": l90,
        "gc_mean": gc_mean,
        "length_bins": length_bins,
        "gc_bins": gc_bins,
        "nx": [{"x": x, "length": nx(x)[0]} for x in range(0, 101, 5)],
        "top_contigs": [
            {
                "name": (name.split()[0] if name else ""),
                "length": length,
                "gc": round(float(gc), 2)
                if gc is not None
                and not isinstance(gc, bool)
                and 0.0 <= float(gc) <= 100.0
                else None,
            }
            for name, length, gc in top
        ],
    }


# ---------------------------------------------------------------------------
# W12-S02-1: read_mapper bundled short-flag bypass, non-UTF-8 stderr & PG kill
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_args",
    [
        "-Yd /tmp/hijack.mmi",
        "-Yd/tmp/hijack.mmi",
        "-Co /tmp/hijack.sam",
        "-ao /tmp/hijack.sam",
        "-aYo /tmp/hijack.sam",
        "-j /etc/passwd",
        "-Yj /etc/passwd",
        "--alt /etc/passwd",
        "--alt=/etc/passwd",
        "-- /etc/passwd",
    ],
)
def test_w12_s02_1_safe_extra_args_rejects_bundled_and_file_flags(bad_args: str) -> None:
    with pytest.raises(ValueError, match="disallowed extra_args flag"):
        _safe_extra_args(bad_args)


def test_w12_s02_1_safe_extra_args_allows_legitimate_flags() -> None:
    assert _safe_extra_args("-Y -K 100000") == ["-Y", "-K", "100000"]
    assert _safe_extra_args("-x asm5 --secondary=no --MD") == [
        "-x",
        "asm5",
        "--secondary=no",
        "--MD",
    ]
    assert _safe_extra_args("-O 4,24 -E 2,1 -k 15 -w 10") == [
        "-O",
        "4,24",
        "-E",
        "2,1",
        "-k",
        "15",
        "-w",
        "10",
    ]


def test_w12_s02_1_mappers_reject_bundled_short_flags_before_exec(tmp_path: Path) -> None:
    ref = tmp_path / "ref.fa"
    ref.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    fq = tmp_path / "r1.fq"
    fq.write_text("@r1\nACGTACGT\n+\nIIIIIIII\n", encoding="utf-8")
    hijack = tmp_path / "hijack.out"
    with pytest.raises(ValueError, match="disallowed extra_args flag"):
        Minimap2ReadMapper().map(
            [str(fq)], str(ref), str(tmp_path / "out1.bam"), extra_args=f"-Yd {hijack}"
        )
    with pytest.raises(ValueError, match="disallowed extra_args flag"):
        BwaReadMapper().map(
            [str(fq)], str(ref), str(tmp_path / "out2.bam"), extra_args=f"-Co {hijack}"
        )
    assert not hijack.exists()


def test_w12_s02_1_run_align_and_sort_handles_non_utf8_stderr_and_kills_pgroup(
    tmp_path: Path,
) -> None:
    # 1. Non-UTF-8 byte in aligner stderr must not crash a successful alignment.
    aligner_cmd = [
        sys.executable,
        "-c",
        "import sys; sys.stderr.buffer.write(b'warn: \\xff\\xfe bad\\n'); "
        "sys.stdout.write('@HD\\tVN:1.6\\n')",
    ]
    def _drain_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        stdin = kwargs.get("stdin")
        if stdin is not None and hasattr(stdin, "read"):
            stdin.read()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch("bacmap.core.engine.read_mapper.which", return_value="/fake/samtools"),
        patch(
            "bacmap.core.engine.read_mapper.subprocess.run",
            side_effect=_drain_run,
        ),
    ):
        _run_align_and_sort(aligner_cmd, str(tmp_path / "ok.bam"), 1, "test-aligner")

    # 2. Timeout must kill the aligner's entire process group (including grandchildren).
    pid_file = tmp_path / "grandchild.pid"
    wrapper_cmd = [
        sys.executable,
        "-c",
        (
            "import subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(gc.pid))\n"
            "time.sleep(30)\n"
        ),
    ]

    def _timeout_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip().isdigit():
                break
            time.sleep(0.05)
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=600)

    with (
        patch("bacmap.core.engine.read_mapper.which", return_value="/fake/samtools"),
        patch("bacmap.core.engine.read_mapper.subprocess.run", side_effect=_timeout_run),
        pytest.raises(RuntimeError, match="samtools sort timed out"),
    ):
        _run_align_and_sort(wrapper_cmd, str(tmp_path / "to.bam"), 1, "wrapper-aligner")

    gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3.0
    alive = True
    while time.monotonic() < deadline:
        if not _s02_pid_is_running(gc_pid):
            alive = False
            break
        time.sleep(0.05)
    if alive:
        os.kill(gc_pid, signal.SIGKILL)
    assert alive is False


# ---------------------------------------------------------------------------
# W12-S02-2: Real-binary skani / kma / sourmash backends & NaN filtering
# ---------------------------------------------------------------------------


def test_w12_s02_2_skani_parses_v03_headers_legacy_headers_and_real_binary(
    tmp_path: Path,
) -> None:
    # Unit: v0.3 header with non-numeric Ref_name + NaN row skipped
    v03_out = (
        "Ref_file\tQuery_file\tANI\tAlign_fraction_ref\tAlign_fraction_query\tRef_name\tQuery_name\n"
        "/db/r1.fa\t/q.fa\t99.42\t95.00\t98.10\tc1\tq1\n"
        "/db/r2.fa\t/q.fa\tNaN\t90.00\t90.00\tc2\tq1\n"
    )
    with (
        patch("bacmap.core.engine.backends.skani.which", return_value="/fake/skani"),
        patch(
            "bacmap.core.engine.backends.skani.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, v03_out, ""),
        ),
    ):
        hits = SkaniBackend().search(tmp_path / "q.fa", tmp_path / "db")
    assert len(hits) == 1
    assert hits[0].ref == "/db/r1.fa"
    assert hits[0].ani == pytest.approx(99.42)
    assert hits[0].aligned_fraction == pytest.approx(98.10)

    # Unit: legacy header still supported
    legacy_out = (
        "ref_filename\tquery_filename\tANI\tEstimated_query_aligned_fraction\n"
        "/db/old.fa\t/q.fa\t97.5\t88.0\n"
    )
    with (
        patch("bacmap.core.engine.backends.skani.which", return_value="/fake/skani"),
        patch(
            "bacmap.core.engine.backends.skani.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, legacy_out, ""),
        ),
    ):
        legacy_hits = SkaniBackend().search(tmp_path / "q.fa", tmp_path / "db")
    assert len(legacy_hits) == 1
    assert legacy_hits[0].ani == pytest.approx(97.5)
    assert legacy_hits[0].aligned_fraction == pytest.approx(88.0)

    # Real binary end-to-end check
    if not shutil.which("skani"):
        pytest.skip("skani binary not on PATH")
    fa = tmp_path / "g50k.fa"
    fa.write_text(f">c1\n{_s02_random_dna(42, 50_000)}\n", encoding="utf-8")
    db = tmp_path / "skani_db"
    subprocess.run(
        ["skani", "sketch", str(fa), "-o", str(db)],
        check=True,
        capture_output=True,
    )
    real_hits = SkaniBackend().search(fa, db)
    assert len(real_hits) == 1
    assert real_hits[0].ani == pytest.approx(100.0)
    assert 95.0 <= real_hits[0].aligned_fraction <= 100.0


def test_w12_s02_2_kma_real_binary_and_nan_threshold_filter(tmp_path: Path) -> None:
    backend_mock = KmaBackend.__new__(KmaBackend)
    res_nan = tmp_path / "nan_test.res"
    res_nan.write_text(
        "#Template\tTemplate_Identity\tTemplate_Coverage\tDepth\n"
        "gene_nan\tNaN\tNaN\tInf\n"
        "gene_ok\t99.0\t98.0\t12.5\n",
        encoding="utf-8",
    )
    filtered = backend_mock._parse_res(
        tmp_path / "nan_test", min_coverage=90.0, min_identity=95.0
    )
    assert [h.subject_id for h in filtered] == ["gene_ok"]

    unfiltered = backend_mock._parse_res(
        tmp_path / "nan_test", min_coverage=0.0, min_identity=0.0
    )
    assert len(unfiltered) == 2
    assert unfiltered[0].identity == 0.0
    assert unfiltered[0].query_coverage == 0.0
    assert unfiltered[0].bit_score == 0.0

    if not shutil.which("kma"):
        pytest.skip("kma binary not on PATH")
    seq = _s02_random_dna(42, 1000)
    fa = tmp_path / "gene.fa"
    fa.write_text(f">db~~~blaCTX-M-15~~~ACC1~~~beta-lactamase\n{seq}\n", encoding="utf-8")
    fq = tmp_path / "reads.fq"
    fq.write_text(
        "".join(f"@r{i}\n{seq[i : i + 150]}\n+\n{'I' * 150}\n" for i in range(0, 850, 25)),
        encoding="utf-8",
    )
    kb = KmaBackend(threads=2)
    kidx = kb.make_index(fa, tmp_path / "kdb")
    real_hits = kb.find(fq, kidx, min_coverage=80.0, min_identity=90.0)
    assert len(real_hits) == 1
    assert "blaCTX-M-15" in real_hits[0].subject_id
    assert real_hits[0].identity >= 90.0


def test_w12_s02_2_sourmash_real_binary_and_csv_parsing(tmp_path: Path) -> None:
    real_csv = (
        "similarity,md5,filename,name,query_filename,query_name,query_md5,ani\n"
        "0.92,aaa,/ref.sig,ref_strain,/q.fa,q_strain,bbb,0.99\n"
        "NaN,ccc,/bad.sig,bad_strain,/q.fa,q_strain,bbb,\n"
    )
    with (
        patch("bacmap.core.engine.backends.kmer.which", return_value="/fake/sourmash"),
        patch(
            "bacmap.core.engine.backends.kmer.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, real_csv, ""),
        ) as run_mock,
    ):
        sb_mock = SourmashBackend(kmer_size=21, scaled=100)
        dists = sb_mock.distance(tmp_path / "q.sig", tmp_path / "r.sig", threshold=0.1)
    assert "--csv" not in run_mock.call_args[0][0]
    assert "-q" in run_mock.call_args[0][0]
    assert len(dists) == 1
    assert dists[0].query_id == "q_strain"
    assert dists[0].reference_id == "ref_strain"
    assert dists[0].distance == pytest.approx(0.08, abs=1e-6)
    assert dists[0].shared_hashes == 92

    if not shutil.which("sourmash"):
        pytest.skip("sourmash binary not on PATH")
    fa = tmp_path / "sm.fa"
    fa.write_text(f">g1\n{_s02_random_dna(42, 5000)}\n", encoding="utf-8")
    sb = SourmashBackend(kmer_size=21, scaled=10)
    sig = sb.sketch(fa, tmp_path / "g1.sig", name="g1")
    real_dists = sb.distance(sig, sig, threshold=0.1)
    assert len(real_dists) == 1
    assert real_dists[0].query_id == "g1"
    assert real_dists[0].reference_id == "g1"
    assert real_dists[0].distance == pytest.approx(0.0, abs=1e-6)


# ---------------------------------------------------------------------------
# W12-S02-3: NLI Reflector species word boundaries, newline negation & threshold
# ---------------------------------------------------------------------------


def test_w12_s02_3_species_regex_avoids_colistin_colitis_false_positives() -> None:
    sal_facts = StrainFacts(
        sample_id="S1",
        species="Salmonella",
        mlst_st="11",
        serotype="Enteritidis",
        amr_genes=("mcr-1", "blaCTX-M-15"),
        virulence_genes=(),
        plasmids=(),
    )
    for text in (
        "This Salmonella enterica ST11 isolate carries the colistin resistance gene mcr-1.",
        "The patient presented with severe colitis caused by Salmonella enterica ST11.",
        "Acute colitis linked to Salmonella enterica ST11 carrying mcr-1.",
    ):
        res = reflect(text, sal_facts)
        sp_claims = [c.value for c in decompose_claims(text) if str(c.claim_type) == "species"]
        assert sp_claims == ["Salmonella"]
        assert res.contradicted_count == 0
        assert res.needs_human_review is False

    kp_claims = [
        c.value
        for c in decompose_claims("Klebsiella pneumoniae colistin resistance mediated by mcr-1.")
        if str(c.claim_type) == "species"
    ]
    assert kp_claims == ["Klebsiella pneumoniae"]

    # True E. coli mentions (including CJK-adjacent) still match.
    for valid_text in (
        "该株为E. coli菌株",
        "Escherichia coli ST131",
        "Detected E.coli and 大肠埃希菌",
    ):
        sp = [c.value for c in decompose_claims(valid_text) if str(c.claim_type) == "species"]
        assert "E. coli" in sp


def test_w12_s02_3_negation_does_not_bleed_across_newlines_and_validates_threshold() -> None:
    sal_facts = StrainFacts(
        sample_id="S1",
        species="Salmonella",
        mlst_st="11",
        serotype="Enteritidis",
        amr_genes=("blaCTX-M-15",),
        virulence_genes=(),
        plasmids=(),
    )
    bullet_text = "- 物种：沙门菌\n- 质粒：无\n- blaCTX-M-15"
    res = reflect(bullet_text, sal_facts)
    assert res.contradicted_count == 0
    assert res.needs_human_review is False

    # Same-line negation still works.
    neg_res = reflect("该菌株为沙门菌，未检出 blaCTX-M-15。", sal_facts)
    assert neg_res.contradicted_count == 1
    assert neg_res.needs_human_review is True

    # Non-finite / out-of-range / bool thresholds rejected loudly.
    bad_thresholds: list[Any] = [float("nan"), float("inf"), float("-inf"), -0.1, 1.5, True]
    for bad_thr in bad_thresholds:
        with pytest.raises(ValueError, match="threshold"):
            reflect("This isolate is E. coli ST999.", sal_facts, threshold=bad_thr)


# ---------------------------------------------------------------------------
# W12-S02-4: assembly_qc fallback, corrupt TSV, GC range, bool & single-pass
# ---------------------------------------------------------------------------


def test_w12_s02_4_summary_metrics_and_summary_view_fallback_on_empty_or_bool_stats() -> None:
    quast_tsv = (
        "Assembly\t# contigs\tTotal length\tGC (%)\tN50\n"
        "S1\t12\t4850000\t52.14\t450000\n"
    )
    assert is_usable({"gc_mean": True}) is False
    assert is_usable({"gc_mean": False}) is False
    assert is_usable({"gc_mean": float("nan")}) is False
    assert is_usable({"gc_mean": None}) is True  # preserves existing contract

    for bad_stats in (
        {"source": "seqkit", "error": "empty"},
        {"total_length": None, "count": None, "gc_mean": None},
        {"total_length": None, "count": None, "gc_mean": True},
    ):
        steps = {"assembly_contig_stats": bad_stats, "assembly_quast": quast_tsv}
        sm = summary_metrics(steps)
        assert sm == {"genome_size": 4850000, "contigs": 12, "gc_pct": 52.14}
        sv = SummaryView.from_payload({"sample": "S1", "steps": steps})
        assert sv.contig_count == 12
        assert sv.genome_size == 4850000
        assert sv.gc_percent == pytest.approx(52.14)
        assert sv.n50 == 450000


def test_w12_s02_4_corrupt_tsv_fallback_out_of_range_gc_bool_and_equivalence(
    tmp_path: Path,
) -> None:
    asm_dir = tmp_path / "assembly"
    asm_dir.mkdir()
    (asm_dir / "contig_stats.tsv").write_bytes(b"\xff\xfe\x00corrupt\n")
    (asm_dir / "S1.fasta").write_text(">c1\n" + "ACGT" * 250 + "\n", encoding="utf-8")

    # Corrupt binary TSV must return {} and allow load() to fall back to FASTA.
    assert from_seqkit_tsv(asm_dir / "contig_stats.tsv") == {}
    loaded = load(tmp_path)
    assert loaded["source"] == "fasta fallback"
    assert loaded["total_length"] == 1000
    assert loaded["gc_mean"] == pytest.approx(50.0)

    # Out-of-range GC% must be dropped (not averaged into a fake plausible gc_mean).
    bad_gc = asm_dir / "bad_gc.tsv"
    bad_gc.write_text("#name\tlength\tGC\nc1\t1000\t150.0\nc2\t1000\t-5.0\n", encoding="utf-8")
    res_gc = from_seqkit_tsv(bad_gc)
    assert res_gc["gc_mean"] is None
    assert sum(b["count"] for b in res_gc["gc_bins"]) == 0

    # Bool length / GC rejected.
    bool_contigs: list[tuple[str, int, float | None]] = [("c1", True, True)]
    assert summarize(bool_contigs) == {}
    assert summarize([("c1", 500, True)])["gc_mean"] is None

    # Exact equivalence between single-pass summarize() and reference multi-pass.
    sample_contigs: list[tuple[str, int, float | None]] = [
        ("c_tie_a desc", 500_000, 52.3),
        ("c_tie_b desc", 500_000, 48.1),
        ("c_big", 1_500_000, 60.0),
        ("c_small", 999, 29.9),
        ("c_edge", 1_000, 30.0),
        ("c_none", 25_000, None),
        ("c_bad_gc", 10_000, 105.0),
        ("c_zero_gc", 5_000, 0.0),
        ("c_hundred_gc", 5_000, 100.0),
    ]
    assert summarize(sample_contigs) == _s02_reference_summarize(sample_contigs)


# ---------------------------------------------------------------------------
# W12-S02-5: bacmap.config non-table paths, expanduser, whitespace env vars
# ---------------------------------------------------------------------------


def test_w12_s02_5_config_malformed_paths_expanduser_and_whitespace_envs(
    tmp_path: Path,
) -> None:
    # 1. Non-table `paths = "..."` and `paths = []` must not crash import bacmap.config.
    for toml_body in ('paths = "/srv/bacmap/data"\n', "paths = []\n"):
        home = tmp_path / f"h_{abs(hash(toml_body))}"
        home.mkdir()
        cfg = home / "config.toml"
        cfg.write_text(toml_body, encoding="utf-8")
        env = dict(os.environ)
        env["BACMAP_HOME"] = str(home)
        env["BACMAP_CONFIG"] = str(cfg)
        env.pop("BACMAP_DATA_DIR", None)
        proc = subprocess.run(
            [sys.executable, "-c", "import bacmap.config as c; print(c.DATA_DIR)"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert Path(proc.stdout.strip()) == (home / "data").resolve()

    # 2. BACMAP_ENV_LOCK with `~` expands home directory instead of $PWD/~.
    clean_home = tmp_path / "clean_home"
    clean_home.mkdir()
    env2 = dict(os.environ)
    env2["BACMAP_HOME"] = str(clean_home)
    env2.pop("BACMAP_CONFIG", None)
    env2["BACMAP_ENV_LOCK"] = "~/my_pixi.lock"
    proc2 = subprocess.run(
        [sys.executable, "-c", "import bacmap.config as c; print(c.env_lock_path())"],
        env=env2,
        capture_output=True,
        text=True,
        cwd=str(clean_home),
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert Path(proc2.stdout.strip()) == (Path.home() / "my_pixi.lock").resolve()

    # 3. Whitespace-only BACMAP_CONFIG / BACMAP_ENV_LOCK fall back cleanly.
    env3 = dict(os.environ)
    env3["BACMAP_HOME"] = str(clean_home)
    env3["BACMAP_CONFIG"] = "   "
    env3["BACMAP_ENV_LOCK"] = "   "
    env3.pop("PIXI_PROJECT_ROOT", None)
    proc3 = subprocess.run(
        [
            sys.executable,
            "-c",
            "import bacmap.config as c; print(c.config_path()); print(c.env_lock_path())",
        ],
        env=env3,
        capture_output=True,
        text=True,
        cwd=str(clean_home),
        check=False,
    )
    assert proc3.returncode == 0, proc3.stderr
    out_lines = proc3.stdout.strip().splitlines()
    assert not out_lines[0].endswith("/   ")
    assert out_lines[1] == "None"

# ==========================================================================
# Slice S03
# ==========================================================================

def _s03_write_samples(home: Path, rows: list[str]) -> None:
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    body = "sample\tisolate\tspecimen\n" + "\n".join(rows) + "\n"
    (cfg / "samples.tsv").write_text(body, encoding="utf-8")


# ---------------------------------------------------------------------------
# W12-S03-1: ImportJobService.file_path confinement & edit duplicate guard
# ---------------------------------------------------------------------------


def test_w12_s03_1_import_jobs_confinement_and_operation_guard(tmp_path: Path) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.tsv"
    secret.write_text("strain_id\tprovince\nS1\tSecret\n", encoding="utf-8")

    imports_dir = home / "imports"
    imports_dir.mkdir(parents=True)

    # Legitimate upload under <home>/imports/<job_id>/
    good_dir = imports_dir / "job_ok"
    good_dir.mkdir()
    good_file = good_dir / "upload.tsv"
    good_file.write_text("strain_id\nS1\n", encoding="utf-8")

    # Nested intermediate symlink inside legitimate job_dir
    nested_dir = imports_dir / "job_nested_sym"
    nested_dir.mkdir()
    (nested_dir / "sub").symlink_to(outside)

    # Intermediate directory symlink at <home>/imports/<job_id>
    (imports_dir / "job_symdir").symlink_to(outside)

    # External symlink pointing INTO legitimate job_dir
    ext_alias = tmp_path / "ext_alias"
    ext_alias.symlink_to(good_dir)

    with ImportJobService(db) as svc:
        svc.create(
            job_id="job_ok",
            filename="upload.tsv",
            file_sha256="abc",
            file_path=good_file,
            created_by="alice",
            sheet_args={},
            summary={},
            errors=[],
        )
        svc.create(
            job_id="job_nested_sym",
            filename="secret.tsv",
            file_sha256="abc",
            file_path=nested_dir / "sub" / "secret.tsv",
            created_by="alice",
            sheet_args={},
            summary={},
            errors=[],
        )
        svc.create(
            job_id="job_symdir",
            filename="secret.tsv",
            file_sha256="abc",
            file_path=imports_dir / "job_symdir" / "secret.tsv",
            created_by="alice",
            sheet_args={},
            summary={},
            errors=[],
        )
        svc.create(
            job_id="job_outside",
            filename="secret.tsv",
            file_sha256="abc",
            file_path=secret,
            created_by="alice",
            sheet_args={},
            summary={},
            errors=[],
        )
        svc.create(
            job_id="job_rel",
            filename="secret.tsv",
            file_sha256="abc",
            file_path="relative/secret.tsv",
            created_by="alice",
            sheet_args={},
            summary={},
            errors=[],
        )
        svc.create(
            job_id="job_ext_alias",
            filename="upload.tsv",
            file_sha256="abc",
            file_path=ext_alias / "upload.tsv",
            created_by="alice",
            sheet_args={},
            summary={},
            errors=[],
        )
        with sqlite3.connect(db) as raw:
            raw.execute(
                "INSERT INTO import_jobs (job_id, filename, file_sha256, file_path,"
                " status, created_by, created_at, updated_at, kind)"
                " VALUES ('../../outside', 'secret.tsv', 'abc', ?, 'pending_review',"
                " 'alice', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 'import')",
                (str(secret),),
            )

        assert svc.file_path("job_ok") == good_file.resolve()
        assert svc.file_path("job_nested_sym") is None
        assert svc.file_path("job_symdir") is None
        assert svc.file_path("job_outside") is None
        assert svc.file_path("job_rel") is None
        assert svc.file_path("job_ext_alias") is None
        assert svc.file_path("../../outside") is None

        # Duplicate pending edit guard cannot be bypassed by spoofing summary.operation
        svc.create(
            job_id="edit_1",
            filename="specimen:SP1",
            file_sha256="",
            file_path=None,
            created_by="alice",
            sheet_args={},
            summary={"operation": "specimen_metadata"},
            errors=[],
            kind="edit",
            payload=[{"kind": "specimen_metadata", "specimen_id": "SP1", "data": {"a": 1}}],
            target_type="specimen",
            target_id="SP1",
            base_version="v1",
        )
        with pytest.raises(ValueError, match="pending proposal already exists"):
            svc.create(
                job_id="edit_2_spoof",
                filename="specimen:SP1",
                file_sha256="",
                file_path=None,
                created_by="bob",
                sheet_args={},
                summary={"operation": "lab_result"},
                errors=[],
                kind="edit",
                payload=[{"kind": "specimen_metadata", "specimen_id": "SP1", "data": {"a": 2}}],
                target_type="specimen",
                target_id="SP1",
                base_version="v1",
            )
        with pytest.raises(ValueError, match="pending proposal already exists"):
            svc.create(
                job_id="edit_3_mixed",
                filename="specimen:SP1",
                file_sha256="",
                file_path=None,
                created_by="bob",
                sheet_args={},
                summary={"operation": "lab_result"},
                errors=[],
                kind="edit",
                payload=[
                    {"kind": "lab_result", "strain_id": "SP1"},
                    {"kind": "specimen_metadata", "specimen_id": "SP1", "data": {"a": 3}},
                ],
                target_type="specimen",
                target_id="SP1",
                base_version="v1",
            )
        # Pure lab_result proposals still permit multiple pending rows on the same target.
        for jid in ("lab_1", "lab_2"):
            created = svc.create(
                job_id=jid,
                filename="specimen:SP1",
                file_sha256="",
                file_path=None,
                created_by="alice",
                sheet_args={},
                summary={"operation": "lab_result"},
                errors=[],
                kind="edit",
                payload=[{"kind": "lab_result", "strain_id": "SP1"}],
                target_type="specimen",
                target_id="SP1",
                base_version="",
            )
            assert created["status"] == "pending_review"


# ---------------------------------------------------------------------------
# W12-S03-2: datasets.py source TOCTOU, symlink/FIFO O_NOFOLLOW|O_NONBLOCK
# ---------------------------------------------------------------------------


def test_w12_s03_2_datasets_toctou_symlink_fifo_and_mid_hash_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "gom.sqlite"

    # A. Mid-hash source mutation is rejected and leaves no row in datasets
    f_mut = tmp_path / "mutated.fq"
    f_mut.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    orig_hash_reg = ds_mod._hash_regular_file

    def mutate_after_read(path: Path) -> tuple[str, os.stat_result]:
        digest, st = orig_hash_reg(path)
        if path == f_mut.resolve():
            path.write_text("@r1\nTTTTTTTT\n+\nIIIIIIII\n", encoding="utf-8")
        return digest, st

    with DatasetRegistry(db) as reg:
        monkeypatch.setattr(ds_mod, "_hash_regular_file", mutate_after_read)
        with pytest.raises(ValueError, match="changed during hashing"):
            reg.register(f_mut, registered_by="alice", data_class="D3")
        monkeypatch.setattr(ds_mod, "_hash_regular_file", orig_hash_reg)
        assert reg.list_all() == []

    # B. Symlink swap between hashing and _register_locked INSERT is rejected
    f_swap = tmp_path / "swap.fq"
    f_swap.write_text("@r2\nGGGG\n+\nIIII\n", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")

    with DatasetRegistry(db) as reg:
        orig_locked = reg._register_locked

        def swap_to_symlink(*args: Any, **kwargs: Any) -> Any:
            f_swap.unlink()
            f_swap.symlink_to(secret)
            return orig_locked(*args, **kwargs)

        monkeypatch.setattr(reg, "_register_locked", swap_to_symlink)
        with pytest.raises(ValueError, match=r"not a regular file|changed"):
            reg.register(f_swap, registered_by="alice", data_class="D3")
        monkeypatch.setattr(reg, "_register_locked", orig_locked)
        assert reg.list_all() == []

    # C. Symlink swapped between _collect_regular_files and open is blocked by O_NOFOLLOW
    dir_c = tmp_path / "dir_c"
    dir_c.mkdir()
    inner = dir_c / "a.fq"
    inner.write_text("ORIGINAL", encoding="utf-8")
    orig_collect = ds_mod._collect_regular_files

    def swap_after_collect(root: Path, kind: str) -> list[tuple[Path, str]]:
        files = orig_collect(root, kind)
        inner.unlink()
        inner.symlink_to(secret)
        return files

    monkeypatch.setattr(ds_mod, "_collect_regular_files", swap_after_collect)
    with pytest.raises(ValueError, match="cannot open regular dataset file"):
        ds_mod._hash_dataset(dir_c, "dir")
    monkeypatch.setattr(ds_mod, "_collect_regular_files", orig_collect)

    # D. FIFO swapped between _collect_regular_files and open fails immediately (O_NONBLOCK)
    dir_fifo = tmp_path / "dir_fifo"
    dir_fifo.mkdir()
    fifo_target = dir_fifo / "pipe.fq"
    fifo_target.write_text("DATA", encoding="utf-8")

    def swap_to_fifo(root: Path, kind: str) -> list[tuple[Path, str]]:
        files = orig_collect(root, kind)
        fifo_target.unlink()
        os.mkfifo(fifo_target)
        return files

    monkeypatch.setattr(ds_mod, "_collect_regular_files", swap_to_fifo)
    with pytest.raises(ValueError, match=r"not regular|cannot open"):
        ds_mod._hash_dataset(dir_fifo, "dir")
    monkeypatch.setattr(ds_mod, "_collect_regular_files", orig_collect)

    # E. Missing dataset file after registration still reports ("missing") via check()
    f_ok = tmp_path / "ok.fq"
    f_ok.write_text("@r3\nCCCC\n+\nIIII\n", encoding="utf-8")
    with DatasetRegistry(db) as reg:
        ds_ok = reg.register(f_ok, registered_by="alice", data_class="D3")
        assert reg.check(ds_ok.dataset_id) == (True, "registered")
        f_ok.unlink()
        assert reg.check(ds_ok.dataset_id) == (False, "missing")


# ---------------------------------------------------------------------------
# W12-S03-3: UserService single-snapshot auth, throttled token touch, purge
# ---------------------------------------------------------------------------


def test_w12_s03_3_users_single_snapshot_auth_throttle_and_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as admin:
        admin.create("admin1", "AdminPass123!", role=Role.ADMIN)
        alice = admin.create("alice", "AlicePass123!", role=Role.USER)
        sess_tok = admin.create_session(alice.user_id)
        api_tok = admin.create_api_token(alice.user_id, "ci-1")
        tok_id = admin.list_api_tokens(alice.user_id)[0]["id"]

        # A. Single-snapshot JOIN: resolve_session & resolve_api_token must NOT call self.get()
        with UserService(db) as reader:
            def forbid_get(_uid: str) -> Any:
                raise AssertionError("second-snapshot self.get() must not be called")

            monkeypatch.setattr(reader, "get", forbid_get)
            resolved_s = reader.resolve_session(sess_tok)
            assert resolved_s is not None and resolved_s[0].user_id == alice.user_id
            resolved_t = reader.resolve_api_token(api_tok)
            assert resolved_t is not None and resolved_t.user_id == alice.user_id

        # B. Throttle API token writes: first use writes last_used_at, next 24 calls do 0 writes
        api_tok2 = admin.create_api_token(alice.user_id, "ci-2")
        with UserService(db) as reader:
            before_changes = reader._conn.total_changes
            for _ in range(25):
                u = reader.resolve_api_token(api_tok2)
                assert u is not None and u.user_id == alice.user_id
            assert reader._conn.total_changes - before_changes == 1

            # Once last_used_at is >60s old, the next call performs 1 write
            stale_ts = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
            reader._conn.execute(
                "UPDATE api_tokens SET last_used_at = ? WHERE token_hash = ?",
                (stale_ts, UserService._token_hash(api_tok2)),
            )
            before_refresh = reader._conn.total_changes
            assert reader.resolve_api_token(api_tok2) is not None
            assert reader._conn.total_changes - before_refresh == 1

        # C. Concurrent revocation before UPDATE rejects auth & never mutates revoked row
        api_tok3 = admin.create_api_token(alice.user_id, "ci-3")
        tok3_id = next(
            t["id"] for t in admin.list_api_tokens(alice.user_id) if t["name"] == "ci-3"
        )
        with UserService(db) as reader:
            orig_conn = reader._conn

            class _s03_RevokeBeforeUpdateConn:
                def __getattr__(self, name: str) -> Any:
                    return getattr(orig_conn, name)

                def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
                    if "UPDATE api_tokens SET last_used_at" in sql:
                        assert admin.revoke_api_token(alice.user_id, tok3_id) is True
                    return orig_conn.execute(sql, params)

            monkeypatch.setattr(reader, "_conn", _s03_RevokeBeforeUpdateConn())
            assert reader.resolve_api_token(api_tok3) is None
            row_after = orig_conn.execute(
                "SELECT revoked_at, last_used_at FROM api_tokens WHERE token_id = ?",
                (tok3_id,),
            ).fetchone()
            assert row_after is not None
            assert str(row_after["revoked_at"]) != ""
            assert str(row_after["last_used_at"]) == ""

        # D. Concurrent session delete before last_seen_at UPDATE rejects auth
        sess_stale = admin.create_session(alice.user_id)
        stale_seen = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
        admin._conn.execute(
            "UPDATE web_sessions SET last_seen_at = ? WHERE session_hash = ?",
            (stale_seen, UserService._session_hash(sess_stale)),
        )
        with UserService(db) as reader:
            orig_conn = reader._conn

            class _s03_DeleteSessionBeforeTouchConn:
                def __getattr__(self, name: str) -> Any:
                    return getattr(orig_conn, name)

                def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
                    if "UPDATE web_sessions SET last_seen_at" in sql:
                        admin.set_password(alice.user_id, "RotatedPass789!")
                    return orig_conn.execute(sql, params)

            monkeypatch.setattr(reader, "_conn", _s03_DeleteSessionBeforeTouchConn())
            assert reader.resolve_session(sess_stale) is None

        # E. purge_expired_sessions purges +08:00, Z, naive, and malformed expired sessions
        admin.revoke_user_sessions(alice.user_id)
        tz_plus8 = timezone(timedelta(hours=8))
        expired_plus8 = (datetime.now(UTC) - timedelta(hours=1)).astimezone(tz_plus8).isoformat()
        expired_z = (datetime.now(UTC) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        expired_naive = (datetime.now(UTC) - timedelta(minutes=5)).replace(tzinfo=None).isoformat()
        valid_plus8 = (datetime.now(UTC) + timedelta(hours=2)).astimezone(tz_plus8).isoformat()

        s1 = admin.create_session(alice.user_id)
        s2 = admin.create_session(alice.user_id)
        s3 = admin.create_session(alice.user_id)
        s4 = admin.create_session(alice.user_id)
        s_keep = admin.create_session(alice.user_id)
        with sqlite3.connect(db) as raw:
            raw.execute(
                "UPDATE web_sessions SET expires_at = ? WHERE session_hash = ?",
                (expired_plus8, UserService._session_hash(s1)),
            )
            raw.execute(
                "UPDATE web_sessions SET expires_at = ? WHERE session_hash = ?",
                (expired_z, UserService._session_hash(s2)),
            )
            raw.execute(
                "UPDATE web_sessions SET expires_at = ? WHERE session_hash = ?",
                (expired_naive, UserService._session_hash(s3)),
            )
            raw.execute(
                "UPDATE web_sessions SET expires_at = 'not-a-timestamp' WHERE session_hash = ?",
                (UserService._session_hash(s4),),
            )
            raw.execute(
                "UPDATE web_sessions SET expires_at = ? WHERE session_hash = ?",
                (valid_plus8, UserService._session_hash(s_keep)),
            )
        purged = admin.purge_expired_sessions()
        assert purged == 4
        assert admin.resolve_session(s_keep) is not None
        assert admin.revoke_api_token(alice.user_id, tok_id) is False


# ---------------------------------------------------------------------------
# W12-S03-4: personal.py symlink rejection, atomic exclusive create, cleanup
# ---------------------------------------------------------------------------


def test_w12_s03_4_personal_symlink_exclusive_toctou_and_temp_cleanup(
    tmp_path: Path,
) -> None:
    # A. Symlinked personal.json is rejected on read/verify
    home_a = tmp_path / "home_a"
    home_a.mkdir()
    external = tmp_path / "attacker.json"
    attacker_key = "bk_attacker_key_1234567890"
    external.write_text(
        json.dumps(
            {
                "version": 1,
                "username": "owner",
                "key_hash": hash_password(attacker_key),
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    (home_a / "personal.json").symlink_to(external)
    assert personal.load_personal(home_a) is None
    assert personal.personal_ready(home_a) is False
    assert personal.verify_access_key(home_a, attacker_key) is False

    # B. Broken symlink raises FileExistsError on rotate=False
    home_b = tmp_path / "home_b"
    home_b.mkdir()
    (home_b / "personal.json").symlink_to(tmp_path / "does_not_exist.json")
    with pytest.raises(FileExistsError):
        personal.create_personal(home_b, rotate=False)

    # C. Concurrent create_personal(rotate=False) — strictly 1 wins, 1 gets FileExistsError
    for label, precreate_owner in (("fresh", False), ("existing_owner", True)):
        home_c = tmp_path / f"home_c_{label}"
        home_c.mkdir()
        if precreate_owner:
            personal.ensure_personal_owner(home_c)
        barrier = threading.Barrier(2)
        keys: list[str] = []
        errors: list[BaseException] = []

        def worker(
            target_home: Path = home_c,
            gate: threading.Barrier = barrier,
            out_keys: list[str] = keys,
            out_errors: list[BaseException] = errors,
        ) -> None:
            try:
                gate.wait(5)
                key, _ = personal.create_personal(target_home, rotate=False)
                out_keys.append(key)
            except BaseException as exc:
                out_errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(15)
        t2.join(15)
        assert len(keys) == 1
        assert len(errors) == 1 and isinstance(errors[0], FileExistsError)
        assert personal.verify_access_key(home_c, keys[0]) is True
        assert list(home_c.glob(".personal-*.tmp")) == []

    # D. Failed _atomic_write cleans up .personal-*.tmp
    home_d = tmp_path / "home_d"
    home_d.mkdir()
    with pytest.raises(TypeError):
        personal._atomic_write(home_d / "personal.json", {"bad": object()})
    assert list(home_d.glob(".personal-*.tmp")) == []

    # E. Rotation normalizes username and atomically revokes sessions + API tokens + bumps fence
    home_e = tmp_path / "home_e"
    home_e.mkdir()
    key1, acc1 = personal.create_personal(home_e, rotate=False, username="Owner")
    assert acc1.username == "owner"
    db_e = home_e / "data" / "bacmap.sqlite"
    with UserService(db_e) as users:
        owner = users.get_by_username("owner")
        assert owner is not None
        before_updated = owner.updated_at
        sess = users.create_session(owner.user_id)
        tok = users.create_api_token(owner.user_id, "personal-ci")
    key2, acc2 = personal.create_personal(home_e, rotate=True, username="Owner")
    assert key2 != key1 and acc2.username == "owner" and acc2.rotated_at != ""
    assert personal.verify_access_key(home_e, key1) is False
    assert personal.verify_access_key(home_e, key2) is True
    with UserService(db_e) as users:
        assert users.resolve_session(sess) is None
        assert users.resolve_api_token(tok) is None
        owner_after = users.get_by_username("owner")
        assert owner_after is not None and owner_after.updated_at > before_updated


# ---------------------------------------------------------------------------
# W12-S03-5: wetlab_targets & lab_results single read-snapshot isolation
# ---------------------------------------------------------------------------


def test_w12_s03_5_wetlab_targets_and_lab_results_snapshot_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    _s03_write_samples(home, ["LIB-1\tISO-1\tSP-1"])

    with SpecimenService(db) as sp:
        sp.ensure("SP-1", owner_user_id="alice")
    with SpecimenMetadataService(db) as sm:
        sm.upsert("SP-1", {"source": "clinical"})
    with IsolateService(db) as iso:
        iso.ensure("ISO-1", specimen_id="SP-1", owner_user_id="alice")
    with StrainMetadataService(db) as stm:
        stm.upsert("ISO-1", {"province": "Beijing"})
    with LibraryMetadataService(db) as lmeta:
        lmeta.upsert("LIB-1", {"platform": "ilm"})
    with LabResultService(db) as lab:
        lab_rec = lab.add("ISO-1", "pcr", "mecA", "POSITIVE")

    # A. target_owner("lab", ...) uses a single RO connection & preserves conflict detection
    orig_connect = sqlite3.connect
    connect_calls = 0

    def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connect_calls
        if args and str(home) in str(args[0]):
            connect_calls += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    assert wetlab_targets.target_owner(home, "lab", lab_rec.id) == "alice"
    assert connect_calls == 1
    monkeypatch.setattr(sqlite3, "connect", orig_connect)

    # B. Concurrent delete mid-target_version must read consistent pre-delete snapshot
    v_sp_before = wetlab_targets.target_version(home, "specimen", "SP-1")
    v_lib_before = wetlab_targets.target_version(home, "library", "LIB-1")
    orig_fetch_dict = wetlab_targets._fetch_dict

    def mutate_lib_mid_read(
        conn: sqlite3.Connection,
        table: str,
        id_column: str,
        target_id: str,
        *,
        tables: frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        if table == "specimens":
            with SpecimenService(db) as sp_w:
                sp_w.set_owner("SP-1", "bob")
        return orig_fetch_dict(conn, table, id_column, target_id, tables=tables)

    monkeypatch.setattr(wetlab_targets, "_fetch_dict", mutate_lib_mid_read)
    v_lib_during = wetlab_targets.target_version(home, "library", "LIB-1")
    monkeypatch.setattr(wetlab_targets, "_fetch_dict", orig_fetch_dict)
    assert v_lib_during == v_lib_before

    # Restore owner to alice, then test specimen delete mid-read
    with SpecimenService(db) as sp:
        sp.set_owner("SP-1", "alice")
    v_sp_before = wetlab_targets.target_version(home, "specimen", "SP-1")
    deleted = False

    def delete_sp_mid_read(
        conn: sqlite3.Connection,
        table: str,
        id_column: str,
        target_id: str,
        *,
        tables: frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        nonlocal deleted
        if table == "specimen_metadata" and not deleted:
            deleted = True
            with SpecimenService(db) as sp_w:
                sp_w.delete("SP-1", force=True)
        return orig_fetch_dict(conn, table, id_column, target_id, tables=tables)

    monkeypatch.setattr(wetlab_targets, "_fetch_dict", delete_sp_mid_read)
    v_sp_during = wetlab_targets.target_version(home, "specimen", "SP-1")
    monkeypatch.setattr(wetlab_targets, "_fetch_dict", orig_fetch_dict)
    assert v_sp_during == v_sp_before
    assert wetlab_targets.target_version(home, "specimen", "SP-1") == wetlab_targets.ABSENT

    # C. Conflict detection still raises IdentityConflictError in target_owner("lab", ...)
    with SpecimenService(db) as sp:
        sp.ensure("SP-CONFLICT", owner_user_id="carol")
    with IsolateService(db) as iso:
        iso.set_specimen("ISO-1", "SP-CONFLICT")
    with pytest.raises(IdentityConflictError):
        wetlab_targets.target_owner(home, "lab", lab_rec.id)

    # D. LabResultService.search(strain_ids=...) with >500 IDs maintains one snapshot across chunks
    with LabResultService(db) as lab:
        r0 = lab.add("ISO-0000", "pcr", "vanA", "POSITIVE")
        r600 = lab.add("ISO-0600", "pcr", "vanA", "NEGATIVE")
        ids = [f"ISO-{i:04d}" for i in range(605)]
        orig_conn = lab._conn
        chunk_reads = 0

        class _s03_SwapBeforeChunk2Conn:
            def __getattr__(self, name: str) -> Any:
                return getattr(orig_conn, name)

            def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
                nonlocal chunk_reads
                if "FROM lab_results" in sql and "IN (" in sql:
                    chunk_reads += 1
                    if chunk_reads == 2:
                        with LabResultService(db) as writer:
                            writer._conn.execute("BEGIN IMMEDIATE")
                            writer._conn.execute(
                                "UPDATE lab_results SET result = 'NEGATIVE' WHERE id = ?",
                                (r0.id,),
                            )
                            writer._conn.execute(
                                "UPDATE lab_results SET result = 'POSITIVE' WHERE id = ?",
                                (r600.id,),
                            )
                            writer._conn.execute("COMMIT")
                return orig_conn.execute(sql, params)

        monkeypatch.setattr(lab, "_conn", _s03_SwapBeforeChunk2Conn())
        found = lab.search(category="pcr", test_name="vanA", result="POSITIVE", strain_ids=ids)
        monkeypatch.setattr(lab, "_conn", orig_conn)
        assert [r.strain_id for r in found] == ["ISO-0000"]
        assert orig_conn.in_transaction is False
        # After the concurrent commit, a fresh search observes the new snapshot cleanly.
        found_after = lab.search(
            category="pcr", test_name="vanA", result="POSITIVE", strain_ids=ids
        )
        assert [r.strain_id for r in found_after] == ["ISO-0600"]

# ==========================================================================
# Slice S04
# ==========================================================================

def _s04_valid_baseline_manifest(
    *,
    extra_top: dict[str, Any] | None = None,
    extra_rec: dict[str, Any] | None = None,
    feature_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    features: dict[str, Any] = {
        "species": "Salmonella enterica",
        "isolation_date": "2026-01-15",
        "sample_source": "food",
        "province": "Beijing",
    }
    if feature_overrides:
        features.update(feature_overrides)
    rec: dict[str, Any] = {
        "strain_id": "S1",
        "run_id": "run-1",
        "object_id": "obj-1",
        "object_version": 1,
        "features": features,
        "qc": {"ok": True, "status": "passed", "source": "assembly_only"},
        "result_ref": {"kind": "gom_run", "summary_sha256": "a" * 64},
        "checks": {"analysis_ok": True, "qc_ok": True, "metadata_ok": True},
    }
    if extra_rec:
        rec.update(extra_rec)
    manifest: dict[str, Any] = {
        "schema": "baseline_candidate/2",
        "strains": [rec],
    }
    if extra_top:
        manifest.update(extra_top)
    return manifest


# ---------------------------------------------------------------------------
# W12-S04-1: results_layout.py CheckM2 RED-QC alias preservation & symlinks
# ---------------------------------------------------------------------------


def test_w12_s04_1_repair_flat_aliases_preserves_checkm2_red_qc_run(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    # Run 1: green with complete HTML report
    r1 = home / "results" / "runs" / "task-green" / "S1" / "report"
    r1.mkdir(parents=True)
    (r1 / "S1_summary.json").write_text(
        json.dumps({"sample": "S1", "genome_qc": {"status": "green"}}),
        encoding="utf-8",
    )
    (r1 / "S1_report.html").write_text("<html>green</html>", encoding="utf-8")
    results_layout.link_run_results(home, "task-green", ["S1"])

    # Run 2: CheckM2 pre-gate RED blocked (summary with qc_blocked=True, NO HTML report)
    r2 = home / "results" / "runs" / "task-red" / "S1" / "report"
    r2.mkdir(parents=True)
    (r2 / "S1_summary.json").write_text(
        json.dumps(
            {
                "sample": "S1",
                "qc_blocked": True,
                "genome_qc": {
                    "status": "red",
                    "label": "质控未通过",
                    "blocks_downstream": True,
                },
                "steps": {"species": {"verdict": "QC_BLOCKED"}},
            }
        ),
        encoding="utf-8",
    )
    results_layout.link_run_results(home, "task-red", ["S1"])

    # Control S2: genuinely incomplete non-red prelim run SHOULD still repair to complete run
    s2_ok = home / "results" / "runs" / "task-complete" / "S2" / "report"
    s2_ok.mkdir(parents=True)
    (s2_ok / "S2_summary.json").write_text(
        json.dumps({"sample": "S2", "genome_qc": {"status": "green"}}),
        encoding="utf-8",
    )
    (s2_ok / "S2_report.html").write_text("<html>s2</html>", encoding="utf-8")
    s2_prelim = home / "results" / "runs" / "task-prelim" / "S2" / "report"
    s2_prelim.mkdir(parents=True)
    (s2_prelim / "S2_summary.json").write_text(
        json.dumps({"sample": "S2", "prelim": True}), encoding="utf-8"
    )
    results_layout.link_run_results(home, "task-prelim", ["S2"])

    repaired = results_layout.repair_flat_aliases(home)
    assert repaired == {"repaired": 1}
    assert (home / "results" / "S1").resolve() == (
        home / "results" / "runs" / "task-red" / "S1"
    ).resolve()
    assert (home / "results" / "S2").resolve() == (
        home / "results" / "runs" / "task-complete" / "S2"
    ).resolve()


def test_w12_s04_1_results_layout_blocks_symlink_escapes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside_report"
    outside.mkdir(parents=True)
    (outside / "S1_report.html").write_text("<html>outside</html>", encoding="utf-8")

    evil_cand = home / "results" / "runs" / "task-evil" / "S1"
    evil_cand.mkdir(parents=True)
    (evil_cand / "report").symlink_to(outside)

    cur = home / "results" / "runs" / "task-cur" / "S1"
    cur.mkdir(parents=True)
    (home / "results" / "S1").symlink_to(Path("runs") / "task-cur" / "S1")

    assert results_layout.repair_flat_aliases(home) == {"repaired": 0}
    assert (home / "results" / "S1").resolve() == cur.resolve()

    # Symlinked run_dir refused by compact_run_artifacts and expand_run_artifacts
    ext_run = tmp_path / "ext_run"
    ann = ext_run / "S3" / "annotation"
    ann.mkdir(parents=True)
    (ann / "annotation.json").write_text('{"genes": []}', encoding="utf-8")
    sym_run = tmp_path / "sym_run"
    sym_run.symlink_to(ext_run)

    with pytest.raises(ValueError, match="symlinked run directory"):
        results_layout.compact_run_artifacts(sym_run)
    assert (ann / "annotation.json").is_file()
    assert not (ann / "annotation.json.gz").exists()

    with pytest.raises(ValueError, match="symlinked run directory"):
        results_layout.expand_run_artifacts(sym_run)

    # Intra-sample symlinked annotation dir refused during compact_run_artifacts
    real_run = tmp_path / "real_run"
    other_dir = real_run / "S_OTHER"
    other_dir.mkdir(parents=True)
    (other_dir / "annotation.json").write_text('{"keep": true}', encoding="utf-8")
    s_link = real_run / "S_LINK"
    s_link.mkdir(parents=True)
    (s_link / "annotation").symlink_to(other_dir)
    res_c = results_layout.compact_run_artifacts(real_run, samples=["S_LINK"])
    assert res_c["files"] == 0
    assert (other_dir / "annotation.json").is_file()


# ---------------------------------------------------------------------------
# W12-S04-2: baseline.py D4 PII guard, O(N) binding, no side-effect DB, single-read SHA
# ---------------------------------------------------------------------------


def test_w12_s04_2_recheck_candidate_blocks_d4_everywhere_and_bool_whitespace_meta(
    tmp_path: Path,
) -> None:
    # Top-level D4 on strain record
    m_rec_d4 = _s04_valid_baseline_manifest(
        extra_rec={"patient_name": "Jane Doe", "patient_phone": "13800138000"}
    )
    probs_rec = baseline.recheck_candidate(m_rec_d4)
    assert any(p.startswith("d4_leak:S1:") for p in probs_rec)
    with pytest.raises(ValueError, match="d4_leak"):
        baseline.publish(tmp_path / "b1.sqlite", m_rec_d4, "analyst", "sig-1")

    # Top-level D4 on manifest outside strains (including tuple nesting)
    m_top_d4 = _s04_valid_baseline_manifest(
        extra_top={"meta_note": ({"hospital": "City General"},)}
    )
    probs_top = baseline.recheck_candidate(m_top_d4)
    assert any(p.startswith("d4_leak:manifest:") for p in probs_top)

    # Boolean / whitespace required metadata rejected in strain_checks and recheck_candidate
    m_bad_meta = _s04_valid_baseline_manifest(
        feature_overrides={
            "isolation_date": True,
            "sample_source": "   ",
            "province": "   ",
        }
    )
    probs_meta = baseline.recheck_candidate(m_bad_meta)
    assert "isolation_date:S1" in probs_meta
    assert "sample_source:S1" in probs_meta
    assert "region:S1" in probs_meta

    summary_ok = {
        "steps": {
            "species": {"verdict": "Salmonella enterica"},
            "qc": {"after_filtering": {"total_reads": 1000, "passed_filter_reads": 900}},
        }
    }
    checks = baseline.strain_checks(
        summary_ok,
        {"isolation_date": True, "province": "   ", "sample_source": "   "},
    )
    assert checks["metadata_ok"] is False

    # Valid manifest still passes cleanly
    clean = _s04_valid_baseline_manifest()
    assert baseline.recheck_candidate(clean) == []


def test_w12_s04_2_build_candidate_no_db_creation_batch_meta_indexed_bind_and_single_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Read-only build_candidate must NOT create data/metadata.sqlite on missing DB
    empty_home = tmp_path / "empty_home"
    (empty_home / "results").mkdir(parents=True)
    baseline.build_candidate(empty_home)
    assert not (empty_home / "data").exists()

    # 2. Batch metadata read (1 query, zero StrainMetadataService.get calls),
    #    pre-indexed O(N) binding, and single-read summary+sha256 without TOCTOU
    home = tmp_path / "populated"
    n = 150
    now = datetime.now(UTC).isoformat()
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as msvc:
        msvc._conn.execute("BEGIN IMMEDIATE")
        msvc._conn.executemany(
            "INSERT INTO strain_metadata"
            " (strain_id, sample_id, isolation_date, province, sample_source,"
            "  patient_name, created_at)"
            " VALUES (?, ?, '2026-01-01', 'BJ', 'food', 'SECRET_PII', ?)",
            [(f"S{i:04d}", f"S{i:04d}", now) for i in range(n)],
        )
        msvc._conn.execute("COMMIT")
    migrate(home / "runs.sqlite", runs.RUNS_MIGRATIONS)
    with sqlite3.connect(home / "runs.sqlite") as rconn:
        rconn.executemany(
            "INSERT INTO analysis_runs"
            " (run_id, task_id, strain_ids, workflow, started_at, manifest_sha256)"
            " VALUES (?, ?, ?, 'analyze', ?, ?)",
            [
                (f"run-{i:04d}", f"task-{i:04d}", json.dumps([f"S{i:04d}"]), now, "a" * 64)
                for i in range(n)
            ],
        )
    with GenomeObjectService(home / "gom.sqlite") as gos:
        gos._conn.execute("BEGIN IMMEDIATE")
        gos._conn.executemany(
            "INSERT INTO genome_objects"
            " (object_id, object_type, version, schema_version, created_at, created_by,"
            "  payload_json, organism, strain_id, pipeline_version)"
            " VALUES (?, 'analysis', 1, '1.0.0', ?, 'test', ?, 'Salmonella enterica', ?, '1.0')",
            [
                (
                    f"obj-{i:04d}",
                    now,
                    json.dumps({"analysis_type": "sample_analysis", "run_id": f"run-{i:04d}"}),
                    f"S{i:04d}",
                )
                for i in range(n)
            ],
        )
        gos._conn.execute("COMMIT")

    summary_a = json.dumps(
        {
            "steps": {
                "species": {"verdict": "Salmonella enterica"},
                "mlst": {"st": "19"},
                "qc": {"after_filtering": {"total_reads": 100000, "passed_filter_reads": 90000}},
            }
        }
    )
    sha_a = hashlib.sha256(summary_a.encode("utf-8")).hexdigest()
    for i in range(n):
        rdir = home / "results" / "runs" / f"task-{i:04d}" / f"S{i:04d}" / "report"
        rdir.mkdir(parents=True)
        (rdir / f"S{i:04d}_summary.json").write_text(summary_a, encoding="utf-8")
        (home / "results" / f"S{i:04d}").symlink_to(
            Path("runs") / f"task-{i:04d}" / f"S{i:04d}"
        )

    # Assert StrainMetadataService.get is never called (batch query used instead)
    # and _result_summary_sha256 is never called (single-read bytes hashed directly)
    # and _bind_result receives pre-indexed gom_by_strain / runs_by_task dicts.
    bind_kwargs_seen: list[tuple[bool, bool, bool]] = []
    orig_bind = baseline._bind_result

    def _spy_bind(*args: Any, **kwargs: Any) -> tuple[dict[str, Any] | None, str | None]:
        bind_kwargs_seen.append(
            (
                kwargs.get("gom_by_strain") is not None,
                kwargs.get("runs_by_task") is not None,
                kwargs.get("summary_sha256") is not None,
            )
        )
        return orig_bind(*args, **kwargs)

    def _forbid_get(self: StrainMetadataService, strain_id: str) -> Any:
        raise AssertionError(f"N+1 StrainMetadataService.get({strain_id!r}) must not be called")

    def _forbid_reread(path: Path) -> str:
        raise AssertionError(f"Double-read _result_summary_sha256({path}) must not be called")

    monkeypatch.setattr(StrainMetadataService, "get", _forbid_get)
    monkeypatch.setattr(baseline, "_result_summary_sha256", _forbid_reread)
    monkeypatch.setattr(baseline, "_bind_result", _spy_bind)

    cand = baseline.build_candidate(home)
    assert len(cand["strains"]) == n
    assert len(bind_kwargs_seen) == n
    assert all(flags == (True, True, True) for flags in bind_kwargs_seen)
    assert cand["strains"][0]["summary_sha256"] == sha_a
    assert baseline.recheck_candidate(cand) == []
    assert "SECRET_PII" not in json.dumps(cand)


# ---------------------------------------------------------------------------
# W12-S04-3: strain_index.py O(1) owner-sync cache + stale red clear + resilience
# ---------------------------------------------------------------------------


def test_w12_s04_3_owner_sync_skips_unchanged_and_invalidates_on_all_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)
    now = datetime.now(UTC).isoformat()

    with connect_sqlite(data_db, wal=True, isolation_level=None) as conn:
        conn.execute(
            "INSERT INTO specimens"
            " (specimen_id, origin, note, created_at, updated_at, owner_user_id)"
            " VALUES ('SP1', 'food', '', ?, ?, 'alice'), ('SP2', 'food', '', ?, ?, 'bob')",
            (now, now, now, now),
        )
        conn.execute(
            "INSERT INTO isolates (isolate_id, specimen_id, owner_user_id, created_at, updated_at)"
            " VALUES ('ISO1', 'SP1', 'alice', ?, ?), ('ISO2', NULL, NULL, ?, ?)",
            (now, now, now, now),
        )
    tsv.write_text(
        "sample\tspecies\tisolate\tspecimen\nS1\tSEN\tISO1\tSP1\nS2\tSEN\tISO2\t\n",
        encoding="utf-8",
    )

    gom_db = home / "gom.sqlite"
    compute_calls = 0
    orig_compute = StrainGenotypeIndex._compute_owner_updates

    def _counted_compute(
        self: StrainGenotypeIndex, db: Path, *, strain_id: str | None = None
    ) -> list[tuple[str | None, str | None, str]]:
        nonlocal compute_calls
        if strain_id is None:
            compute_calls += 1
        return orig_compute(self, db, strain_id=strain_id)

    monkeypatch.setattr(StrainGenotypeIndex, "_compute_owner_updates", _counted_compute)

    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(strain_id="S1", specimen_id="SP1", isolate_id="ISO1", owner_user_id="alice")
        idx.upsert(strain_id="S2", specimen_id="", isolate_id="ISO2", owner_user_id="")

        # First sample_page scans once and caches fingerprint
        rows, total = idx.sample_page(owner_user_id="alice")
        assert total == 1 and [r["sample_id"] for r in rows] == ["S1"]
        assert compute_calls == 1

        # Repeated sample_page + species_summary hit O(1) cache (0 full scans!)
        idx.sample_page(owner_user_id="alice", offset=0, limit=50)
        idx.species_summary(owner_user_id="alice")
        assert compute_calls == 1

        # Even a fresh StrainGenotypeIndex instance hits the module-level fingerprint cache
        with StrainGenotypeIndex(gom_db) as idx2:
            rows2, total2 = idx2.sample_page(owner_user_id="alice")
            assert total2 == 1 and rows2[0]["sample_id"] == "S1"
        assert compute_calls == 1

        # 1) WAL update + RESTART checkpoint + same-size update in data DB MUST invalidate
        wconn = connect_sqlite(data_db, wal=True, isolation_level=None)
        try:
            wconn.execute("UPDATE specimens SET owner_user_id = 'carol' WHERE specimen_id = 'SP1'")
            carol_rows, carol_total = idx.sample_page(owner_user_id="carol")
            assert carol_total == 1 and carol_rows[0]["sample_id"] == "S1"
            calls_after_wal = compute_calls
            assert calls_after_wal > 1

            # RESTART checkpoint followed by same-size owner update ('carol' -> 'david')
            wconn.execute("PRAGMA wal_checkpoint(RESTART)")
            wconn.execute("UPDATE specimens SET owner_user_id = 'david' WHERE specimen_id = 'SP1'")
            david_rows, david_total = idx.sample_page(owner_user_id="david")
            assert david_total == 1 and david_rows[0]["sample_id"] == "S1"
            assert compute_calls > calls_after_wal
        finally:
            wconn.close()

        # 2) samples.tsv mutation linking S2/ISO2 -> SP2 (bob) MUST invalidate
        tsv.write_text(
            "sample\tspecies\tisolate\tspecimen\nS1\tSEN\tISO1\tSP1\nS2\tSEN\tISO2\tSP2\n",
            encoding="utf-8",
        )
        bob_rows, bob_total = idx.sample_page(owner_user_id="bob")
        assert bob_total == 1 and bob_rows[0]["sample_id"] == "S2"

        # 3) Raw SQL mutation on gom.sqlite MUST invalidate
        idx._conn.execute(
            "UPDATE strain_genotype_index SET owner_user_id = 'stale' WHERE strain_id = 'S1'"
        )
        david_rows2, david_total2 = idx.sample_page(owner_user_id="david")
        assert david_total2 == 1 and david_rows2[0]["sample_id"] == "S1"


def test_w12_s04_3_rebuild_clears_stale_red_qc_and_handles_corrupt_inputs(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    gom_db = home / "gom.sqlite"
    now = datetime.now(UTC)

    with GenomeObjectService(gom_db) as gos:
        gos.create(
            GenomeObject(
                object_id="analysis:S1:new",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=now,
                created_by="tester",
                payload={
                    "analysis_type": "sample_analysis",
                    "species_verdict": "Salmonella enterica",
                },
                pipeline_version="1.0",
                tool_versions={"gside": "1.0"},
                organism="Salmonella enterica",
                strain_id="S1",
            )
        )

    with StrainGenotypeIndex(gom_db) as idx:
        # Previously RED-QC strain with stale CheckM2 metrics
        idx.upsert(
            strain_id="S1",
            qc_status="red",
            checkm2_completeness=60.0,
            checkm2_contamination=30.0,
            qc_reasons=["low completeness"],
        )
        # Inject one corrupt GOM row to verify rebuild_from_gom skips it cleanly
        idx._conn.execute(
            "INSERT INTO genome_objects"
            " (object_id, object_type, version, schema_version, created_at, created_by,"
            "  payload_json, strain_id)"
            " VALUES ('bad-obj', 'analysis', 1, '1.0.0', ?, 't', '{corrupt json', 'S_BAD')",
            (now.isoformat(),),
        )
        # Bool gene percentages must not coerce True->1.0; corrupt plasmid_types tolerated
        idx.upsert(
            strain_id="S_PCT",
            amr_genes=[
                {"gene": "g_bool", "database": "card", "coverage": True, "identity": False},
                {"gene": "g_num", "database": "card", "coverage": "99.5", "identity": "nan"},
            ],
        )
        idx._conn.execute(
            "UPDATE strain_genotype_index SET plasmid_types = '{bad' WHERE strain_id = 'S_PCT'"
        )
        prof_pct = idx.get_profile("S_PCT")
        assert prof_pct is not None
        assert prof_pct["plasmid_types"] == []
        by_gene = {g["gene"]: g for g in prof_pct["amr_genes"]}
        assert by_gene["g_bool"]["coverage"] == pytest.approx(0.0)
        assert by_gene["g_bool"]["identity"] == pytest.approx(0.0)
        assert by_gene["g_num"]["coverage"] == pytest.approx(99.5)
        assert by_gene["g_num"]["identity"] == pytest.approx(0.0)

        # Rebuild from GOM clears stale red qc_status & metrics when latest run has no CheckM2
        conn = sqlite3.connect(gom_db)
        conn.row_factory = sqlite3.Row
        try:
            assert idx.rebuild_from_gom(conn) == 1
        finally:
            conn.close()

        s1 = idx.get_sample("S1")
        assert s1 is not None
        assert s1["verdict"] == "Salmonella enterica"
        assert s1["qc_status"] is None
        assert s1["qc_blocked"] is False
        assert s1["checkm2_completeness"] is None
        assert s1["checkm2_contamination"] is None
        assert s1["qc_reasons"] == []
        assert "S1" not in red_strain_ids(home)

    # Dangling deleted specimen_id cleared even when isolate_id is absent from isolates
    home_del = tmp_path / "home_del"
    ensure_data_schema(home_del / "data" / "bacmap.sqlite")
    with StrainGenotypeIndex(home_del / "gom.sqlite") as idx_del:
        idx_del.upsert(
            strain_id="S_D",
            isolate_id="ISO_ABSENT",
            specimen_id="SPEC_DELETED",
            owner_user_id="alice",
        )
        assert idx_del.sync_owners_from_data_db() == 1
        row = idx_del.get_sample("S_D")
        assert row is not None
        assert row["specimen_id"] == ""
        assert row["owner_user_id"] == ""


# ---------------------------------------------------------------------------
# W12-S04-4: runs.py symlink guards, atomic finish_run, safe seed coercion
# ---------------------------------------------------------------------------


def test_w12_s04_4_runs_symlink_guards_atomic_finish_and_seed_coercion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs, "probe_tool_versions", lambda tools: {"snakemake": "9"})

    wf = tmp_path / "wf"
    (wf / "config").mkdir(parents=True)
    (wf / "config" / "config.yaml").write_text(
        "iqtree_seed: null\nseeds:\n  good: 7\n  bad_bool: true\n  bad_nan: .nan\n",
        encoding="utf-8",
    )

    # 1. create_run handles null/bool/NaN seeds cleanly
    db = tmp_path / "runs.sqlite"
    run = runs.create_run("analyze", wf, ["S1"], db_path=db)
    assert run.seeds == {"iqtree": 42, "good": 7}

    # 2. write_manifest & verify_run_manifest & finalize_run reject intra-root symlink
    runs_root = tmp_path / "runs"
    victim = runs_root / "run-victim"
    victim.mkdir(parents=True)
    victim_manifest = victim / "run_manifest.json"
    victim_payload = json.dumps({"run_id": "run-victim", "sealed": True})
    victim_manifest.write_text(victim_payload, encoding="utf-8")

    (runs_root / "run-attacker").symlink_to(victim)
    r_att = runs.AnalysisRun(run_id="run-attacker", workflow="analyze")
    r_att.manifest_sha256 = runs.compute_manifest_sha256(r_att)
    with pytest.raises(ValueError, match="symlinked run directory"):
        runs.write_manifest(r_att, runs_root)
    assert victim_manifest.read_text(encoding="utf-8") == victim_payload
    assert runs.verify_run_manifest("run-attacker", runs_root) is False

    # 3. purge_run_artifacts rejects symlinked results/runs escaping home
    home = tmp_path / "home_purge"
    home.mkdir()
    outside = tmp_path / "outside_dir"
    victim_ext = outside / "t-purge"
    victim_ext.mkdir(parents=True)
    (victim_ext / "precious.txt").write_text("KEEP", encoding="utf-8")
    (home / "results").mkdir()
    (home / "results" / "runs").symlink_to(outside)
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(home / "tasks.sqlite") as tconn:
        tconn.execute(
            "INSERT INTO tasks"
            " (task_id, task_type, state, params_json, submitted_by, created_at, updated_at)"
            " VALUES ('t-purge', 'analyze', 'succeeded', '{}', 'admin', ?, ?)",
            (now, now),
        )
    r_p = runs.create_run(
        "analyze", wf, ["S1"], db_path=home / "runs.sqlite", task_id="t-purge"
    )
    with pytest.raises(ValueError, match="symlinked results directory"):
        runs.purge_run_artifacts(home, r_p.run_id, actor="admin")
    assert (victim_ext / "precious.txt").is_file()

    # 4. finish_run migrates fresh DB cleanly and uses a single BEGIN IMMEDIATE transaction
    fresh_db = tmp_path / "fresh_runs.sqlite"
    runs.finish_run(runs.AnalysisRun(run_id="nonexistent", workflow="analyze"), db_path=fresh_db)
    assert schema_version(fresh_db) == len(runs.RUNS_MIGRATIONS)

    # Single-connection atomic finish_run synced with already-sealed run
    rr = tmp_path / "sealed_manifests"
    r2 = runs.create_run("analyze", wf, ["S1"], db_path=db)
    sealed = runs.finalize_run(r2.run_id, db, rr)
    assert sealed is not None
    connect_count = 0
    orig_connect = runs._connect_rw

    def _counted_connect(db_path: Path, **kw: Any) -> sqlite3.Connection:
        nonlocal connect_count
        connect_count += 1
        return orig_connect(db_path, **kw)

    monkeypatch.setattr(runs, "_connect_rw", _counted_connect)
    runs.finish_run(r2, db_path=db, runs_root=rr)
    assert connect_count == 1
    assert r2.finished_at == sealed.finished_at
    assert r2.manifest_sha256 == sealed.manifest_sha256


# ---------------------------------------------------------------------------
# W12-S04-5: snv_index.py Migration 2 indexes & indexed query plans
# ---------------------------------------------------------------------------


def test_w12_s04_5_snv_migration_v1_to_v2_and_indexed_query_plans(
    tmp_path: Path,
) -> None:
    db = tmp_path / "snv.sqlite"
    # Upgrade path: migrate to v1 first, populate rows, then open SnvIndexStore -> v2
    assert migrate(db, SNV_MIGRATIONS[:1]) == 1
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO snv_profiles"
            " (sample_id, species_code, profile_key, gate_status, skf_path, indexed_at)"
            " VALUES ('S0', 'SEN', 'k31', 'ok', '/0.skf', ?),"
            " ('S1', 'SEN', 'k31', 'ok', '/1.skf', ?),"
            " ('S2', 'SEN', 'k31', 'ok', '/2.skf', ?)",
            (now, now, now),
        )
        conn.execute(
            "INSERT INTO snv_distances"
            " (species_code, profile_key, sample_a, sample_b, snps,"
            "  mismatches, shared_fraction, computed_at)"
            " VALUES ('SEN', 'k31', 'S0', 'S1', 3, 0.001, 0.99, ?),"
            " ('SEN', 'k31', 'S1', 'S2', 5, 0.002, 0.98, ?)",
            (now, now),
        )

    store = SnvIndexStore(db)
    assert schema_version(db) == len(SNV_MIGRATIONS) == 2

    # Checkm2 completeness/contamination sanitized on upsert_profile (reject bool/NaN)
    store.upsert_profile(
        sample_id="S3",
        species_code="sen",
        profile_key="k31",
        gate_status="ok",
        skf_path="/3.skf",
        checkm2_completeness=float("nan"),
        checkm2_contamination=True,
    )
    prof_s3 = store.get_profile("S3")
    assert prof_s3 is not None
    assert prof_s3["checkm2_completeness"] is None
    assert prof_s3["checkm2_contamination"] is None

    # Verify neighbors_of returns both sample_a and sample_b directions ordered accurately
    nbs_s1 = store.neighbors_of("S1", max_snps=10, limit=50)
    assert [(r["neighbor_id"], r["snps"]) for r in nbs_s1] == [("S0", 3), ("S2", 5)]

    # Verify EXPLAIN QUERY PLAN uses indexed lookups (zero SCAN snv_distances / SCAN snv_alerts)
    with store._conn() as conn:
        nb_plan = [
            str(dict(r)["detail"])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                WITH candidate_edges AS (
                    SELECT d.species_code, d.profile_key, d.sample_b AS neighbor_id, d.snps
                    FROM snv_distances d
                    WHERE d.species_code = ? AND d.profile_key = ?
                      AND d.sample_a = ? AND d.snps <= ?
                    UNION ALL
                    SELECT d.species_code, d.profile_key, d.sample_a AS neighbor_id, d.snps
                    FROM snv_distances d
                    WHERE d.species_code = ? AND d.profile_key = ? AND d.sample_b = ?
                      AND d.sample_a != d.sample_b AND d.snps <= ?
                )
                SELECT e.neighbor_id, e.snps FROM candidate_edges e
                INNER JOIN snv_profiles p ON p.sample_id = e.neighbor_id
                 AND p.gate_status = 'ok' AND p.species_code = e.species_code
                 AND p.profile_key = e.profile_key
                ORDER BY e.snps ASC, e.neighbor_id ASC LIMIT 50""",
                ("SEN", "k31", "S1", 10, "SEN", "k31", "S1", 10),
            ).fetchall()
        ]
        del_a_plan = [
            str(dict(r)["detail"])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM snv_distances WHERE sample_a = ?",
                ("S1",),
            ).fetchall()
        ]
        del_b_plan = [
            str(dict(r)["detail"])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM snv_distances WHERE sample_b = ?",
                ("S1",),
            ).fetchall()
        ]
        alert_plan = [
            str(dict(r)["detail"])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                SELECT alert_id FROM snv_alerts WHERE sample_id = ? AND status = 'open'
                UNION
                SELECT alert_id FROM snv_alerts WHERE neighbor_id = ? AND status = 'open'""",
                ("S1", "S1"),
            ).fetchall()
        ]

    assert any("idx_snv_distances_sample_a" in s for s in nb_plan), nb_plan
    assert any("idx_snv_distances_sample_b" in s for s in nb_plan), nb_plan
    assert not any("idx_snv_distances_lookup" in s for s in nb_plan), nb_plan
    assert not any("SCAN snv_distances" in s for s in (*nb_plan, *del_a_plan, *del_b_plan))
    assert any("idx_snv_distances_clean_a" in s for s in del_a_plan), del_a_plan
    assert any("idx_snv_distances_clean_b" in s for s in del_b_plan), del_b_plan
    assert any("idx_snv_alerts_sample" in s for s in alert_plan), alert_plan
    assert any("idx_snv_alerts_neighbor" in s for s in alert_plan), alert_plan
    assert not any("SCAN snv_alerts" in s for s in alert_plan), alert_plan

    # clear_sample_distances removes both sample_a and sample_b rows with exact count
    assert store.clear_sample_distances("S1") == 2
    assert store.neighbors_of("S1") == []

    # supersede_stale_alerts covers alerts with sample in either sample_id or neighbor_id
    store.record_alerts(
        [
            {
                "sample_id": "S1",
                "neighbor_id": "S0",
                "species_code": "SEN",
                "profile_key": "k31",
                "snps": 3,
                "threshold": 5,
            },
            {
                "sample_id": "S2",
                "neighbor_id": "S1",
                "species_code": "SEN",
                "profile_key": "k31",
                "snps": 4,
                "threshold": 5,
            },
        ]
    )
    assert store.supersede_stale_alerts("S1") == 2
    assert store.list_alerts(sample_id="S1", status="open") == []
    assert len(store.list_alerts(sample_id="S1", status="superseded")) == 2
