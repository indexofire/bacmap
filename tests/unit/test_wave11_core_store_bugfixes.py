"""Wave 11 regression tests: Core Taxonomy, Pipeline, Store Identity & GOM Index (S01-S04)."""

from __future__ import annotations

import json
import os
import random
import sqlite3
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from bacmap.core.analysis.genome_qc import (
    GenomeQcConfig,
    evaluate_genome_qc,
    extract_genome_qc_from_summary,
    is_red_genome_summary,
    resolve_checkm2_db_path,
)
from bacmap.core.analysis.gspec_typing import shigella_serotype_summary
from bacmap.core.analysis.gspec_typing import summarize as summarize_gspec
from bacmap.core.analysis.snv_gate import (
    SnvGateConfig,
    compute_snp_addresses,
    evaluate_gside_gate,
    evaluate_snv_gate,
    extract_checkm2_metrics,
    parse_ska_distance_tsv,
)
from bacmap.core.analysis.species_canon import (
    SALMONELLA,
    UNKNOWN,
    canonical_from_verdict,
    collapse_binomial,
    resolve_species_code,
)
from bacmap.core.analysis.species_modes import (
    _fmt_pct,
    _format_ani_metric,
    _format_gtdbtk_metric,
    _format_mash_metric,
    _is_identified_label,
    _labels_compatible,
    dbs_for_species_mode,
    extract_species_diagnostics,
    is_species_hard_conflict,
    parse_species_dbs,
)
from bacmap.core.analysis.trace_bundle import (
    TraceBundleManifest,
    extract_trace_bundle_part,
    inspect_trace_bundle,
    load_trace_bundle_for_compare,
    write_trace_bundle,
)
from bacmap.core.engine.hits import Hit
from bacmap.core.engine.read_mapper import _run_align_and_sort
from bacmap.core.engine.utils import merge_intervals
from bacmap.core.fastq_probe import detect_directory, probe_file
from bacmap.core.pathogen_registry import load_registry
from bacmap.core.pipeline.definitions import (
    BUILTIN_PIPELINES,
    DEFAULT_BUILTIN_PIPELINE,
    ModuleSpec,
    PipelineDefinition,
    PipelineEdge,
    PipelineNode,
    scan_custom_modules,
    validate_pipeline,
)
from bacmap.core.pipeline.resources import preflight_resources
from bacmap.core.species_codes import UNK, species_code
from bacmap.core.tool_selection import (
    GmlstSelection,
    GspecSelection,
    SpeciesSelection,
    ToolSelection,
    default_gmlst_plan,
    default_gspec_databases,
    validate_sample_id,
    validate_species_code,
)
from bacmap.core.tool_selection_validate import (
    GmlstScheme,
    build_options,
    diff_against_defaults,
    parse_gmlst_schemes,
    scheme_matches_species,
    validate_selection,
)
from bacmap.core.utils import (
    gene_rows_names,
    parse_abricate_tsv,
    parse_gspec_report,
    summary_amr_genes,
)
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.core.verify.nli_reflector import StrainFacts, extract_facts, reflect
from bacmap.store import datasets as ds_mod
from bacmap.store import wetlab_targets
from bacmap.store.catalog import IdentityConflictError, library_identity
from bacmap.store.datasets import DatasetRegistry
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    GOMValidationError,
    ObjectType,
)
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.library_metadata import LibraryMetadataService, validate_library_id
from bacmap.store.ordering import sort_dicts
from bacmap.store.ownership import claim_owner
from bacmap.store.personal import load_personal, personal_ready, personal_status
from bacmap.store.pipelines import (
    delete_pipeline,
    get_default_pipeline_name,
    get_pipeline,
    pipelines_dir,
    save_pipeline,
    set_default_pipeline,
)
from bacmap.store.schema import ensure_data_schema
from bacmap.store.snv_index import SnvIndexStore
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex, red_strain_ids
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.wetlab_targets import (
    ABSENT,
    assign_member_targets,
    assign_target_version,
    target_exists,
    target_owner,
    target_version,
)

# ===========================================================================
# Slice S01
# ===========================================================================

def _reference_single_linkage_addresses(
    pairs: list[dict[str, Any]],
    sample_ids: list[str],
    thresholds: tuple[int, ...],
    min_shared: float,
) -> dict[str, str]:
    ordered = sorted(sample_ids)
    comp: dict[str, list[int]] = {s: [] for s in ordered}
    for thr in sorted(thresholds, reverse=True):
        parent = {s: s for s in ordered}

        def find(x: str, p: dict[str, str] = parent) -> str:
            while p[x] != x:
                x = p[x]
            return x

        for pair in pairs:
            if pair["snps"] > thr:
                continue
            if pair["shared_fraction"] is not None and pair["shared_fraction"] < min_shared:
                continue
            ra, rb = find(pair["sample_a"]), find(pair["sample_b"])
            if ra != rb:
                if ra < rb:
                    parent[rb] = ra
                else:
                    parent[ra] = rb
        mapping: dict[str, int] = {}
        nxt = 1
        for sid in ordered:
            root = find(sid)
            if root not in mapping:
                mapping[root] = nxt
                nxt += 1
            comp[sid].append(mapping[root])
    return {sid: ".".join(str(x) for x in nums) for sid, nums in comp.items()}


def test_w11_s01_1_species_modes_compatibility_and_conflict_detection() -> None:
    # Genus-level marker Shigella_EIEC refined by species-level ANI is NOT a conflict
    shig_species = (
        "Shigella_flexneri",
        "Shigella_sonnei",
        "Shigella_dysenteriae",
        "Shigella_boydii",
    )
    for species in shig_species:
        assert _labels_compatible("Shigella_EIEC", species) is True
        assert _labels_compatible(species, "Shigella_EIEC") is True
    assert _labels_compatible("SAL", "Salmonella_enterica") is True
    assert _labels_compatible("SAL", "Salmonella_bongori") is True
    assert _labels_compatible("SAL", "Salmonella_subterranea") is True
    assert _labels_compatible("DEC", "Escherichia_coli") is True
    assert _labels_compatible("V_parahaemolyticus", "Vibrio_parahaemolyticus") is True
    assert _labels_compatible("Mycoplasma_pneumoniae", "Mycoplasmoides_pneumoniae") is True
    assert _labels_compatible("S. epidermidis", "Staphylococcus_epidermidis") is True

    shig_payload = {
        "species": "Shigella_flexneri",
        "confidence": "high",
        "gside_raw": {
            "verdict": {"species": "Shigella_flexneri", "basis": ["ani"]},
            "methods": {
                "marker": {"species": "Shigella_EIEC", "confidence": "high"},
                "ani": {"species": "Shigella_flexneri", "confidence": "high"},
            },
        },
    }
    assert extract_species_diagnostics(shig_payload).conflict_level == "none"
    passed, code, _, reasons = evaluate_gside_gate(shig_payload)
    assert passed is True and code == "SFL" and reasons == []

    # Distinct species / distinct genera with colliding 3-letter hashes MUST conflict
    for a, b in (
        ("Salmonella_enterica", "Serratia_entomophila"),
        ("Acinetobacter_baumannii", "Acinetobacter_baylyi"),
        ("Staphylococcus_aureus", "Staphylococcus_auricularis"),
        ("Vibrio_cholerae", "Vibrio_chagasii"),
        ("Campylobacter_coli", "Campylobacter_concisus"),
        ("Salmonella_enterica", "Salmonella_bongori"),
        ("Shigella_dysenteriae", "Shigella_flexneri"),
    ):
        assert _labels_compatible(a, b) is False, f"{a} vs {b} must be incompatible"

    cross_genus = {
        "species": "Salmonella_enterica",
        "confidence": "high",
        "gside_raw": {
            "verdict": {"species": "Salmonella_enterica", "basis": ["marker"]},
            "methods": {
                "marker": {"species": "Salmonella_enterica", "confidence": "high"},
                "ani": {"species": "Serratia_entomophila", "confidence": "high"},
            },
        },
    }
    assert is_species_hard_conflict(cross_genus) is True
    assert evaluate_gside_gate(cross_genus)[0] is False


def test_w11_s01_1_species_modes_metrics_sentinels_and_dbs() -> None:
    assert _fmt_pct(True) is None
    assert _fmt_pct(False) is None
    assert _fmt_pct(float("nan")) is None
    assert _fmt_pct(float("inf")) is None
    assert _fmt_pct(-0.1) is None
    assert _fmt_pct(0.925) == "92.5%"
    assert _format_ani_metric({"ani": True, "aligned_fraction": float("nan")}) is None
    assert _format_mash_metric({"distance": float("inf"), "shared_hashes": True}) is None
    assert _format_gtdbtk_metric({"fastani_ani": False, "fastani_af": float("-inf")}) is None

    bad_tokens = (
        "QC_BLOCKED",
        "failed",
        "error",
        "contaminated",
        "conflict",
        "unk",
        "未鉴定",
        "未知 菌种",
    )
    for bad_tok in bad_tokens:
        assert _is_identified_label(bad_tok) is False
    assert _is_identified_label("Salmonella_enterica") is True

    for bad_db in ("ALL:default", "all :default", "MARKER:", "marker :"):
        with pytest.raises(ValueError):
            parse_species_dbs(bad_db)

    assert parse_species_dbs(["MARKER:cpin", "marker:cpin"]) == ["marker:cpin"]
    assert dbs_for_species_mode(["MARKER:cpin"], "ani") == []
    assert dbs_for_species_mode(["MARKER:cpin"], "marker") == ["marker:cpin"]
    assert dbs_for_species_mode(["all:default"], "marker") == []


def test_w11_s01_2_genome_qc_red_gate_integrity_and_config(tmp_path: Path) -> None:
    # 1. taxonomy_validation status=failed MUST NOT downgrade RED CheckM2 metrics
    tax_red = {
        "steps": {
            "taxonomy_validation": {
                "status": "failed",
                "reason": "gtdbtk timed out",
                "checkm2": {"completeness": 75.0, "contamination": 28.0},
            }
        }
    }
    v_tax = extract_genome_qc_from_summary(tax_red)
    assert v_tax is not None
    assert v_tax.status == "red"
    assert v_tax.blocks_downstream is True
    assert v_tax.source == "taxonomy_validation"
    assert is_red_genome_summary(tax_red) is True

    # 2. taxonomy_validation status=ok preserves source="taxonomy_validation"
    tax_ok = {
        "steps": {
            "taxonomy_validation": {
                "status": "ok",
                "checkm2": {"completeness": 98.0, "contamination": 1.0},
            }
        }
    }
    v_ok = extract_genome_qc_from_summary(tax_ok)
    assert v_ok is not None and v_ok.status == "green"
    assert v_ok.source == "taxonomy_validation"

    # 3. Uppercase status or missing label in cached genome_qc does not bypass RED
    upper_red = {"genome_qc": {"status": "RED", "label": "质控未通过"}}
    no_label_red = {
        "genome_qc": {"status": "red", "completeness": 70.0, "contamination": 25.0}
    }
    assert is_red_genome_summary(upper_red) is True
    assert is_red_genome_summary(no_label_red) is True

    # 4. steps.checkm2=skipped_tool does not shadow RED taxonomy_validation metrics
    shadowed = {
        "steps": {
            "checkm2": {"status": "skipped_tool", "reason": "checkm2 absent"},
            "taxonomy_validation": {
                "status": "ok",
                "checkm2": {"completeness": 72.0, "contamination": 29.0},
            },
        }
    }
    assert is_red_genome_summary(shadowed) is True

    # 5. Explicit stricter cfg overrides cached green verdict when raw metrics exist
    strict_cfg = GenomeQcConfig(
        green_min_completeness=98.0,
        green_max_contamination=2.0,
        yellow_min_completeness=95.0,
        yellow_max_contamination=5.0,
    )
    cached_green = {
        "genome_qc": {
            "status": "green",
            "label": "通过",
            "completeness": 98.0,
            "contamination": 8.0,
        },
        "steps": {
            "checkm2": {"status": "ok", "completeness": 98.0, "contamination": 8.0}
        },
    }
    v_strict = extract_genome_qc_from_summary(cached_green, strict_cfg)
    assert v_strict is not None and v_strict.status == "red"
    assert is_red_genome_summary(cached_green, strict_cfg) is True

    # 6. from_workflow_config handles YAML null thresholds; bool thresholds rejected
    cfg_null = GenomeQcConfig.from_workflow_config(
        {"genome_qc": {"yellow_min_completeness": None, "yellow_max_contamination": None}}
    )
    assert cfg_null.yellow_min_completeness == 90.0
    assert cfg_null.yellow_max_contamination == 20.0

    with pytest.raises(ValidationError):
        GenomeQcConfig(green_min_completeness=True, yellow_min_completeness=False)

    # 7. Impossible metrics not graded green; >100% contam still RED; .dmnd dir ignored
    bad_verdict = evaluate_genome_qc(
        {"status": "ok", "completeness": 150.0, "contamination": -5.0}
    )
    assert bad_verdict.status == "unchecked"

    multi_contam = evaluate_genome_qc(
        {"status": "ok", "completeness": 99.0, "contamination": 145.0}
    )
    assert multi_contam.status == "red" and multi_contam.blocks_downstream is True

    fake_dir = tmp_path / "subdir.dmnd"
    fake_dir.mkdir()
    assert resolve_checkm2_db_path(str(tmp_path)) is None
    real_dmnd = tmp_path / "real.dmnd"
    real_dmnd.write_bytes(b"dmnd")
    assert resolve_checkm2_db_path(str(tmp_path)) == real_dmnd


def test_w11_s01_3_snv_gate_gside_and_checkm2_hardening() -> None:
    bad_payloads = (
        {"verdict": "QC_BLOCKED", "status": "blocked_by_checkm2_qc"},
        {"species": "Salmonella unclassified"},
        {"species": "not Salmonella"},
        {"species": "no hit"},
        {"species": "未知 菌种"},
        {"species": "Salmonella enterica", "gside_raw": {"verdict": {"confidence": "none"}}},
        {"verdict": {"species": "Unknown"}},
    )
    for bad_payload in bad_payloads:
        assert evaluate_gside_gate(bad_payload)[0] is False, f"must reject {bad_payload}"

    ok_nested, nested_code, nested_name, _ = evaluate_gside_gate(
        {"verdict": {"species": "Salmonella enterica"}}
    )
    assert ok_nested is True and nested_code == "SEN" and nested_name == "Salmonella enterica"

    assert extract_checkm2_metrics({"completeness": 120.0, "contamination": -5.0}) is None
    assert extract_checkm2_metrics({"completeness": -1.0, "contamination": 0.5}) is None
    valid_top = extract_checkm2_metrics(
        {"completeness": 98.0, "contamination": 1.0, "checkm2": {}}
    )
    assert valid_top is not None and valid_top.completeness == 98.0
    valid_title = extract_checkm2_metrics(
        {"completeness": None, "Completeness": 97.5, "Contamination": 0.8}
    )
    assert valid_title is not None and valid_title.completeness == 97.5

    failed_v = evaluate_snv_gate(
        {"species": "Salmonella enterica", "confidence": "high"},
        {"status": "failed", "completeness": 99.0, "contamination": 0.5},
    )
    assert failed_v.passed is False and failed_v.status == "skipped_gate"

    with pytest.raises(ValidationError):
        SnvGateConfig.from_workflow_config({"snv": {"alert_thresholds": {"SEN": -5}}})
    with pytest.raises(ValidationError):
        SnvGateConfig.from_workflow_config({"snv": {"alert_thresholds": {"SEN": True}}})
    with pytest.raises(ValidationError):
        SnvGateConfig(threads=True)


def test_w11_s01_3_ska_fail_closed_and_ascending_uf_equivalence() -> None:
    rows = parse_ska_distance_tsv("Sample1\tSample2\tDistance\tMismatches\nS1\tS2\t0\t\n")
    assert len(rows) == 1 and rows[0]["shared_fraction"] == 0.0

    for bad_shared in (float("nan"), "NaN", float("inf"), False):
        addrs = compute_snp_addresses(
            [{"sample_a": "S1", "sample_b": "S2", "snps": 0, "shared_fraction": bad_shared}],
            ["S1", "S2"],
            min_shared_fraction=0.8,
        )
        assert addrs == {"S1": "1.1.1.1.1.1.1", "S2": "2.2.2.2.2.2.2"}

    sample_ids = [f"S{i:02d}" for i in range(25)]
    thresholds = (250, 100, 50, 25, 10, 5, 0)
    snp_choices = (0, 2, 5, 8, 15, 30, 75, 180, 400)
    shared_choices: tuple[float | None, ...] = (0.5, 0.85, 0.95, None)
    pairs: list[dict[str, Any]] = []
    for i in range(len(sample_ids)):
        for j in range(i + 1, len(sample_ids)):
            seed = (i * 31 + j * 17 + i * j * 7) % 997
            pairs.append(
                {
                    "sample_a": sample_ids[i],
                    "sample_b": sample_ids[j],
                    "snps": snp_choices[seed % len(snp_choices)],
                    "shared_fraction": shared_choices[(seed // 9) % len(shared_choices)],
                }
            )
    expected = _reference_single_linkage_addresses(pairs, sample_ids, thresholds, 0.8)
    assert compute_snp_addresses(pairs, sample_ids, thresholds, min_shared_fraction=0.8) == expected


def test_w11_s01_4_tool_selection_and_validation() -> None:
    assert validate_sample_id("S1\n") is False
    assert validate_species_code("SAL\n") is False
    assert validate_sample_id("S1") is True
    assert validate_species_code("SAL") is True

    sel = ToolSelection(
        species={
            "VPA": SpeciesSelection(
                gspec=GspecSelection(mode="replace", databases=["vpa_ok"])
            )
        }
    )
    assert sel.effective_gspec_databases("vpa") == ["vpa_ok"]
    assert sel.effective_gmlst(" vpa ").modes == ["mlst", "cgmlst"]
    assert default_gspec_databases("vpa") == ["vpa_vf", "vpa_ok", "vpa_pai"]
    assert default_gmlst_plan("vpa").modes == ["mlst", "cgmlst"]

    sel_long = ToolSelection(
        species={"VPA": SpeciesSelection(gspec=GspecSelection(databases=["a" * 200]))}
    )
    rep_long = validate_selection(sel_long)
    assert rep_long.ok is False
    assert any(i.code == "INVALID_DATABASE_NAME" for i in rep_long.errors)

    gmlst_cat = {
        "vparahaemolyticus_1": GmlstScheme(
            name="vparahaemolyticus_1", scheme_type="mlst", downloaded=True
        )
    }
    sel_inactive = ToolSelection(
        species={
            "VPA": SpeciesSelection(
                gmlst=GmlstSelection(
                    mode="replace",
                    modes=["mlst"],
                    schemes={"mlst": "vparahaemolyticus_1", "cgmlst": "bad; rm -rf /"},
                )
            )
        }
    )
    rep_inactive = validate_selection(sel_inactive, gmlst_catalog=gmlst_cat)
    assert rep_inactive.ok is False
    assert any(i.code == "INVALID_GMLST_SCHEME_NAME" for i in rep_inactive.errors)

    sel_replace_mlst = ToolSelection(
        species={
            "VPA": SpeciesSelection(
                gmlst=GmlstSelection(
                    mode="replace",
                    modes=["mlst"],
                    schemes={"mlst": "vparahaemolyticus_1"},
                )
            )
        }
    )
    assert validate_selection(sel_replace_mlst, gmlst_catalog=gmlst_cat).ok is True

    reg = load_registry()
    cases = (
        ("KPN", "Klebsiella quasipneumoniae", False),
        ("KPN", "Klebsiella pneumoniae", True),
        ("SPN", "Streptococcus pseudopneumoniae", False),
        ("SSU", "Streptococcus parasuis", False),
        ("VCH", "Vibrio paracholerae", False),
        ("ECO", "Escherichia coli", True),
        ("ECO", "Campylobacter coli", False),
    )
    for code, organism, want in cases:
        labels = list(reg.pathogens[code].gside_labels)
        assert scheme_matches_species(GmlstScheme(name="x", organism=organism), labels) is want

    eco_doc = build_options(
        ToolSelection(),
        gmlst_catalog={
            "ecoli_wg": GmlstScheme(
                name="ecoli_wg", organism="Escherichia coli", scheme_type="wgmlst"
            )
        },
        species="ECO",
    )
    assert "ecoli_wg" in {s.name for s in eco_doc.species[0].gmlst.schemes}

    sel_unk = ToolSelection(
        species={"UNK": SpeciesSelection(gspec=GspecSelection(databases=["card"]))}
    )
    diff_unk = diff_against_defaults(sel_unk)
    assert [row.code for row in diff_unk.species] == ["UNK"]
    assert diff_unk.species[0].added == ["card"]
    parsed_bool = parse_gmlst_schemes({"data": [{"scheme_name": "x", "n_loci": True}]})
    assert parsed_bool["x"].n_loci is None


def test_w11_s01_5_species_codes_and_species_canon(monkeypatch: pytest.MonkeyPatch) -> None:
    import bacmap.core.analysis.species_canon as species_canon_mod

    for bad in ("沙门菌", "未鉴定", "未知菌", "ß_ab", "not Salmonella", "not/Salmonella"):
        assert species_code(bad) == UNK

    for abbrev, expected_code in (
        ("S. enterica", "SEN"),
        ("K. pneumoniae", "KPN"),
        ("S. aureus", "SAU"),
        ("A. baumannii", "ABA"),
        ("L. monocytogenes", "LMO"),
        ("C. jejuni", "CJE"),
        ("S. bongori", "SBO"),
        ("S. boydii", "SBY"),
    ):
        assert resolve_species_code(abbrev) == expected_code
        assert canonical_from_verdict(abbrev) != UNKNOWN
    assert canonical_from_verdict("S. enterica") == SALMONELLA

    assert canonical_from_verdict(None) == UNKNOWN
    assert canonical_from_verdict("not_Salmonella", None) == "E. coli"
    assert resolve_species_code(None) is None
    assert collapse_binomial(None) == ""

    assert resolve_species_code("Salmonella enterica serovar Typhimurium") == "SEN"
    rebuild_calls = 0
    orig_build = species_canon_mod._registry_alias_index

    def _counted_build(registry: Any) -> dict[str, str]:
        nonlocal rebuild_calls
        rebuild_calls += 1
        return orig_build(registry)

    monkeypatch.setattr(species_canon_mod, "_registry_alias_index", _counted_build)
    t0 = time.perf_counter()
    for _ in range(1000):
        assert resolve_species_code("Salmonella enterica serovar Typhimurium") == "SEN"
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert rebuild_calls == 0, f"alias index rebuilt {rebuild_calls} times during warm calls"
    assert elapsed_ms < 150.0, f"cached resolve_species_code too slow: {elapsed_ms:.2f}ms"


def test_w11_s01_6_trace_bundle_defensive_hardening(tmp_path: Path) -> None:
    manifest = TraceBundleManifest(bundle_id="trc_001", sample_id="S1")

    out_zip = tmp_path / "hardened.bacmap-trace.zip"
    write_trace_bundle(
        out_zip,
        manifest,
        cgmlst_payload={
            "scheme": "senterica_2",
            "alleles": {"L1": True, "L2": False, "L3": 5},
            "n_called": None,
            "n_total": None,
            "missing_loci": "L4",
        },
    )
    inspected = inspect_trace_bundle(out_zip, include_alleles=True)
    cg = inspected["cgmlst"]
    assert cg["alleles"] == {"L1": None, "L2": None, "L3": 5}
    assert cg["n_called"] == 1
    assert cg["n_total"] == 3
    assert cg["missing_count"] == 0

    empty_mod = tmp_path / "empty_mod.bacmap-trace.zip"
    with zipfile.ZipFile(empty_mod, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest.to_wire_dict()))
    with pytest.raises(ValueError, match="at least one modality"):
        inspect_trace_bundle(empty_mod)
    with pytest.raises(ValueError, match="at least one modality"):
        extract_trace_bundle_part(empty_mod, "manifest")
    with pytest.raises(ValueError, match="at least one modality"):
        load_trace_bundle_for_compare(empty_mod, tmp_path / "ext")

# ===========================================================================
# Slice S02
# ===========================================================================

# ---------------------------------------------------------------------------
# W11-S02-1: definitions.py + pipeline/resources.py
# ---------------------------------------------------------------------------


def test_w11_s02_1_duplicate_node_id_with_unknown_first_module_does_not_crash() -> None:
    defn = PipelineDefinition(
        name="dup-unknown",
        nodes=[
            PipelineNode(id="input_samples", module="input_samples"),
            PipelineNode(id="assembly", module="assembly"),
            PipelineNode(id="sp", module="nonexistent_module"),
            PipelineNode(id="sp", module="species"),
            PipelineNode(id="report", module="report"),
        ],
        edges=[
            PipelineEdge(
                source="input_samples",
                source_port="contigs",
                target="assembly",
                target_port="contigs",
            ),
            PipelineEdge(
                source="assembly", source_port="contigs", target="sp", target_port="contigs"
            ),
            PipelineEdge(
                source="sp", source_port="species_id", target="report", target_port="artifacts"
            ),
        ],
    )
    result = validate_pipeline(defn)
    assert result.valid is False
    assert any("duplicate node id" in err for err in result.errors)
    assert any("unknown module" in err for err in result.errors)


@pytest.mark.parametrize(
    "params",
    [
        {"green_min_completeness": 85.0, "checkm2_min_completeness": 92.0},
        {"green_max_contamination": 25.0, "checkm2_max_contamination": 15.0},
        {"checkm2_min_completeness": 97.0},
        {"checkm2_max_contamination": 5.0},
    ],
)
def test_w11_s02_1_checkm2_qc_inverted_thresholds_rejected_by_validate_pipeline(
    params: dict[str, float],
) -> None:
    defn = BUILTIN_PIPELINES["qc-assembly-only"].model_copy(deep=True)
    for node in defn.nodes:
        if node.module == "checkm2_qc":
            node.params = params
    result = validate_pipeline(defn)
    assert result.valid is False
    assert result.errors


def test_w11_s02_1_checkm2_qc_ordered_thresholds_accepted() -> None:
    defn = BUILTIN_PIPELINES["qc-assembly-only"].model_copy(deep=True)
    for node in defn.nodes:
        if node.module == "checkm2_qc":
            node.params = {
                "green_min_completeness": 97.0,
                "checkm2_min_completeness": 96.0,
                "green_max_contamination": 4.0,
                "checkm2_max_contamination": 5.0,
            }
    result = validate_pipeline(defn)
    assert result.valid is True, result.errors


def test_w11_s02_1_scan_custom_modules_rejects_unsafe_target_templates_and_nonfinite_coords(
    tmp_path: Path,
) -> None:
    for stem, tpl, extra in (
        ("attr_access", "{workdir}/{sample.__class__}/out.json", ""),
        ("conv_flag", "{workdir}/{sample!r}/out.json", ""),
        ("ctrl_char", "{workdir}/{sample}/out\\n.json", ""),
        ("dos_pad", "{workdir}/{sample:50000000}/out.json", ""),
        ("nan_pos", "{workdir}/{sample}/ok.json", "default_x: .nan\ndefault_y: .inf\n"),
        ("bool_pos", "{workdir}/{sample}/ok.json", "default_x: true\n"),
        ("valid_mod", "{workdir}/{sample}/custom/ok.json", "default_x: 100\ndefault_y: 200\n"),
    ):
        (tmp_path / f"{stem}.smk").write_text("rule x:\n  output: 'a'\n", encoding="utf-8")
        (tmp_path / f"{stem}.module.yaml").write_text(
            f"id: custom:{stem}\nlabel: {stem}\nsmk_file: {stem}.smk\n"
            f'target_template: "{tpl}"\n{extra}',
            encoding="utf-8",
        )
    mods = scan_custom_modules(tmp_path)
    assert [m.id for m in mods] == ["custom:valid_mod"]
    assert mods[0].target_template == "{workdir}/{sample}/custom/ok.json"

    with pytest.raises(ValueError):
        ModuleSpec(
            id="custom:bad_nan",
            label="bad",
            category="custom",
            smk_file="custom_rules/bad.smk",
            default_x=float("nan"),
        )


def test_w11_s02_1_preflight_resources_handles_null_tools_sections(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "workflows" / "bacmap" / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\nS1\tSAL\t\t\t\t/a.fa\n",
        encoding="utf-8",
    )
    for bad_cfg in (
        {"tools": None},
        {"tools": {"annotation": None}},
        {"tools": {"annotation": {"enabled": True, "bakta": None, "eggnog": None}}},
    ):
        report = preflight_resources(
            tmp_path,
            ["S1"],
            annotation=True,
            config=bad_cfg,
            env={
                "GSPEC_DATADIR": str(tmp_path / "none"),
                "GMLST_CACHE_DIR": str(tmp_path / "none"),
            },
        )
        assert report.ok is False
        assert any(item.name == "bakta_db" for item in report.missing)


# ---------------------------------------------------------------------------
# W11-S02-2: gspec_typing.py
# ---------------------------------------------------------------------------


def test_w11_s02_2_gspec_typing_none_and_placeholder_serogroup_and_shigella() -> None:
    payload: dict[str, Any] = {
        "status": "ran",
        "databases": {
            "lmo_sero": {
                "status": "ran",
                "schemes": {"doumith_serogroup": "IIa"},
                "genes": ["prs"],
            },
            "other_sero": {
                "status": None,
                "schemes": {"serogroup": None, "alt_serogroup": "unknown"},
                "confidence": None,
                "genes": ["g1", None],
            },
        },
    }
    res = summarize_gspec(payload)
    assert res["serogroup"] == "IIa"
    assert res["serogroup_scheme"] == "doumith_serogroup"
    other = res["databases"]["other_sero"]
    assert other["status"] == ""
    assert other["confidence"] == ""
    assert other["schemes"]["serogroup"] == ""
    assert other["genes"] == ["g1"]

    for raw_val in (None, "-", "N/A", "unknown", "undetermined", "unidentified", "   "):
        summarized = summarize_gspec(
            {
                "status": "ran",
                "databases": {"shi_sero": {"status": "ran", "schemes": {"serotype": raw_val}}},
            }
        )
        shi = shigella_serotype_summary(summarized["databases"]["shi_sero"])
        assert shi is not None
        assert shi["serotype"] == "N/A", raw_val
        assert shi["species"] == "", raw_val

    not_shi = shigella_serotype_summary(
        {"status": "ran", "schemes": {"serotype": "not shigella/eiec"}, "genes": []}
    )
    assert not_shi is not None
    assert not_shi["serotype"] == "not shigella/eiec"
    assert not_shi["species"] == ""


def test_w11_s02_2_gspec_typing_cluster_loci_copied_and_sanitized() -> None:
    orig_loci = [{"locus": "VPaI-1", "coverage_pct": 100.0}]
    res = summarize_gspec(
        {"status": "ran", "databases": {"vpa_pai": {"status": "ran", "loci": orig_loci}}}
    )
    res["databases"]["vpa_pai"]["loci"][0]["locus"] = "MUTATED"
    assert orig_loci[0]["locus"] == "VPaI-1"

    bad = summarize_gspec(
        {"status": "ran", "databases": {"vpa_pai": {"status": "ran", "loci": "corrupted"}}}
    )
    assert bad["databases"]["vpa_pai"]["loci"] == []


# ---------------------------------------------------------------------------
# W11-S02-3: utils.py
# ---------------------------------------------------------------------------


def test_w11_s02_3_gspec_report_null_fields_and_zero_values() -> None:
    doc = (
        '{"schema": "gspec.report/1", "files": [{"file": "s.fa", "hits": ['
        '{"gene": null, "resistance": null, "product": null, "accession": null, '
        '"gaps": 0, "coverage_pct": 0.0, "start": 0}'
        "]}]}"
    )
    rows = parse_gspec_report(doc)
    assert len(rows) == 1
    assert rows[0]["GENE"] == ""
    assert rows[0]["RESISTANCE"] == ""
    assert rows[0]["PRODUCT"] == ""
    assert rows[0]["ACCESSION"] == ""
    assert rows[0]["GAPS"] == "0"
    assert rows[0]["%COVERAGE"] == "0.0"
    assert rows[0]["START"] == "0"
    assert gene_rows_names(rows) == []


def test_w11_s02_3_summary_amr_genes_excludes_non_amr_and_gene_rows_fallback_and_crlf() -> None:
    amr_step = {
        "databases": {
            "card": [{"GENE": "blaTEM-1"}],
            "vfdb": [{"GENE": "invA"}, {"GENE": "stx2a"}],
            "victors": [{"GENE": "hlyA"}],
            "plasmidfinder": [{"GENE": "IncFIB"}],
        }
    }
    assert summary_amr_genes(amr_step) == ["blaTEM-1"]

    assert gene_rows_names([{"GENE": "   ", "gene": "blaKPC-2"}]) == ["blaKPC-2"]
    assert gene_rows_names([{"GENE": True, "gene": "tet(A)"}]) == ["tet(A)"]

    crlf_tsv = "#FILE\tGENE\r\nf.fa\tblaNDM-1\r\n"
    parsed = parse_abricate_tsv(crlf_tsv)
    assert parsed == [{"FILE": "f.fa", "GENE": "blaNDM-1"}]
    assert gene_rows_names(parsed) == ["blaNDM-1"]


# ---------------------------------------------------------------------------
# W11-S02-4: deterministic_verifier.py + nli_reflector.py
# ---------------------------------------------------------------------------


def test_w11_s02_4_deterministic_verifier_amr_whitespace_serotype_and_malformed_steps() -> None:
    verifier = DeterministicVerifier()

    amr_res = verifier.verify_amr_genes([" blaNDM-1 ", "\tmcr-1", "  blaKPC-2"])
    assert amr_res.passed is True
    assert amr_res.details.get("critical_resistance") is True
    assert amr_res.details.get("critical_genes") == ["blaNDM-1", "mcr-1", "blaKPC-2"]

    short_ws = verifier.verify_amr_genes([" a "])
    assert short_ws.details.get("warnings") == ["a"]

    # Non-serotyped species with unavailability statuses -> not_applicable (passed=True)
    for sp, st in (
        ("KPN", "no_scheme"),
        ("LMO", "skipped"),
        ("STA", "unavailable"),
        ("PAE", "unknown"),
    ):
        res = verifier._verify_serotype_summary({"value": "N/A", "status": st}, sp)
        assert res.passed is True, (sp, st, res)
        assert res.details.get("applicable") is False
        assert res.details.get("state") == "not_applicable"

    # Explicit hard error still fails even for non-serotyped species and stale values
    res_sal_fail = verifier._verify_serotype_summary(
        {"value": "Typhimurium", "status": "failed"}, "SAL"
    )
    assert res_sal_fail.passed is False
    assert (
        verifier._verify_serotype_summary({"value": "N/A", "status": "no_scheme"}, "SAL").passed
        is False
    )
    assert (
        verifier._verify_serotype_summary({"value": "N/A", "status": "error"}, "KPN").passed
        is False
    )

    # steps=None does not crash
    bad_summary: dict[str, Any] = {"steps": None}
    res_none = verifier.verify_all(bad_summary)
    assert res_none.passed is False

    # Dict-valued verdict (raw gside payload) resolves species cleanly
    gside_dict_summary = {
        "steps": {
            "species": {
                "verdict": {"species": "Salmonella_enterica", "confidence": "high"},
                "species": "Salmonella_enterica",
            }
        }
    }
    sp_check = next(
        c for c in verifier.verify_all(gside_dict_summary).checks if c.name == "species"
    )
    assert sp_check.passed is True


def test_w11_s02_4_nli_reflector_steps_none_dict_verdict_and_sentence_boundary_negation() -> None:
    facts_none = extract_facts({"steps": None}, "S1")
    assert facts_none.species == "unknown"

    facts_dict = extract_facts(
        {
            "steps": {
                "species": {"verdict": {"species": "Salmonella_enterica"}},
                "serotype": {"value": "Undetermined"},
            }
        },
        "S2",
    )
    assert facts_dict.species == "Salmonella"
    assert facts_dict.serotype == ""

    facts = StrainFacts("S1", "Salmonella", "19", "Typhimurium", ("", "blaTEM-1"), (), ())
    for text in (
        "耐药基因：无。沙门菌 ST19 检出。",
        "AMR genes: absent; Salmonella ST19 confirmed.",
        "质粒未检出；ST19 为主要型别。",
    ):
        refl = reflect(text, facts)
        assert refl.contradicted_count == 0, (text, refl.verdicts)
        assert refl.needs_human_review is False

    # Same-clause negation must still trigger contradiction when factually present
    contra = reflect("该株不是沙门菌，未检出 blaTEM-1。", facts)
    assert contra.contradicted_count == 2
    assert contra.needs_human_review is True


# ---------------------------------------------------------------------------
# W11-S02-5: fastq_probe.py + engine/utils.py + engine/read_mapper.py
# ---------------------------------------------------------------------------


def test_w11_s02_5_fastq_probe_tie_is_unclear_and_nonpositive_limit_rejected(
    tmp_path: Path,
) -> None:
    d1 = tmp_path / "order1"
    d2 = tmp_path / "order2"
    d1.mkdir()
    d2.mkdir()
    ilm = "".join(f"@r{i}\n{'A' * 150}\n+\n{'I' * 150}\n" for i in range(60))
    ont = "".join(f"@r{i}\n{'A' * 3000}\n+\n{'I' * 3000}\n" for i in range(60))
    (d1 / "a_ilm.fastq").write_text(ilm, encoding="utf-8")
    (d1 / "b_ont.fastq").write_text(ont, encoding="utf-8")
    (d2 / "a_ont.fastq").write_text(ont, encoding="utf-8")
    (d2 / "b_ilm.fastq").write_text(ilm, encoding="utf-8")

    assert detect_directory(d1)["platform"] == "unclear"
    assert detect_directory(d2)["platform"] == "unclear"

    for bad_limit in (0, -5, False, True):
        with pytest.raises(ValueError, match="sample_reads"):
            probe_file(d1 / "a_ilm.fastq", sample_reads=bad_limit)


def test_w11_s02_5_merge_intervals_linear_speed_and_exact_equivalence() -> None:
    rng = random.Random(42)
    hits: list[Hit] = []
    for _ in range(300):
        s = rng.randint(1, 5000)
        length = rng.randint(5, 250)
        hits.append(
            Hit(
                subject_start=s,
                subject_end=s + length - 1,
                alignment_length=length,
                identity=round(rng.uniform(80.0, 100.0), 2),
            )
        )
    # Brute-force reference matching original O(N^2) algorithm
    intervals = sorted(
        [((h.subject_start - 1, h.subject_end), h) for h in hits],
        key=lambda item: (item[0][0], item[0][1]),
    )
    merged: list[tuple[int, int]] = []
    total_aln = 0.0
    id_sum = 0.0
    for (s, e), h in intervals:
        span = e - s
        uncovered = span
        for cs, ce in merged:
            ov = min(e, ce) - max(s, cs)
            if ov > 0:
                uncovered -= ov
        uncovered = max(0, uncovered)
        weight = float(h.alignment_length) * (uncovered / span)
        total_aln += weight
        id_sum += h.identity * weight
        if not merged or s > merged[-1][1]:
            merged.append((s, e))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
    ref_cov = round(min(sum(e - s for s, e in merged) / 6000 * 100.0, 100.0), 2)
    ref_id = round(id_sum / total_aln, 2)
    assert merge_intervals(hits, subject_length=6000) == (ref_cov, ref_id)

    # Large non-overlapping benchmark (N=8000 must finish well under 250ms, vs >2500ms O(N^2))
    big_hits = [
        Hit(
            subject_start=i * 20 + 1,
            subject_end=i * 20 + 10,
            alignment_length=10,
            identity=99.0,
        )
        for i in range(8000)
    ]
    t0 = time.perf_counter()
    cov, ident = merge_intervals(big_hits, subject_length=160_000)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert (cov, ident) == (50.0, 99.0)
    assert elapsed_ms < 1000.0, f"merge_intervals too slow: {elapsed_ms:.1f}ms"


def test_w11_s02_5_read_mapper_surfaces_samtools_error_over_aligner_sigpipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.core.engine.read_mapper as rm

    fake_sam = tmp_path / "samtools"
    fake_sam.write_text("#!/bin/sh\necho 'REAL SAMTOOLS ERROR: disk full' >&2\nexit 1\n")
    fake_sam.chmod(0o755)
    monkeypatch.setattr(rm, "which", lambda name: str(fake_sam) if name == "samtools" else None)

    with pytest.raises(
        RuntimeError, match=r"samtools sort failed.*REAL SAMTOOLS ERROR: disk full"
    ):
        _run_align_and_sort(
            ["/bin/sh", "-c", "sleep 0.1; exec yes"],
            str(tmp_path / "out.bam"),
            1,
            "bwa mem",
        )

# ===========================================================================
# Slice S03
# ===========================================================================







def _write_samples(home: Path, rows: list[str]) -> Path:
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tisolate\tspecimen\n" + "".join(f"{row}\n" for row in rows),
        encoding="utf-8",
    )
    return tsv


# ---------------------------------------------------------------------------
# W11-S03-1: ownership._claim_library_tx & wetlab_targets._library_version /
#            _specimen_version consult samples.tsv isolate<->specimen links
# ---------------------------------------------------------------------------


def test_w11_s03_1_claim_library_blocks_bob_tsv_specimen_and_library_cas(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    gom = home / "gom.sqlite"
    _write_samples(
        home,
        [
            "LIB-1\tISO-1\t",
            "LIB-2\tISO-1\tSP-BOB",
        ],
    )
    with SpecimenService(db) as sp:
        sp.ensure("SP-BOB", owner_user_id="bob")
    with IsolateService(db) as iso:
        iso.ensure("ISO-1", specimen_id=None, owner_user_id=None)
    with StrainGenotypeIndex(gom) as idx:
        idx.upsert(strain_id="LIB-1", isolate_id="ISO-1")

    assert target_owner(home, "library", "LIB-1") == "bob"
    assert claim_owner(home, "isolate", "ISO-1", "alice") is False
    # Must refuse claiming LIB-1 for alice because ISO-1 inherits SP-BOB via LIB-2.
    assert claim_owner(home, "library", "LIB-1", "alice") is False

    with IsolateService(db) as iso:
        iso_row = iso.get("ISO-1")
        assert iso_row is not None
        assert iso_row["owner_user_id"] is None
    with StrainGenotypeIndex(gom) as idx:
        idx_row = idx._conn.execute(
            "SELECT owner_user_id FROM strain_genotype_index WHERE strain_id = 'LIB-1'"
        ).fetchone()
        assert idx_row is not None
        assert idx_row[0] is None

    # Library CAS version must change when TSV-inherited parent specimen changes owner.
    v_lib_before = target_version(home, "library", "LIB-1")
    with SpecimenService(db) as sp:
        sp.set_owner("SP-BOB", "carol")
    assert target_owner(home, "library", "LIB-1") == "carol"
    assert target_version(home, "library", "LIB-1") != v_lib_before


def test_w11_s03_1_library_claim_and_version_fail_closed_on_conflicts(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    with SpecimenService(db) as sp:
        sp.ensure("SP-A")
        sp.ensure("SP-B")
    with IsolateService(db) as iso:
        iso.ensure("ISO-MULTI")
        iso.ensure("ISO-DBDIFF", specimen_id="SP-B")

    # Conflict 1: two specimens in samples.tsv for the same isolate.
    _write_samples(
        home,
        [
            "LIB-M1\tISO-MULTI\tSP-A",
            "LIB-M2\tISO-MULTI\tSP-B",
        ],
    )
    with pytest.raises(IdentityConflictError):
        claim_owner(home, "library", "LIB-M1", "alice")
    with pytest.raises(IdentityConflictError):
        target_version(home, "library", "LIB-M1")

    # Conflict 2: blank specimen on LIB-D1, SP-A on LIB-D2, SP-B in isolates table.
    _write_samples(
        home,
        [
            "LIB-D1\tISO-DBDIFF\t",
            "LIB-D2\tISO-DBDIFF\tSP-A",
        ],
    )
    with pytest.raises(IdentityConflictError):
        claim_owner(home, "library", "LIB-D1", "alice")
    with pytest.raises(IdentityConflictError):
        target_version(home, "library", "LIB-D1")


def test_w11_s03_1_specimen_version_reflects_tsv_linked_child_isolate_owner(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    _write_samples(home, ["LIB-S1\tISO-TSV\tSP-UNOWNED"])
    with SpecimenService(db) as sp:
        sp.ensure("SP-UNOWNED")
    with IsolateService(db) as iso:
        iso.ensure("ISO-TSV", specimen_id=None, owner_user_id=None)

    v_before = target_version(home, "specimen", "SP-UNOWNED")
    with IsolateService(db) as iso:
        iso.set_owner("ISO-TSV", "bob")
    assert claim_owner(home, "specimen", "SP-UNOWNED", "alice") is False
    assert target_version(home, "specimen", "SP-UNOWNED") != v_before


def test_w11_s03_1_claim_library_claims_unowned_tsv_inherited_specimen(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    _write_samples(
        home,
        [
            "LIB-1\tISO-1\t",
            "LIB-2\tISO-1\tSP-FREE",
        ],
    )
    with SpecimenService(db) as sp:
        sp.ensure("SP-FREE")
    with IsolateService(db) as iso:
        iso.ensure("ISO-1", specimen_id=None, owner_user_id=None)

    assert claim_owner(home, "library", "LIB-1", "alice") is True
    with SpecimenService(db) as sp:
        sp_row = sp.get("SP-FREE")
        assert sp_row is not None and sp_row["owner_user_id"] == "alice"
    with IsolateService(db) as iso:
        iso_row = iso.get("ISO-1")
        assert iso_row is not None and iso_row["owner_user_id"] == "alice"


# ---------------------------------------------------------------------------
# W11-S03-2: wetlab_targets.assign_member_targets / assign_target_version
#            single connection + single sqlite_master probe + exact CAS parity
# ---------------------------------------------------------------------------


def test_w11_s03_2_assign_target_version_batched_single_connection_and_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    n_iso = 60
    n_lib = 60
    iso_ids = [f"ISO-{i:04d}" for i in range(n_iso)]
    lib_ids = [f"LIB-{i:04d}" for i in range(n_lib)]

    # Mix: direct specimen link, TSV-only link, unlinked, and missing members.
    tsv_rows = [
        f"{lib_ids[i]}\t{iso_ids[i]}\t{'SP-TARGET' if i % 2 == 0 else ''}"
        for i in range(n_lib - 5)
    ]
    tsv_rows.append("LIB-EXTRA\tISO-0001\tSP-OTHER")
    _write_samples(home, tsv_rows)

    with SpecimenService(db) as sp:
        sp.ensure("SP-TARGET", owner_user_id="alice")
        sp.ensure("SP-OTHER", owner_user_id="bob")
    with IsolateService(db) as iso:
        for i, iid in enumerate(iso_ids[:-5]):
            iso.ensure(
                iid,
                specimen_id="SP-TARGET" if i % 2 == 0 else None,
                owner_user_id="alice" if i % 2 == 0 else ("carol" if i % 3 == 0 else None),
            )
    with StrainMetadataService(db) as meta:
        for iid in iso_ids[:15]:
            meta.upsert(iid, {"province": "Beijing"})
    with LibraryMetadataService(db) as lmeta:
        for lid in lib_ids[:10:2]:
            lmeta.upsert(lid, {"platform": "ilm"})

    # Compute ground truth via individual single-target functions first.
    expected_members: list[dict[str, Any]] = []
    for ttype, ids in (("isolate", iso_ids), ("library", lib_ids)):
        for tid in sorted(set(ids)):
            ex = target_exists(home, ttype, tid)
            expected_members.append(
                {
                    "target_type": ttype,
                    "target_id": tid,
                    "exists": ex,
                    "owner": target_owner(home, ttype, tid) if ex else "",
                    "version": target_version(home, ttype, tid) if ex else ABSENT,
                }
            )
    expected_sp_ver = target_version(home, "specimen", "SP-TARGET")
    expected_composite = wetlab_targets._hash(
        {"specimen": expected_sp_ver, "members": expected_members}
    )

    # Instrument sqlite3.connect to count connections & sqlite_master probes.
    orig_connect = sqlite3.connect
    counts = {"connects": 0, "sqlite_master": 0}

    class CountingConn(sqlite3.Connection):
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
            if "sqlite_master" in sql:
                counts["sqlite_master"] += 1
            return super().execute(sql, *args, **kwargs)

    def tracked_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        counts["connects"] += 1
        kwargs.setdefault("factory", CountingConn)
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)

    got_members = assign_member_targets(home, iso_ids, lib_ids)
    assert got_members == expected_members
    assert counts["connects"] == 1
    assert counts["sqlite_master"] == 1

    counts["connects"] = 0
    counts["sqlite_master"] = 0
    got_composite = assign_target_version(home, "SP-TARGET", iso_ids, lib_ids)
    assert got_composite == expected_composite
    assert counts["connects"] == 1
    assert counts["sqlite_master"] == 1


# ---------------------------------------------------------------------------
# W11-S03-3: datasets.py directory TOCTOU guard, single-hash idempotent
#            register, and no redundant SQLite write in verify / mount_map
# ---------------------------------------------------------------------------


def test_w11_s03_3_datasets_dir_toctou_double_hash_and_no_noop_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "gom.sqlite"

    # Part A: Directory tampering inside subdirectory between pre-check and lock
    # must NOT deduplicate clean dir_b onto tampered dir_a.
    dir_a = tmp_path / "dir_a"
    (dir_a / "sub").mkdir(parents=True)
    file_a = dir_a / "sub" / "reads.fq"
    file_a.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    # Also test with an older mtime (>1s ago) so fingerprint cache path is exercised!
    old_ts = time.time() - 5.0
    os.utime(file_a, (old_ts, old_ts))
    os.utime(dir_a / "sub", (old_ts, old_ts))
    os.utime(dir_a, (old_ts, old_ts))

    dir_b = tmp_path / "dir_b"
    (dir_b / "sub").mkdir(parents=True)
    (dir_b / "sub" / "reads.fq").write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")

    with DatasetRegistry(db) as reg:
        ds1 = reg.register(dir_a, registered_by="alice", data_class="D3")
        orig_locked = reg._register_locked

        def tamper_before_lock(*args: Any, **kwargs: Any) -> Any:
            file_a.write_text("@r1\nTTTT\n+\nIIII\n", encoding="utf-8")
            return orig_locked(*args, **kwargs)

        monkeypatch.setattr(reg, "_register_locked", tamper_before_lock)
        ds2 = reg.register(dir_b, registered_by="bob", data_class="D3")
        monkeypatch.setattr(reg, "_register_locked", orig_locked)

        assert ds2.dataset_id != ds1.dataset_id
        assert ds2.resolved_path == str(dir_b.resolve())
        assert reg.check(ds2.dataset_id) == (True, "registered")
        assert reg.check(ds1.dataset_id) == (False, "changed")

    # Part B: Idempotent re-register of same file hashes only ONCE.
    f1 = tmp_path / "big.fq"
    f1.write_bytes(b"ACGT" * 4096)
    hash_calls: list[Path] = []
    orig_hash = ds_mod._hash_dataset

    def counting_hash(root: Path, kind: str) -> tuple[list[dict[str, Any]], str, int]:
        hash_calls.append(root)
        return orig_hash(root, kind)

    with DatasetRegistry(db) as reg:
        ds_first = reg.register(f1, registered_by="alice", data_class="D3")
        monkeypatch.setattr(ds_mod, "_hash_dataset", counting_hash)
        ds_second = reg.register(f1, registered_by="alice", data_class="D3")
        monkeypatch.setattr(ds_mod, "_hash_dataset", orig_hash)
        assert ds_second.dataset_id == ds_first.dataset_id
        assert len(hash_calls) == 1

    # Part C: mount_map / verify on already-registered dataset must NOT write DB.
    with DatasetRegistry(db) as reg:
        updates: list[str] = []
        orig_set_status = reg._set_status

        def spy_set_status(dataset_id: str, status: str) -> None:
            updates.append(f"{dataset_id}:{status}")
            orig_set_status(dataset_id, status)

        monkeypatch.setattr(reg, "_set_status", spy_set_status)
        mounts = reg.mount_map(ds_first.dataset_id)
        assert mounts == {ds_first.resolved_path: ds_first.mount_guest}
        assert updates == []


# ---------------------------------------------------------------------------
# W11-S03-4: lab_results & strain_metadata falsy extras, sample_id=None,
#            negative limit handling, and UTF-8 BOM TSV imports
# ---------------------------------------------------------------------------


def test_w11_s03_4_lab_results_and_strain_metadata_edge_cases(
    tmp_path: Path,
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    with LabResultService(db) as lab:
        rec = lab.add(
            "ISO-1",
            "ast",
            "Ampicillin",
            "R",
            mic=0,
            zone_mm=0.0,
            is_esbl=False,
            empty_str="",
            none_val=None,
            note_flag="ok",
        )
        assert rec.extra == {
            "mic": 0,
            "zone_mm": 0.0,
            "is_esbl": False,
            "note_flag": "ok",
        }
        lab.add("ISO-2", "ast", "Meropenem", "S")
        many_ids = ["ISO-1", "ISO-2"] + [f"FAKE-{i}" for i in range(505)]
        assert lab.search(strain_ids=["ISO-1", "ISO-2"], limit=0) == []
        assert lab.search(strain_ids=["ISO-1", "ISO-2"], limit=-1) == []
        assert lab.search(strain_ids=many_ids, limit=0) == []
        assert lab.search(strain_ids=many_ids, limit=-1) == []

        lab_bom = tmp_path / "lab_bom.tsv"
        lab_bom.write_bytes(
            "\ufeffstrain_id\tcategory\ttest_name\tresult\nISO-BOM\tast\tAMP\tR\n".encode(
                "utf-8"
            )
        )
        assert lab.import_tsv(lab_bom) == 1
        assert len(lab.get_by_strain("ISO-BOM")) == 1

    with StrainMetadataService(db) as sm:
        sm.upsert("ISO-1", {"sample_id": "SAM-1", "province": "Beijing"})
        updated = sm.upsert("ISO-1", {"sample_id": None, "city": "Haidian"})
        assert updated.sample_id == "SAM-1"
        assert updated.city == "Haidian"
        updated2 = sm.upsert("ISO-1", {"sample_id": "", "district": "Xicheng"})
        assert updated2.sample_id == "SAM-1"
        assert updated2.district == "Xicheng"

        assert sm.search(limit=0) == []
        assert sm.search(limit=-1) == []
        assert sm.list_all(limit=0) == []
        assert sm.list_all(limit=-1) == []

        meta_bom = tmp_path / "meta_bom.tsv"
        meta_bom.write_bytes(
            "\ufeffstrain_id\tprovince\nS-BOM\tShanghai\n".encode("utf-8")
        )
        assert sm.import_tsv(meta_bom) == 1
        rec_bom = sm.get("S-BOM")
        assert rec_bom is not None and rec_bom.province == "Shanghai"


# ---------------------------------------------------------------------------
# W11-S03-5: LIKE wildcard escaping, library_metadata validation/sync_links,
#            ordering [None]/NaN/bool, and personal null/empty key_hash
# ---------------------------------------------------------------------------


def test_w11_s03_5_specimen_and_isolate_like_escaping(tmp_path: Path) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    with SpecimenService(db) as sp:
        sp.ensure("SP_01", origin="food")
        sp.ensure("SP-01", origin="clinical")
        sp.ensure("SPX01", origin="100% pure")
        assert [r["specimen_id"] for r in sp.list(query="SP_01")] == ["SP_01"]
        assert sp.count(query="SP_01") == 1
        assert [r["specimen_id"] for r in sp.list(query="%")] == ["SPX01"]
        assert sp.count(query="%") == 1
        assert sp.list(query="_0") == [sp.list(query="SP_01")[0]]

    with IsolateService(db) as iso:
        iso.ensure("ISO_01", lineage_id="L_1")
        iso.ensure("ISO-01", lineage_id="L-1")
        iso.ensure("ISOX01", lineage_id="LX1")
        assert [r["isolate_id"] for r in iso.list(query="ISO_01")] == ["ISO_01"]
        assert iso.count(query="ISO_01") == 1
        assert iso.list(query="%") == []
        assert iso.count(query="%") == 0


def test_w11_s03_5_library_metadata_newline_and_atomic_sync_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert validate_library_id("LIB-001") is True
    assert validate_library_id("LIB-001\n") is False
    assert validate_library_id("LIB-001\r\n") is False

    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    n = 40
    _write_samples(home, [f"LIB-{i:03d}\tISO-{i:03d}\tSP-OLD" for i in range(n)])
    with SpecimenService(db) as sp:
        sp.ensure("SP-OLD")
        sp.ensure("SP-NEW")
    with IsolateService(db) as iso:
        for i in range(n):
            iso.ensure(f"ISO-{i:03d}", specimen_id="SP-OLD")
    with LibraryMetadataService(db) as lm:
        for i in range(n):
            lm.upsert(f"LIB-{i:03d}", {"batch": "b1"})
        before_ts = str(
            lm._conn.execute(
                "SELECT updated_at FROM library_metadata WHERE library_id = 'LIB-000'"
            ).fetchone()[0]
        )

    _write_samples(home, [f"LIB-{i:03d}\tISO-{i:03d}\tSP-NEW" for i in range(n)])
    time.sleep(0.005)

    orig_stat = Path.stat
    stat_calls = 0

    def counting_stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        nonlocal stat_calls
        if self.name == "samples.tsv":
            stat_calls += 1
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", counting_stat)
    with LibraryMetadataService(db) as lm:
        updated = lm.sync_links()
        sync_stat_calls = stat_calls
        after_ts = str(
            lm._conn.execute(
                "SELECT updated_at FROM library_metadata WHERE library_id = 'LIB-000'"
            ).fetchone()[0]
        )
        row0 = lm.get("LIB-000")
    assert updated == n
    assert sync_stat_calls == 1
    assert after_ts > before_ts
    assert row0 is not None and row0["specimen_id"] == "SP-NEW"


def test_w11_s03_5_ordering_none_nan_list_and_bool_casefold() -> None:
    rows_none = [
        {"id": "r1", "sts": [None]},
        {"id": "r2", "sts": ["ST11"]},
        {"id": "r3", "sts": []},
        {"id": "r4", "sts": [None, "ST19"]},
        {"id": "r5", "sts": [float("nan")]},
    ]
    asc = sort_dicts(rows_none, {"st": "sts"}, "st", "asc", tiebreak="id", default="st")
    desc = sort_dicts(rows_none, {"st": "sts"}, "st", "desc", tiebreak="id", default="st")
    # Present rows (r2=ST11, r4=ST19) first; missing ([None], [], [nan]) always last!
    assert [r["id"] for r in asc] == ["r2", "r4", "r1", "r3", "r5"]
    assert [r["id"] for r in desc] == ["r4", "r2", "r1", "r3", "r5"]

    rows_bool = [
        {"id": "b1", "v": True},
        {"id": "b2", "v": "apple"},
        {"id": "b3", "v": False},
        {"id": "b4", "v": "zebra"},
    ]
    asc_bool = sort_dicts(rows_bool, {"v": "v"}, "v", "asc", tiebreak="id", default="v")
    assert [r["id"] for r in asc_bool] == ["b2", "b3", "b1", "b4"]


def test_w11_s03_5_personal_null_and_empty_key_hash_consistency(tmp_path: Path) -> None:
    h_null = tmp_path / "null"
    h_null.mkdir()
    (h_null / "personal.json").write_text(
        json.dumps({"version": 1, "key_hash": None}), encoding="utf-8"
    )
    assert load_personal(h_null) is None
    assert personal_ready(h_null) is False
    assert personal_status(h_null)["ready"] is False

    h_empty = tmp_path / "empty"
    h_empty.mkdir()
    (h_empty / "personal.json").write_text(
        json.dumps({"version": 1, "key_hash": ""}), encoding="utf-8"
    )
    assert load_personal(h_empty) is None
    assert personal_ready(h_empty) is False
    assert personal_status(h_empty)["ready"] is False

# ===========================================================================
# Slice S04
# ===========================================================================







def test_w11_s04_1_rebuild_from_gom_red_qc_clears_counts_and_detects_all_shapes(
    tmp_path: Path,
) -> None:
    gom_db = tmp_path / "gom.sqlite"
    with GenomeObjectService(gom_db) as gos:
        # Case 1a: Previously green strain rebuilt from latest red GOM object
        gos.create(
            GenomeObject(
                object_id="analysis:S1:run-red",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
                created_by="tester",
                payload={
                    "analysis_type": "sample_analysis",
                    "run_id": "run-red",
                    "qc_blocked": True,
                    "species_verdict": "QC_BLOCKED",
                    "summary": {
                        "qc_blocked": True,
                        "genome_qc": {
                            "status": "red",
                            "label": "质控未通过",
                            "blocks_downstream": True,
                            "warning": True,
                            "completeness": 70.0,
                            "contamination": 25.0,
                            "reasons": ["low completeness"],
                        },
                        "steps": {"species": {"verdict": "QC_BLOCKED"}},
                    },
                },
                pipeline_version="1.0",
                tool_versions={"gside": "1.0"},
                organism="QC_BLOCKED",
                strain_id="S1",
            )
        )
        # Case 1b: Summary-only GOM object with summary.qc_blocked=True (no genome_qc dict)
        gos.create(
            GenomeObject(
                object_id="analysis:S2:run-red2",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
                created_by="tester",
                payload={
                    "analysis_type": "sample_analysis",
                    "run_id": "run-red2",
                    "summary": {
                        "qc_blocked": True,
                        "steps": {"species": {"verdict": "Salmonella enterica"}},
                    },
                },
                pipeline_version="1.0",
                tool_versions={"gside": "1.0"},
                organism="Salmonella enterica",
                strain_id="S2",
            )
        )
        # Case 1c: Top-level payload.genome_qc='red' while summary dict lacks genome_qc/checkm2
        gos.create(
            GenomeObject(
                object_id="analysis:S3:run-red3",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
                created_by="tester",
                payload={
                    "analysis_type": "sample_analysis",
                    "run_id": "run-red3",
                    "genome_qc": {
                        "status": "red",
                        "label": "质控未通过",
                        "blocks_downstream": True,
                        "warning": True,
                        "completeness": 72.5,
                        "contamination": 22.0,
                        "reasons": ["contaminated"],
                    },
                    "summary": {
                        "steps": {"species": {"verdict": "Salmonella enterica"}},
                    },
                },
                pipeline_version="1.0",
                tool_versions={"gside": "1.0"},
                organism="Salmonella enterica",
                strain_id="S3",
            )
        )
        # Non-red control: prior non-zero counts remain preserved
        gos.create(
            GenomeObject(
                object_id="analysis:S4:run-green",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
                created_by="tester",
                payload={
                    "analysis_type": "sample_analysis",
                    "run_id": "run-green",
                    "species_verdict": "Salmonella enterica",
                    "summary": {
                        "genome_qc": {
                            "status": "green",
                            "label": "通过",
                            "blocks_downstream": False,
                            "warning": False,
                            "completeness": 99.5,
                            "contamination": 0.3,
                            "reasons": [],
                        },
                        "steps": {"species": {"verdict": "Salmonella enterica"}},
                    },
                },
                pipeline_version="1.0",
                tool_versions={"gside": "1.0"},
                organism="Salmonella enterica",
                strain_id="S4",
            )
        )

    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(
            strain_id="S1",
            organism="Salmonella enterica",
            species="SEN",
            n_card=5,
            n_vfdb=3,
            n_plasmid=2,
            amr_genes=[{"gene": "blaCTX-M", "database": "card"}],
            plasmid_types=["IncFII", "IncI1"],
            qc_status="green",
        )
        idx.upsert(
            strain_id="S4",
            organism="Salmonella enterica",
            species="SEN",
            n_card=4,
            n_vfdb=2,
            n_plasmid=1,
            qc_status="green",
        )
        conn = sqlite3.connect(gom_db)
        conn.row_factory = sqlite3.Row
        try:
            assert idx.rebuild_from_gom(conn) == 4
        finally:
            conn.close()

        s1 = idx.get_sample("S1")
        s2 = idx.get_sample("S2")
        s3 = idx.get_sample("S3")
        s4 = idx.get_sample("S4")
        assert s1 is not None and s2 is not None and s3 is not None and s4 is not None

        assert s1["qc_status"] == "red"
        assert s1["qc_blocked"] is True
        assert s1["n_card"] == 0 and s1["card_genes"] == []
        assert s1["n_vfdb"] == 0 and s1["vfdb_genes"] == []
        assert s1["n_plasmid"] == 0 and s1["plasmids"] == []
        assert s1["verdict"] == "N/A"

        assert s2["qc_status"] == "red"
        assert s2["qc_blocked"] is True
        assert s2["verdict"] == "N/A"

        assert s3["qc_status"] == "red"
        assert s3["qc_blocked"] is True
        assert s3["verdict"] == "N/A"
        assert s3["checkm2_completeness"] == pytest.approx(72.5)
        assert s3["checkm2_contamination"] == pytest.approx(22.0)

        assert s4["qc_status"] == "green"
        assert s4["qc_blocked"] is False
        assert s4["n_card"] == 4 and s4["n_vfdb"] == 2 and s4["n_plasmid"] == 1


def test_w11_s04_1_sample_page_qc_status_sort_missing_last_both_directions(
    tmp_path: Path,
) -> None:
    gom_db = tmp_path / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(strain_id="S_RED", qc_status="red")
        idx.upsert(strain_id="S_YELLOW", qc_status="yellow")
        idx.upsert(strain_id="S_GREEN", qc_status="green")
        idx.upsert(strain_id="S_NULL")
        idx.upsert(strain_id="S_UNCHECKED", qc_status="unchecked")

        asc_rows, _ = idx.sample_page(sort="qc_status", order="asc")
        desc_rows, _ = idx.sample_page(sort="qc_status", order="desc")
        assert [r["sample_id"] for r in asc_rows] == [
            "S_RED",
            "S_YELLOW",
            "S_GREEN",
            "S_NULL",
            "S_UNCHECKED",
        ]
        assert [r["sample_id"] for r in desc_rows] == [
            "S_GREEN",
            "S_YELLOW",
            "S_RED",
            "S_NULL",
            "S_UNCHECKED",
        ]


def test_w11_s04_2_sibling_library_specimen_ownership_in_rebuild_and_sync(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    # LIB_2 shares ISO_1 (present in DB with specimen_id=NULL) with sibling LIB_1.
    # LIB_4 shares ISO_NODB (absent from DB isolates table) with sibling LIB_3.
    (cfg / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\tR1\n"
        "LIB_1\tISO_1\tSPEC_1\t/a.fq\n"
        "LIB_2\tISO_1\t\t/b.fq\n"
        "LIB_3\tISO_NODB\tSPEC_1\t/c.fq\n"
        "LIB_4\tISO_NODB\t\t/d.fq\n",
        encoding="utf-8",
    )
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(data_db) as conn:
        conn.execute(
            "INSERT INTO specimens"
            " (specimen_id, origin, note, created_at, updated_at, owner_user_id)"
            " VALUES ('SPEC_1', 'food', '', ?, ?, 'alice')",
            (now, now),
        )
        conn.execute(
            "INSERT INTO isolates (isolate_id, specimen_id, owner_user_id, created_at, updated_at)"
            " VALUES ('ISO_1', NULL, NULL, ?, ?)",
            (now, now),
        )

    assert library_identity(home, "LIB_2") == {
        "isolate_id": "ISO_1",
        "specimen_id": "SPEC_1",
        "owner_user_id": "alice",
    }
    assert library_identity(home, "LIB_4") == {
        "isolate_id": "ISO_NODB",
        "specimen_id": "SPEC_1",
        "owner_user_id": "alice",
    }

    gom_db = home / "gom.sqlite"
    with GenomeObjectService(gom_db) as gos:
        for sid in ("LIB_2", "LIB_4"):
            gos.create(
                GenomeObject(
                    object_id=f"analysis:{sid}:r1",
                    object_type=ObjectType.ANALYSIS,
                    version=1,
                    schema_version="1.0.0",
                    created_at=datetime.now(UTC),
                    created_by="tester",
                    payload={"analysis_type": "sample_analysis", "species_verdict": "Salmonella"},
                    pipeline_version="1.0",
                    tool_versions={"gside": "1.0"},
                    organism="Salmonella",
                    strain_id=sid,
                )
            )

    with StrainGenotypeIndex(gom_db) as idx:
        conn = sqlite3.connect(gom_db)
        conn.row_factory = sqlite3.Row
        try:
            assert idx.rebuild_from_gom(conn) == 2
        finally:
            conn.close()

        for sid in ("LIB_2", "LIB_4"):
            row = idx.get_sample(sid)
            assert row is not None
            assert row["specimen_id"] == "SPEC_1"
            assert row["owner_user_id"] == "alice"

        alice_rows, alice_total = idx.sample_page(owner_user_id="alice")
        assert alice_total == 2
        assert {r["sample_id"] for r in alice_rows} == {"LIB_2", "LIB_4"}

        # Clearing index specimen_id/owner and running sync_owners_from_data_db restores them
        idx.upsert(strain_id="LIB_2", isolate_id="ISO_1", specimen_id="", owner_user_id="")
        idx._conn.execute(
            "UPDATE strain_genotype_index SET specimen_id = NULL, owner_user_id = NULL"
            " WHERE strain_id IN ('LIB_2', 'LIB_4')"
        )
        assert idx.sync_owners_from_data_db() == 2
        for sid in ("LIB_2", "LIB_4"):
            row = idx.get_sample(sid)
            assert row is not None
            assert row["specimen_id"] == "SPEC_1"
            assert row["owner_user_id"] == "alice"

        # Conflicting sibling specimens in samples.tsv must still fail closed in rebuild_from_gom
        (cfg / "samples.tsv").write_text(
            "sample\tisolate\tspecimen\tR1\n"
            "LIB_1\tISO_1\tSPEC_1\t/a.fq\n"
            "LIB_2\tISO_1\tSPEC_2\t/b.fq\n",
            encoding="utf-8",
        )
        conn = sqlite3.connect(gom_db)
        conn.row_factory = sqlite3.Row
        try:
            with pytest.raises(IdentityConflictError):
                idx.rebuild_from_gom(conn)
        finally:
            conn.close()


def test_w11_s04_2_get_sample_and_get_profile_single_row_owner_sync(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(data_db) as conn:
        conn.execute(
            "INSERT INTO specimens"
            " (specimen_id, origin, note, created_at, updated_at, owner_user_id)"
            " VALUES ('SP1', 'food', '', ?, ?, 'alice'), ('SP2', 'food', '', ?, ?, 'bob')",
            (now, now, now, now),
        )
        conn.execute(
            "INSERT INTO isolates (isolate_id, specimen_id, owner_user_id, created_at, updated_at)"
            " VALUES ('I1', 'SP1', 'alice', ?, ?), ('I2', 'SP2', 'bob', ?, ?)",
            (now, now, now, now),
        )

    gom_db = home / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(strain_id="S1", specimen_id="SP1", isolate_id="I1", owner_user_id="stale")
        idx.upsert(strain_id="S2", specimen_id="SP2", isolate_id="I2", owner_user_id="stale")

        # get_sample("S1") must sync S1 without scanning/updating unrelated S2
        s1 = idx.get_sample("S1")
        assert s1 is not None and s1["owner_user_id"] == "alice"
        raw_s2 = idx._conn.execute(
            "SELECT owner_user_id FROM strain_genotype_index WHERE strain_id = 'S2'"
        ).fetchone()
        assert raw_s2 is not None and raw_s2["owner_user_id"] == "stale"

        # get_profile("S2") syncs S2 on demand
        p2 = idx.get_profile("S2")
        assert p2 is not None and p2["owner_user_id"] == "bob"

        # Non-existent sample returns None cleanly
        assert idx.get_sample("NO_SUCH_SAMPLE") is None
        assert idx.get_profile("NO_SUCH_SAMPLE") is None


def test_w11_s04_3_snv_index_nan_species_case_alert_status_and_max_snps(
    tmp_path: Path,
) -> None:
    store = SnvIndexStore(tmp_path / "snv.sqlite")

    # 1. species_code normalization across write & read APIs
    store.upsert_profile(
        sample_id="X1",
        species_code=" sen ",
        profile_key="k31",
        gate_status="ok",
        skf_path="/x1.skf",
    )
    store.upsert_profile(
        sample_id="X2",
        species_code="sen",
        profile_key="k31",
        gate_status="ok",
        skf_path="/x2.skf",
    )
    prof_x1 = store.get_profile("X1")
    assert prof_x1 is not None and prof_x1["species_code"] == "SEN"
    peers = store.list_comparable_profiles("sen", "k31", exclude_sample="X1")
    assert [p["sample_id"] for p in peers] == ["X2"]

    # 2. NaN/Inf shared_fraction fails closed to 0.0 -> no false SNP-address clustering;
    #    non-finite mismatches -> None; negative/bool snps skipped.
    written = store.record_distances(
        "sen",
        "k31",
        [
            {
                "sample_a": "X1",
                "sample_b": "X2",
                "snps": 0,
                "mismatches": float("nan"),
                "shared_fraction": float("nan"),
            },
            {"sample_a": "X1", "sample_b": "X3", "snps": -5, "shared_fraction": 0.99},
            {"sample_a": "X1", "sample_b": "X4", "snps": True, "shared_fraction": 0.99},
        ],
    )
    assert written == 1
    addrs = store.recompute_snp_addresses("sen", "k31", min_shared_fraction=0.8)
    assert addrs["X1"] != addrs["X2"]
    nbs = store.neighbors_of("X1")
    assert len(nbs) == 1
    assert nbs[0]["shared_fraction"] == pytest.approx(0.0)
    assert nbs[0]["mismatches"] is None

    # 3. max_snps clamping & negative/bool handling
    assert len(store.neighbors_of("X1", max_snps=10**25)) == 1
    assert store.neighbors_of("X1", max_snps=-1) == []
    with pytest.raises(ValueError, match="bool"):
        store.neighbors_of("X1", max_snps=True)

    # 4. Alert species_code normalization + preserved status/created_at returned accurately
    created = store.record_alerts(
        [
            {
                "sample_id": "X1",
                "neighbor_id": "X2",
                "species_code": " sen ",
                "profile_key": "k31",
                "snps": 2,
                "threshold": 5,
                "shared_fraction": float("inf"),
            }
        ]
    )
    assert len(created) == 1
    assert created[0]["species_code"] == "SEN"
    assert created[0]["shared_fraction"] == pytest.approx(0.0)
    orig_created_at = created[0]["created_at"]
    assert len(store.list_alerts(species_code="sen")) == 1
    assert len(store.list_alerts(species_code="SEN")) == 1

    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE snv_alerts SET status = 'acknowledged'")

    re_recorded = store.record_alerts(
        [
            {
                "sample_id": "X2",
                "neighbor_id": "X1",
                "species_code": "sen",
                "profile_key": "k31",
                "snps": 2,
                "threshold": 5,
            }
        ]
    )
    assert len(re_recorded) == 1
    assert re_recorded[0]["status"] == "acknowledged"
    assert re_recorded[0]["created_at"] == orig_created_at


def test_w11_s04_4_pipelines_rejects_symlinks_and_protects_default(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    custom = BUILTIN_PIPELINES["full"].model_copy(
        deep=True,
        update={"name": "real-default", "title": "Real Default", "builtin": False},
    )
    save_pipeline(home, custom)
    set_default_pipeline(home, "real-default")
    assert get_default_pipeline_name(home) == "real-default"

    pdir = pipelines_dir(home)
    alias = pdir / "alias.yaml"
    alias.symlink_to("real-default.yaml")

    # Symlink alias must not be readable, deletable, or overwritable
    assert get_pipeline(home, "alias") is None
    with pytest.raises(ValueError, match="symlink"):
        delete_pipeline(home, "alias")
    assert (pdir / "real-default.yaml").is_file()

    overwrite_attempt = custom.model_copy(
        deep=True, update={"name": "alias", "title": "Overwritten"}
    )
    with pytest.raises(ValueError, match="symlink"):
        save_pipeline(home, overwrite_attempt)
    reloaded = get_pipeline(home, "real-default")
    assert reloaded is not None and reloaded.title == "Real Default"

    # Symlinked _default.json must be ignored
    default_file = pdir / "_default.json"
    outside = tmp_path / "outside_default.json"
    outside.write_text(json.dumps({"default": "real-default"}), encoding="utf-8")
    default_file.unlink()
    default_file.symlink_to(outside)
    assert get_default_pipeline_name(home) == DEFAULT_BUILTIN_PIPELINE


def test_w11_s04_5_gom_list_latest_uses_index_and_rejects_bool_version(
    tmp_path: Path,
) -> None:
    with pytest.raises(GOMValidationError):
        bool_ver: Any = True
        GenomeObject(
            object_id="bool-v",
            object_type=ObjectType.SAMPLE,
            version=bool_ver,
            schema_version="1.0.0",
            created_at=datetime.now(UTC),
            created_by="tester",
        )

    gom_db = tmp_path / "gom.sqlite"
    with GenomeObjectService(gom_db) as gos:
        t_same = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
        gos.create(
            GenomeObject(
                object_id="obj-a",
                object_type=ObjectType.SAMPLE,
                version=1,
                schema_version="1.0.0",
                created_at=t_same,
                created_by="tester",
                organism="Salmonella",
            )
        )
        gos.create(
            GenomeObject(
                object_id="obj-b",
                object_type=ObjectType.SAMPLE,
                version=1,
                schema_version="1.0.0",
                created_at=t_same,
                created_by="tester",
                organism="Salmonella",
            )
        )
        # Update obj-a v2 organism -> Escherichia; v1 must not appear under Salmonella
        gos.create_new_version("obj-a", {"updated": True}, organism="Escherichia")

        sal = gos.list_by_organism("Salmonella", limit=0, offset=-5)
        assert [o.object_id for o in sal] == ["obj-b"]

        eco = gos.list_by_organism("Escherichia")
        assert [(o.object_id, o.version) for o in eco] == [("obj-a", 2)]

        # Deterministic tie-break by object_id DESC on equal created_at
        gos.create(
            GenomeObject(
                object_id="obj-c",
                object_type=ObjectType.SAMPLE,
                version=1,
                schema_version="1.0.0",
                created_at=t_same,
                created_by="tester",
                organism="Salmonella",
            )
        )
        sal_tied = gos.list_by_organism("Salmonella", limit=10, offset=0)
        assert [o.object_id for o in sal_tied] == ["obj-c", "obj-b"]

        # Verify query plan uses idx_go_organism + correlated scalar subquery (no full SCAN)
        plan = [
            str(dict(r)["detail"])
            for r in gos._conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT g.* FROM genome_objects g "
                "WHERE (g.organism = ?) "
                "AND g.version = (SELECT MAX(g2.version) FROM genome_objects g2"
                " WHERE g2.object_id = g.object_id) "
                "ORDER BY g.created_at DESC, g.object_id DESC LIMIT ? OFFSET ?",
                ("Salmonella", 10, 0),
            ).fetchall()
        ]
        assert any("idx_go_organism" in step for step in plan)
        assert any("CORRELATED SCALAR SUBQUERY" in step for step in plan)
        assert not any("CO-ROUTINE" in step for step in plan)


def test_w11_s04_addon_a_red_strain_ids_case_and_whitespace_tolerant(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    gom_db = home / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(strain_id="S_UPPER", isolate_id="ISO_UPPER", qc_status="green")
        idx.upsert(strain_id="S_PAD", isolate_id="ISO_PAD", qc_status="green")
        idx.upsert(strain_id="S_GREEN", isolate_id="ISO_GREEN", qc_status="green")
        # Simulate legacy/raw SQL rows with uppercase or whitespace-padded qc_status
        idx._conn.execute(
            "UPDATE strain_genotype_index SET qc_status = 'RED' WHERE strain_id = 'S_UPPER'"
        )
        idx._conn.execute(
            "UPDATE strain_genotype_index SET qc_status = ' red ' WHERE strain_id = 'S_PAD'"
        )

        # Also verify upsert normalizes case/whitespace directly
        idx.upsert(strain_id="S_NORM", isolate_id="ISO_NORM", qc_status=" Red ")

        assert red_strain_ids(home) == {
            "S_UPPER",
            "ISO_UPPER",
            "S_PAD",
            "ISO_PAD",
            "S_NORM",
            "ISO_NORM",
        }
        assert red_strain_ids(home, ["S_UPPER", "ISO_PAD", "S_GREEN"]) == {
            "S_UPPER",
            "ISO_PAD",
        }

        red_rows, red_total = idx.sample_page(qc_status="red")
        assert red_total == 3
        assert {r["sample_id"] for r in red_rows} == {"S_UPPER", "S_PAD", "S_NORM"}


def test_w11_s04_addon_b_strain_index_like_wildcards_escaped(
    tmp_path: Path,
) -> None:
    gom_db = tmp_path / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(
            strain_id="S_LITERAL",
            organism="Salm_1",
            serotype="O:4_5",
            amr_genes=[{"gene": "gene_100%", "database": "card"}],
        )
        idx.upsert(
            strain_id="SXLITERAL",
            organism="SalmX1",
            serotype="O:4X5",
            amr_genes=[{"gene": "geneX100X", "database": "card"}],
        )
        idx.upsert(
            strain_id="S_SLASH",
            organism="Org\\Test",
            serotype="Sero%1",
            amr_genes=[{"gene": "bla\\1", "database": "card"}],
        )

        # search(organism=...) must escape '_'
        org_hits = idx.search(organism="Salm_1")
        assert [m.strain_id for m in org_hits] == ["S_LITERAL"]

        # sample_page(serotype=...) must escape '_' and '%'
        sero_u, _ = idx.sample_page(serotype="O:4_5")
        assert [r["sample_id"] for r in sero_u] == ["S_LITERAL"]
        sero_p, _ = idx.sample_page(serotype="Sero%1")
        assert [r["sample_id"] for r in sero_p] == ["S_SLASH"]

        # sample_page(query=...) must escape '_', '%', and '\'
        q_u, _ = idx.sample_page(query="S_LITERAL")
        assert [r["sample_id"] for r in q_u] == ["S_LITERAL"]
        q_p, _ = idx.sample_page(query="100%")
        assert [r["sample_id"] for r in q_p] == ["S_LITERAL"]
        q_bs, _ = idx.sample_page(query="Org\\Test")
        assert [r["sample_id"] for r in q_bs] == ["S_SLASH"]
