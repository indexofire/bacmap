"""Wave 13 regression tests (S01, S02, S03, S04)."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bacmap.config import DATA_DIR
from bacmap.core.analysis.assembly_qc import quast_metrics, summary_metrics
from bacmap.core.analysis.database_panels import (
    is_panel_database,
    panel_category,
    panel_databases,
)
from bacmap.core.analysis.genome_qc import (
    GenomeQcConfig,
    extract_genome_qc_from_summary,
    find_checkm2_binary,
    is_red_genome_summary,
    resolve_checkm2_db_path,
)
from bacmap.core.analysis.gspec_typing import ecoh_serotype_summary
from bacmap.core.analysis.snv_gate import (
    SnvGateConfig,
    evaluate_gside_gate,
    parse_ska_distance_tsv,
)
from bacmap.core.analysis.species_canon import (
    ECOLI,
    SALMONELLA,
    SHIGELLA,
    UNKNOWN,
    canonical_from_verdict,
    collapse_binomial,
    resolve_species_code,
)
from bacmap.core.analysis.species_modes import (
    _labels_compatible,
    extract_species_diagnostics,
    is_species_hard_conflict,
)
from bacmap.core.analysis.taxonomy_env import taxonomy_env_bin
from bacmap.core.annotation_parse import merge_annotation, parse_bakta, parse_eggnog
from bacmap.core.fastq_probe import classify, detect_directory, probe_file
from bacmap.core.pathogen_registry import (
    RegistryError,
    _load_cached,
    get_workflow_tables,
    gspec_screens_for,
    load_registry,
)
from bacmap.core.pipeline.definitions import (
    BUILTIN_PIPELINES,
    PipelineEdge,
    PipelineNode,
    apply_skip_steps,
    pipeline_preflight_stages,
    validate_pipeline,
)
from bacmap.core.pipeline.resources import (
    _gmlst_scheme_path,
    preflight_resources,
    resolve_amrfinder_db,
)
from bacmap.core.species_codes import (
    GSIDE_MARKER_LABELS,
    UNK,
    code_map,
    species_code,
    strip_bom,
    unwrap_gtdb_taxon,
)
from bacmap.core.summary_schema import SummaryView
from bacmap.core.tool_selection import (
    SelectionError,
    ToolSelection,
    load_selection_data,
)
from bacmap.core.tool_selection_validate import (
    GmlstScheme,
    parse_catalog,
    parse_gmlst_schemes,
)
from bacmap.core.utils import load_screen_hits, parse_mlst
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.store import catalog, pipelines, sample_summary, strain_index
from bacmap.store import datasets as datasets_mod
from bacmap.store.catalog import (
    IdentityConflictError,
    library_identity,
    owner_for_isolate,
)
from bacmap.store.datasets import DatasetRegistry
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    GOMImmutableError,
    GOMValidationError,
    ObjectType,
)
from bacmap.store.isolates import IsolateService
from bacmap.store.migrations import Migration, migrate
from bacmap.store.schema import ensure_data_schema
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.wetlab_targets import target_owner

# ==========================================================================
# Slice S01
# ==========================================================================

def _s01_write_yaml(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# W13-S01-1: species_modes GTDB compatibility + snv_gate splits/sp<digits>/BOM
# ---------------------------------------------------------------------------


def test_w13_s01_1_species_modes_gtdb_synonym_and_multiletter_split_compatibility() -> None:
    compatible_pairs = (
        ("DEC", "s__Escherichia coli"),
        ("DEC", "d__Bacteria;p__Pseudomonadota;g__Escherichia;s__Escherichia coli"),
        ("Mycoplasmoides_pneumoniae", "s__Mycoplasma pneumoniae"),
        ("SEN", "s__Salmonella enterica"),
        ("ECO", "s__Escherichia coli"),
        ("KPN", "s__Klebsiella pneumoniae"),
        ("Clostridium_botulinum", "s__Clostridium_AQ botulinum"),
        ("Bacillus_anthracis", "s__Bacillus_AB anthracis"),
        ("Pseudomonas_aeruginosa", "s__Pseudomonas_AE aeruginosa"),
    )
    for a, b in compatible_pairs:
        assert _labels_compatible(a, b) is True, f"{a!r} vs {b!r} must be compatible"
        assert _labels_compatible(b, a) is True, f"{b!r} vs {a!r} must be compatible"

    # Distinct species in same genus remain incompatible even with GTDB splits
    assert _labels_compatible("Clostridium_perfringens", "s__Clostridium_AQ botulinum") is False
    assert _labels_compatible("Bacillus_cereus", "s__Bacillus_AB anthracis") is False

    ecoli_payload: dict[str, Any] = {
        "species": "Escherichia coli",
        "confidence": "high",
        "gside_raw": {
            "verdict": {"species": "Escherichia coli", "basis": ["marker", "sourmash"]},
            "methods": {
                "marker": {"species": "DEC", "confidence": "high"},
                "sourmash": {"species": "s__Escherichia coli", "confidence": "high"},
            },
        },
    }
    diag = extract_species_diagnostics(ecoli_payload)
    assert diag.conflict_level == "none"
    assert is_species_hard_conflict(ecoli_payload) is False
    ok, code, _, reasons = evaluate_gside_gate(ecoli_payload)
    assert ok is True
    assert code == "ECO"
    assert reasons == []


def test_w13_s01_1_snv_gate_multiletter_splits_sp_digits_bom_and_yaml_nulls() -> None:
    ok_cbo, code_cbo, sp_cbo, reasons_cbo = evaluate_gside_gate(
        {"species": "s__Clostridium_AQ botulinum"}
    )
    assert ok_cbo is True
    assert code_cbo == "CBO"
    assert sp_cbo == "Clostridium botulinum"
    assert reasons_cbo == []

    ok_ban, code_ban, sp_ban, _ = evaluate_gside_gate({"species": "s__Bacillus_AB anthracis"})
    assert ok_ban is True
    assert code_ban == "BAN"
    assert sp_ban == "Bacillus anthracis"

    ok_sen, code_sen, sp_sen, _ = evaluate_gside_gate({"species": "s__Salmonella enterica_AB"})
    assert ok_sen is True
    assert code_sen == "SEN"
    assert sp_sen == "Salmonella enterica"

    # Unnamed GTDB sp<digits> candidate species must be rejected (never collide into SSP/ESP)
    for sp_cand in (
        "s__Salmonella sp000123455",
        "s__Staphylococcus sp000999999",
        "s__Escherichia sp005843885",
        "Klebsiella sp900537995",
    ):
        ok, code, _, reasons = evaluate_gside_gate({"species": sp_cand})
        assert ok is False, f"{sp_cand!r} must be rejected"
        assert code == ""
        assert any("gside_genus_only" in r for r in reasons)

    # UTF-8 BOM on first header column in reordered SKA distance TSV must still parse
    bom_tsv = "\ufeffDistance\tSample1\tSample2\tMismatches\n3\tS1\tS2\t0.01\n"
    rows = parse_ska_distance_tsv(bom_tsv)
    assert len(rows) == 1
    assert rows[0]["sample_a"] == "S1"
    assert rows[0]["sample_b"] == "S2"
    assert rows[0]["snps"] == 3
    assert rows[0]["shared_fraction"] == pytest.approx(0.99)

    # YAML null fields in snv config fall back to defaults cleanly
    cfg = SnvGateConfig.from_workflow_config(
        {"snv": {"alert_thresholds": None, "kmer_size": None, "enabled": None}}
    )
    assert cfg.enabled is True
    assert cfg.kmer_size == 31
    assert cfg.alert_thresholds["SEN"] == 5


# ---------------------------------------------------------------------------
# W13-S01-2: species_codes / pathogen_registry / species_canon GTDB & BOM
# ---------------------------------------------------------------------------


def test_w13_s01_2_species_codes_gtdb_bom_sentinels_and_collision_guard() -> None:
    assert strip_bom(" \ufeffSalmonella ") == "Salmonella"
    assert unwrap_gtdb_taxon("s__Clostridium_AQ botulinum") == (
        "Clostridium botulinum",
        "s",
        True,
    )
    assert unwrap_gtdb_taxon("d__Bacteria;p__Pseudomonadota;g__Salmonella;s__") == (
        None,
        "s",
        True,
    )

    assert species_code("s__Enterococcus faecalis") == "EFA"
    assert species_code("s__Escherichia coli") == "ECO"
    assert species_code("s__Bacillus_A anthracis") == "BAN"
    assert species_code("s__Clostridium_AQ botulinum") == "CBO"
    assert (
        species_code("d__Bacteria;p__Pseudomonadota;g__Salmonella;s__Salmonella enterica")
        == "SEN"
    )
    assert species_code("g__Salmonella") == "SAL"
    assert species_code("g__Bacillus_A") == "BAC"

    for bad in (
        "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__",
        "d__Bacteria",
        "s__",
        "QC_BLOCKED",
        "ambiguous",
        "mixed",
        "contaminated",
        "failed",
        "error",
        "conflict",
        "not-Salmonella",
        "\ufeffnot_Salmonella",
        "\ufeffpending_gside",
        "\ufeffunclassified",
    ):
        assert species_code(bad) == UNK, f"{bad!r} must map to UNK"

    assert species_code("\ufeffEnterococcus_faecium") == "EFM"
    assert species_code("\ufeffShigella_boydii") == "SBY"
    assert species_code("\ufeffCorynebacterium_diphtheriae") == "CDP"
    assert species_code("\ufeffDEC") == "ECO"

    # Existing invariants preserved: Corynebacterium_diphtheriae_XX collision guard & 40 labels
    with pytest.raises(ValueError, match="collision"):
        code_map(["Clostridioides_difficile", "Corynebacterium_diphtheriae_XX"])
    assert len(code_map(list(GSIDE_MARKER_LABELS))) == 38


def test_w13_s01_2_registry_and_species_canon_gtdb_and_bom() -> None:
    reg = load_registry()
    assert reg.resolve("s__Salmonella enterica") == "SEN"
    assert reg.resolve("s__Escherichia coli") == "ECO"
    assert reg.resolve("s__Bacillus_A anthracis") == "BAN"
    assert reg.resolve("s__Clostridium_AQ botulinum") == "CBO"
    assert (
        reg.resolve("d__Bacteria;p__Pseudomonadota;g__Salmonella;s__Salmonella enterica")
        == "SEN"
    )
    assert reg.resolve("d__Bacteria;p__Pseudomonadota;g__Salmonella;s__") is None
    assert reg.resolve("\ufeff沙门菌") == "SAL"
    assert reg.resolve("\ufeffSalmonella") == "SAL"
    assert reg.resolve("not Salmonella") is None
    assert reg.resolve("not-Salmonella") is None
    assert gspec_screens_for("s__Salmonella enterica") == ["sen_sero"]
    assert gspec_screens_for("s__Escherichia coli") == ["eco_dec", "ecoh"]

    assert canonical_from_verdict("s__Salmonella enterica") == SALMONELLA
    assert canonical_from_verdict("s__Escherichia coli") == ECOLI
    assert canonical_from_verdict("s__Bacillus_A anthracis") == "Bacillus anthracis"
    assert canonical_from_verdict("s__Clostridium_AQ botulinum") == "Clostridium botulinum"
    assert (
        canonical_from_verdict(
            "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__Salmonella enterica"
        )
        == SALMONELLA
    )
    assert canonical_from_verdict("d__Bacteria;p__Pseudomonadota;g__Salmonella;s__") == UNKNOWN
    assert resolve_species_code("s__Escherichia coli") == "ECO"
    assert resolve_species_code("\ufeffKlebsiella_pneumoniae") == "KPN"
    assert canonical_from_verdict("\ufeffSalmonella") == SALMONELLA
    assert canonical_from_verdict("\ufeffnot_Salmonella", "positive") == SHIGELLA
    assert canonical_from_verdict("\ufeffnot_Salmonella", "negative") == ECOLI
    assert collapse_binomial("\ufeffnot_Salmonella") == "not_Salmonella"
    assert collapse_binomial("s__Salmonella enterica") == SALMONELLA


# ---------------------------------------------------------------------------
# W13-S01-3: genome_qc RED-gate integrity across cached vs step verdicts
# ---------------------------------------------------------------------------


def test_w13_s01_3_genome_qc_no_red_bypass_and_fs_error_guards(tmp_path: Path) -> None:
    # 1) Cached unchecked genome_qc must NOT shadow RED step metrics (cfg=None or explicit)
    s_unchecked: dict[str, Any] = {
        "genome_qc": {"status": "unchecked", "label": "未检测", "tool_status": "skipped_tool"},
        "steps": {
            "checkm2": {"status": "skipped_tool"},
            "taxonomy_validation": {
                "status": "ok",
                "checkm2": {"completeness": 65.0, "contamination": 35.0},
            },
        },
    }
    v_u_none = extract_genome_qc_from_summary(s_unchecked)
    v_u_cfg = extract_genome_qc_from_summary(s_unchecked, GenomeQcConfig())
    assert v_u_none is not None and v_u_none.status == "red"
    assert v_u_cfg is not None and v_u_cfg.status == "red"
    assert is_red_genome_summary(s_unchecked) is True
    assert is_red_genome_summary(s_unchecked, GenomeQcConfig()) is True

    # 2) Cached metric-less failed yellow must NOT shadow RED step metrics
    s_failed: dict[str, Any] = {
        "genome_qc": {"status": "yellow", "label": "存在风险", "tool_status": "failed"},
        "steps": {
            "checkm2": {"status": "failed", "reason": "timeout"},
            "snv": {"checkm2": {"completeness": 70.0, "contamination": 28.0}},
        },
    }
    v_f_none = extract_genome_qc_from_summary(s_failed)
    assert v_f_none is not None and v_f_none.status == "red"
    assert is_red_genome_summary(s_failed) is True

    # 3) Explicit cfg must NOT drop cached RED skipped_gate verdict when steps.checkm2=skipped_tool
    s_skip_gate: dict[str, Any] = {
        "genome_qc": {
            "status": "red",
            "label": "质控未通过",
            "tool_status": "skipped_gate",
            "reasons": ["FASTA missing"],
        },
        "steps": {"checkm2": {"status": "skipped_tool"}},
    }
    v_sg_cfg = extract_genome_qc_from_summary(s_skip_gate, GenomeQcConfig())
    assert v_sg_cfg is not None and v_sg_cfg.status == "red"
    assert is_red_genome_summary(s_skip_gate, GenomeQcConfig()) is True

    # 4) Cached unchecked summary.genome_qc must NOT shadow steps.genome_qc=red
    s_steps_red: dict[str, Any] = {
        "genome_qc": {"status": "unchecked"},
        "steps": {"genome_qc": {"status": "red", "tool_status": "skipped_gate"}},
    }
    assert is_red_genome_summary(s_steps_red) is True
    assert is_red_genome_summary(s_steps_red, GenomeQcConfig()) is True

    # 5) Explicit cfg.enabled=False still disables QC cleanly
    v_dis = extract_genome_qc_from_summary(s_skip_gate, GenomeQcConfig(enabled=False))
    assert v_dis is not None and v_dis.status == "unchecked" and v_dis.tool_status == "disabled"

    # 6) Unreadable filesystem paths degrade to None instead of raising PermissionError/ValueError
    locked = tmp_path / "locked_qc"
    sub = locked / "db.dmnd"
    locked.mkdir()
    sub.write_bytes(b"dmnd")
    locked.chmod(0)
    try:
        assert resolve_checkm2_db_path(str(sub)) is None
        assert resolve_checkm2_db_path("bad\x00path") is None
        assert find_checkm2_binary({"BACMAP_CHECKM2_BIN": str(sub), "PATH": ""}) is None
    finally:
        locked.chmod(stat.S_IRWXU)


# ---------------------------------------------------------------------------
# W13-S01-4: pathogen_registry snp_groups.ref confinement, env, & cache key
# ---------------------------------------------------------------------------


def test_w13_s01_4_pathogen_registry_confinement_env_and_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Path traversal, absolute paths, and NUL bytes in snp_groups.ref are rejected
    for bad_ref in ("../../../etc/passwd", "/etc/passwd", "data//etc/passwd", "ref\x00.fa"):
        p = _s01_write_yaml(
            tmp_path / "evil_ref.yaml",
            "pathogens:\n"
            "  SAL:\n"
            "    display_name: S\n"
            "    gside_labels: [Salmonella]\n"
            "    snp_group: sal\n"
            "snp_groups:\n"
            "  sal:\n"
            f"    ref: {json.dumps(bad_ref)}\n"
            "    organism: Salmonella\n",
        )
        with pytest.raises(RegistryError):
            load_registry(p)

    # Symlink escaping DATA_DIR is also rejected
    fake_data = tmp_path / "fake_data"
    fake_data.mkdir()
    outside = tmp_path / "outside.fasta"
    outside.write_text(">c1\nACGT\n", encoding="utf-8")
    escape_link = fake_data / "escape.fasta"
    escape_link.symlink_to(outside)
    import bacmap.core.pathogen_registry as pr_mod

    monkeypatch.setattr(pr_mod, "DATA_DIR", fake_data)
    p_sym = _s01_write_yaml(
        tmp_path / "sym_ref.yaml",
        "pathogens:\n"
        "  SAL:\n"
        "    display_name: S\n"
        "    gside_labels: [Salmonella]\n"
        "    snp_group: sal\n"
        "snp_groups:\n"
        "  sal:\n"
        "    ref: data/escape.fasta\n"
        "    organism: Salmonella\n",
    )
    with pytest.raises(RegistryError, match="escapes data directory"):
        load_registry(p_sym)
    monkeypatch.setattr(pr_mod, "DATA_DIR", DATA_DIR)

    # 2) Whitespace-only BACMAP_PATHOGEN_REGISTRY falls back cleanly to packaged registry
    monkeypatch.setenv("BACMAP_PATHOGEN_REGISTRY", "   ")
    assert "SAL" in load_registry().pathogens

    # 3) Atomic replacement preserving mtime and byte length invalidates cache via inode/ctime
    src1 = _s01_write_yaml(
        tmp_path / "v1.yaml",
        "pathogens:\n  SAL:\n    display_name: v1_same_len\n    gside_labels: [Salmonella]\n",
    )
    src2 = _s01_write_yaml(
        tmp_path / "v2.yaml",
        "pathogens:\n  SAL:\n    display_name: v2_same_len\n    gside_labels: [Salmonella]\n",
    )
    fixed_ns = 1_700_000_000_000_000_000
    os.utime(src1, ns=(fixed_ns, fixed_ns))
    os.utime(src2, ns=(fixed_ns, fixed_ns))
    active = tmp_path / "active.yaml"
    shutil.copy2(src1, active)
    monkeypatch.setenv("BACMAP_PATHOGEN_REGISTRY", str(active))
    _load_cached.cache_clear()
    assert load_registry().pathogens["SAL"].display_name == "v1_same_len"

    staged = tmp_path / "staged.yaml"
    shutil.copy2(src2, staged)
    os.replace(staged, active)
    reloaded = load_registry()
    assert reloaded.pathogens["SAL"].display_name == "v2_same_len"
    assert get_workflow_tables().signature == reloaded.signature()


# ---------------------------------------------------------------------------
# W13-S01-5: tool_selection(_validate), database_panels, & taxonomy_env
# ---------------------------------------------------------------------------


def test_w13_s01_5_catalog_parsing_determinism_selection_panels_and_taxonomy_env(
    tmp_path: Path,
) -> None:
    # 1) parse_catalog handles JSON null optional fields and rejects invalid payloads/records
    cat = parse_catalog(
        {
            "providers": [
                {
                    "name": "vfdb",
                    "description": None,
                    "vendor": None,
                    "dbtype": None,
                    "license": None,
                    "source": None,
                    "typing": None,
                    "installed": None,
                    "indexed": None,
                    "records": -5,
                }
            ]
        }
    )
    assert cat["vfdb"].description == ""
    assert cat["vfdb"].license == ""
    assert cat["vfdb"].installed is False
    assert cat["vfdb"].records is None

    bad_payload: Any = []
    with pytest.raises(SelectionError, match="payload must be an object"):
        parse_catalog(bad_payload)
    with pytest.raises(SelectionError, match="without a name"):
        parse_catalog({"providers": [{"name": True}]})

    # 2) parse_gmlst_schemes handles string "false", negative n_loci, and non-mapping payloads
    schemes = parse_gmlst_schemes(
        {"data": [{"scheme_name": "s1", "downloaded": "false", "n_loci": -3}]}
    )
    assert schemes["s1"].downloaded is False
    assert schemes["s1"].n_loci is None
    assert parse_gmlst_schemes({"data": [{"scheme_name": "s2", "downloaded": "true"}]})[
        "s2"
    ].downloaded is True
    with pytest.raises(SelectionError, match="payload must be an object"):
        parse_gmlst_schemes(bad_payload)
    with pytest.raises(SelectionError, match="without a scheme name"):
        parse_gmlst_schemes({"data": [{"scheme_name": True}]})

    # 3) _gmlst_options(catalog=None) order is deterministic across PYTHONHASHSEED
    snippet = (
        "from bacmap.core.tool_selection import GmlstPlan; "
        "from bacmap.core.tool_selection_validate import _gmlst_options; "
        "opts = _gmlst_options(None, "
        "defaults=GmlstPlan(schemes={'mlst': 's_a', 'cgmlst': 's_b', 'wgmlst': 's_c'}), "
        "effective=GmlstPlan()); "
        "print([o.name for o in opts])"
    )
    orders = set()
    for seed in ("1", "2", "3", "4", "5"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        orders.add(proc.stdout.strip())
    assert orders == {"['s_a', 's_b', 's_c']"}

    # 4) ToolSelection rejects duplicate normalized keys & accepts empty YAML null sections
    with pytest.raises(SelectionError, match="duplicate species key"):
        load_selection_data({"species": {"vpa": ["vpa_ok"], "VPA": ["vpa_pai"]}})
    with pytest.raises(SelectionError, match="duplicate sample key"):
        load_selection_data({"samples": {"S1": ["vpa_ok"], " S1 ": ["vpa_pai"]}})

    empty_sections = load_selection_data(
        {
            "schema": "bacmap.tool_selection/1",
            "defaults": None,
            "panels": None,
            "species": None,
            "samples": None,
            "meta": None,
        }
    )
    assert empty_sections == ToolSelection()

    # 5) database_panels handles None group values, strips whitespace, and drops empty entries
    assert panel_databases({"virulence": None, "amr": [" card ", "", "card"]}) == ["card"]
    assert panel_category(" vfdb ") == "virulence"
    assert is_panel_database(" card ") is True
    assert panel_category("   ") is None

    # 6) taxonomy_env_bin catches PermissionError on unreadable BACMAP_TAXONOMY_BIN parent
    locked = tmp_path / "locked_tax"
    sub = locked / "bin"
    sub.mkdir(parents=True)
    locked.chmod(0)
    try:
        assert taxonomy_env_bin({"BACMAP_TAXONOMY_BIN": str(sub)}) is None
    finally:
        locked.chmod(stat.S_IRWXU)

# ==========================================================================
# Slice S02
# ==========================================================================

_S02_SAMPLES_HEADER = (
    "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
)


def _s02_make_home(root: Path, sample_rows: str, config_yaml: str) -> Path:
    home = root / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "samples.tsv").write_text(_S02_SAMPLES_HEADER + sample_rows, encoding="utf-8")
    (cfg / "config.yaml").write_text(config_yaml, encoding="utf-8")
    return home


def _s02_make_fastq(path: Path, lengths: list[int], *, header_prefix: str = "@read") -> None:
    lines: list[str] = []
    for idx, length in enumerate(lengths):
        lines.append(f"{header_prefix}{idx}")
        lines.append("A" * length)
        lines.append("+")
        lines.append("I" * length)
    text = "\n".join(lines) + "\n"
    if path.suffix.lower() == ".gz":
        path.write_bytes(gzip.compress(text.encode("utf-8")))
    else:
        path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# W13-S02-1: core/pipeline/resources.py & core/pipeline/definitions.py
# ---------------------------------------------------------------------------


def test_w13_s02_1_reanalyze_leaf_stage_skips_taxonomy_and_gtdbtk_preflight(
    tmp_path: Path,
) -> None:
    home = _s02_make_home(
        tmp_path,
        "CPE1\tCPE\t\t\t\t/data/cpe.fna\tCPE1\tunknown\t\t\n",
        (
            "taxonomy_validation: true\n"
            "species_mode: gtdbtk\n"
            "species_escalation: true\n"
            "tools:\n  annotation:\n    enabled: false\n"
        ),
    )
    gmlst = home / "gmlst"
    for scheme in ("cperfringens_1", "cperfringens_2"):
        target = gmlst / "pubmlst" / scheme
        target.mkdir(parents=True)
        (target / ".meta.json").write_text("{}", encoding="utf-8")

    env = {
        "GMLST_CACHE_DIR": str(gmlst),
        "GSPEC_DATADIR": str(home / "no-gspec"),
        "PATH": "",
        "CHECKM2_DB": "",
        "CHECKM2DB": "",
        "GTDBTK_DATA_PATH": "",
        "GTDBDB": "",
        "BACMAP_TAXONOMY_BIN": str(home / "no-tax-bin"),
    }

    # Leaf stage {"mlst"} must not demand CheckM2/GTDB-Tk DBs from config.yaml
    leaf_report = preflight_resources(
        home, ["CPE1"], annotation=False, stages={"mlst"}, env=env
    )
    assert leaf_report.ok is True
    checked_names = {item.name for item in leaf_report.checked}
    assert "checkm2_db" not in checked_names
    assert "gtdbtk_data" not in checked_names
    assert "species_ncbi_metadata" not in checked_names

    # Full analyze stages (including species / taxonomy_validate) still check them
    full_stages = pipeline_preflight_stages(
        {"input_samples", "assembly", "species", "taxonomy_validate", "mlst", "report"}
    )
    assert {"species", "taxonomy_validate", "mlst"} <= full_stages
    full_report = preflight_resources(
        home, ["CPE1"], annotation=False, stages=full_stages, env=env
    )
    assert full_report.ok is False
    missing_names = {item.name for item in full_report.missing}
    assert {"checkm2_db", "gtdbtk_data", "species_ncbi_metadata"} <= missing_names


def test_w13_s02_1_stage_filtered_decisions_and_dec_shigella_stage(
    tmp_path: Path,
) -> None:
    home = _s02_make_home(
        tmp_path,
        "CJE1\tCJE\t\t\t\t/data/cje.fna\tCJE1\tunknown\t\t\n"
        "ECO1\tECO\t\t\t\t/data/eco.fna\tECO1\tunknown\t\t\n",
        "tools:\n  annotation:\n    enabled: false\n",
    )
    catalog = {
        "campylobacter_10": GmlstScheme(
            name="campylobacter_10",
            organism="Campylobacter jejuni/coli",
            scheme_type="mlst",
            n_loci=7,
            provider="pubmlst",
            display_name="campylobacter_10",
        ),
        "campylobacter_11": GmlstScheme(
            name="campylobacter_11",
            organism="Campylobacter jejuni/coli",
            scheme_type="cgmlst",
            n_loci=1343,
            provider="pubmlst",
            display_name="campylobacter_11",
        ),
    }
    selection = ToolSelection.model_validate(
        {
            "schema": "bacmap.tool_selection/1",
            "species": {
                "CJE": {
                    "gmlst": {
                        "mode": "replace",
                        "modes": ["cgmlst"],
                        "schemes": {"cgmlst": "campylobacter_11"},
                    }
                }
            },
        }
    )

    rep_mlst = preflight_resources(
        home,
        ["CJE1"],
        annotation=False,
        config={},
        stages={"mlst"},
        selection=selection,
        env={"GMLST_CACHE_DIR": str(home / "gmlst"), "GSPEC_DATADIR": str(home / "gspec")},
        gmlst_catalog=catalog,
    )
    decision_names = [d.name for d in rep_mlst.decisions]
    assert decision_names == ["gmlst:campylobacter_10"]

    # dec_shigella stage without gspec_typing still checks eco_dec for E. coli
    dec_stages = pipeline_preflight_stages(
        {"input_samples", "assembly", "species", "dec_shigella", "report"}
    )
    assert "dec_shigella" in dec_stages
    rep_dec = preflight_resources(
        home,
        ["ECO1"],
        annotation=False,
        config={},
        stages=dec_stages,
        env={"GMLST_CACHE_DIR": str(home / "gmlst"), "GSPEC_DATADIR": str(home / "gspec")},
    )
    assert rep_dec.ok is False
    assert "gspec:eco_dec" in {item.name for item in rep_dec.missing}


def test_w13_s02_1_gmlst_path_confinement_and_unreadable_dirs(tmp_path: Path) -> None:
    cache_root = tmp_path / "cache"
    (cache_root / "pubmlst").mkdir(parents=True)
    escaped = tmp_path / "outside_scheme"
    escaped.mkdir(parents=True)
    (escaped / ".meta.json").write_text("{}", encoding="utf-8")

    assert _gmlst_scheme_path("../../outside_scheme", [cache_root]) is None
    assert _gmlst_scheme_path("../outside_scheme", [cache_root]) is None
    assert _gmlst_scheme_path("a/b", [cache_root]) is None
    assert _gmlst_scheme_path("..", [cache_root]) is None

    unreadable = tmp_path / "locked"
    unreadable.mkdir(parents=True)
    os.chmod(unreadable, 0o000)
    try:
        assert _gmlst_scheme_path("senterica_1", [unreadable]) is None
        assert resolve_amrfinder_db(unreadable) is None
    finally:
        os.chmod(unreadable, stat.S_IRWXU)


def test_w13_s02_1_apply_skip_steps_preserves_taxonomy_validate_snv_ska() -> None:
    pdef = BUILTIN_PIPELINES["qc-assembly-only"].model_copy(
        deep=True, update={"name": "tax-to-snv", "builtin": False}
    )
    pdef.nodes = [n for n in pdef.nodes if n.module != "checkm2_qc"]
    pdef.edges = [
        e for e in pdef.edges if e.source != "checkm2_qc" and e.target != "checkm2_qc"
    ]
    pdef.nodes.extend(
        [
            PipelineNode(id="taxonomy_validate", module="taxonomy_validate"),
            PipelineNode(id="snv_ska", module="snv_ska"),
            PipelineNode(id="annotation", module="annotation"),
        ]
    )
    pdef.edges.extend(
        [
            PipelineEdge(
                source="assembly",
                source_port="contigs",
                target="taxonomy_validate",
                target_port="contigs",
            ),
            PipelineEdge(
                source="assembly",
                source_port="contigs",
                target="snv_ska",
                target_port="contigs",
            ),
            PipelineEdge(
                source="species",
                source_port="species_id",
                target="snv_ska",
                target_port="species_id",
            ),
            PipelineEdge(
                source="taxonomy_validate",
                source_port="checkm2",
                target="snv_ska",
                target_port="checkm2",
            ),
            PipelineEdge(
                source="assembly",
                source_port="contigs",
                target="annotation",
                target_port="contigs",
            ),
            PipelineEdge(
                source="snv_ska",
                source_port="snv_skf",
                target="report",
                target_port="artifacts",
            ),
            PipelineEdge(
                source="annotation",
                source_port="annotation",
                target="report",
                target_port="artifacts",
            ),
        ]
    )
    val = validate_pipeline(pdef)
    assert val.valid is True, val.errors
    assert "snv_ska" in val.enabled_modules

    # Skipping unrelated annotation must preserve snv_ska backed by taxonomy_validate
    after_ann = apply_skip_steps(val.enabled_modules, ["annotation"])
    assert "snv_ska" in after_ann
    assert "annotation" not in after_ann

    # Skipping taxonomy_validate (the only checkm2 source) cascades off snv_ska
    after_tax = apply_skip_steps(val.enabled_modules, ["taxonomy_validate"])
    assert "snv_ska" not in after_tax

    # Explicit skip of checkm2_qc still cascades off snv_ska even if taxonomy_validate exists
    after_explicit = apply_skip_steps(
        {
            "input_samples",
            "assembly",
            "species",
            "checkm2_qc",
            "taxonomy_validate",
            "snv_ska",
            "report",
        },
        ["checkm2_qc"],
    )
    assert "snv_ska" not in after_explicit


# ---------------------------------------------------------------------------
# W13-S02-2: deterministic_verifier.py, gspec_typing.py, utils.py
# ---------------------------------------------------------------------------


def test_w13_s02_2_undetermined_serotype_rejected_by_ecoh_and_verifier() -> None:
    ecoh = ecoh_serotype_summary({"status": None, "schemes": {"oh_serotype": "Undetermined"}})
    assert ecoh is not None
    assert ecoh["serotype"] == "N/A"
    assert ecoh["status"] == "unavailable"

    ecoh_unid = ecoh_serotype_summary(
        {"status": "ran", "schemes": {"oh_serotype": "Unidentified", "o_type": "-", "h_type": ""}}
    )
    assert ecoh_unid is not None
    assert ecoh_unid["serotype"] == "N/A"

    verifier = DeterministicVerifier()
    assert verifier.verify_serotype("Undetermined", "").passed is False
    summary = {
        "steps": {
            "species": {"species": "Salmonella enterica"},
            "mlst": {
                "st": "11",
                "scheme": "senterica_1",
                "alleles": {
                    "aroc": "1",
                    "dnan": "2",
                    "hemd": "3",
                    "hisd": "4",
                    "pure": "5",
                    "suca": "6",
                    "thra": "7",
                },
            },
            "serotype": {"value": "Undetermined"},
            "amr": {"databases": {"card": [{"GENE": "tet(A)"}]}},
        }
    }
    res = verifier.verify_all(summary)
    sero_chk = next(c for c in res.checks if c.name == "serotype")
    assert sero_chk.passed is False
    assert res.passed is False


def test_w13_s02_2_mlst_trailing_empty_allele_and_missing_loci_fail_verifier() -> None:
    tsv = (
        "FILE\tSCHEME\tST\tadk\tfumC\tgyrB\ticd\tmdh\tpurA\trecA\n"
        "S1.fa\tecoli_1\t11\t1\t2\t3\t4\t5\t6\t\n"
    )
    parsed = parse_mlst(tsv)
    assert "reca" in parsed["alleles"]
    assert parsed["alleles"]["reca"] == ""

    verifier = DeterministicVerifier()
    res_tsv = verifier.verify_all(
        {
            "steps": {
                "species": {"species": "Escherichia coli"},
                "mlst": tsv,
                "serotype": {"value": "O157:H7"},
                "amr": {"databases": {"card": [{"GENE": "tet(A)"}]}},
            }
        }
    )
    mlst_tsv = next(c for c in res_tsv.checks if c.name == "mlst")
    assert mlst_tsv.passed is False
    assert "reca" in mlst_tsv.details.get("missing_loci", [])

    res_norm = verifier.verify_all(
        {
            "steps": {
                "species": {"species": "Escherichia coli"},
                "mlst": {
                    "st": "11",
                    "scheme": "ecoli_1",
                    "alleles": {"adk": "1", "fumc": "2"},
                    "missing_loci": ["gyrb", "reca"],
                    "call_types": {
                        "adk": "exact",
                        "fumc": "exact",
                        "gyrb": "missing",
                        "reca": "missing",
                    },
                },
                "serotype": {"value": "O157:H7"},
                "amr": {"databases": {"card": [{"GENE": "tet(A)"}]}},
            }
        }
    )
    mlst_norm = next(c for c in res_norm.checks if c.name == "mlst")
    assert mlst_norm.passed is False
    assert set(mlst_norm.details.get("missing_loci", [])) >= {"gyrb", "reca"}


def test_w13_s02_2_load_screen_hits_blocks_kind_traversal(tmp_path: Path) -> None:
    sample_dir = tmp_path / "run" / "S1"
    (sample_dir / "gspec" / "panels").mkdir(parents=True)
    secret_json = tmp_path / "secret.json"
    secret_json.write_text(
        json.dumps(
            {
                "schema": "gspec.report/1",
                "files": [{"file": "x.fa", "hits": [{"gene": "SECRET_GENE"}]}],
            }
        ),
        encoding="utf-8",
    )

    for bad_kind in ("../../../../secret", "../secret", "a/b", r"a\b", "", ".."):
        with pytest.raises(ValueError, match="invalid screen hit database kind"):
            load_screen_hits(sample_dir, bad_kind)

    # Symlink escaping sample_dir must also be rejected
    evil_link = sample_dir / "gspec" / "panels" / "card.json"
    evil_link.symlink_to(secret_json)
    with pytest.raises(ValueError, match="escapes sample_dir"):
        load_screen_hits(sample_dir, "card")


# ---------------------------------------------------------------------------
# W13-S02-3: core/fastq_probe.py
# ---------------------------------------------------------------------------


def test_w13_s02_3_fastq_probe_rejects_malformed_shifted_fasta_and_truncated(
    tmp_path: Path,
) -> None:
    # Leading blank line in 15kb ONT FASTQ must not misclassify as illumina
    ont_shifted = tmp_path / "ont_leading_blank.fastq"
    rec = (
        "@12345678-1234-4123-8123-000000000001 runid=abc ch=12 start_time=2026-01-01T00:00:00Z\n"
        + ("A" * 15000)
        + "\n+\n"
        + ("I" * 15000)
        + "\n"
    )
    ont_shifted.write_text("\n" + rec * 60, encoding="utf-8")
    with pytest.raises(ValueError, match="malformed FASTQ"):
        probe_file(ont_shifted)

    # FASTA file named .fastq must be rejected, not classified as illumina
    fasta_as_fq = tmp_path / "contigs.fastq"
    fasta_as_fq.write_text(
        "".join(f">contig_{i}\n{'ACGT' * 40}\n" for i in range(120)),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="malformed FASTQ"):
        probe_file(fasta_as_fq)

    # Truncated 2-line FASTQ record must be rejected
    trunc = tmp_path / "trunc.fastq"
    trunc.write_text("@r1\nACGTACGT\n", encoding="utf-8")
    with pytest.raises(ValueError, match="truncated FASTQ"):
        probe_file(trunc)

    # Mismatched seq/qual lengths must be rejected
    bad_qual = tmp_path / "bad_qual.fastq"
    bad_qual.write_text("@r1\nACGTACGT\n+\nIIII\n", encoding="utf-8")
    with pytest.raises(ValueError, match="length mismatch"):
        probe_file(bad_qual)

    # detect_directory skips corrupt files and classifies valid ONT file cleanly
    mix_dir = tmp_path / "mixed"
    mix_dir.mkdir()
    (mix_dir / "bad.fastq").write_text(fasta_as_fq.read_text(encoding="utf-8"), encoding="utf-8")
    _s02_make_fastq(
        mix_dir / "good_ont.fastq.gz",
        [2000, 3500, 5000, 8000, 12000] * 15,
        header_prefix="@12345678-1234-4123-8123-0000000000",
    )
    res = detect_directory(mix_dir)
    assert res["platform"] == "nanopore"
    assert res["n_files"] == 1


def test_w13_s02_3_detect_directory_validates_sample_reads_upfront(tmp_path: Path) -> None:
    _s02_make_fastq(tmp_path / "ok.fastq", [150] * 60)
    assert classify(probe_file(tmp_path / "ok.fastq")) == "illumina"

    for bad_limit in (0, -5, True, False):
        with pytest.raises(ValueError, match="sample_reads must be a positive integer"):
            detect_directory(tmp_path, sample_reads=bad_limit)


# ---------------------------------------------------------------------------
# W13-S02-4: core/annotation_parse.py
# ---------------------------------------------------------------------------


def test_w13_s02_4_annotation_parse_inf_bool_negative_and_placeholders() -> None:
    inf_parsed = parse_bakta(
        {"stats": {"cds": float("inf"), "rrna": float("-inf")}, "features": []}
    )
    assert inf_parsed["total_cds"] == 0
    assert inf_parsed["stats"]["rrna"] == 0

    bool_parsed = parse_bakta(
        {
            "stats": {"cds": True, "rrna": True, "trna": False, "coding_density": 150.0},
            "features": [],
        }
    )
    assert bool_parsed["total_cds"] == 0
    assert bool_parsed["stats"]["rrna"] == 0
    assert bool_parsed["stats"]["coding_density"] is None

    neg_merged = merge_annotation(
        {
            "stats": {"cds": -10},
            "features": [{"type": "cds", "gene": "gyrA", "locus": "L1", "product": "DNA gyrase"}],
        },
        [],
        sample="S1",
    )
    assert neg_merged["summary"]["total_CDS"] == 1
    assert neg_merged["summary"]["annotation_rate"] == 1.0

    # Placeholder values in gene/locus must fall through to locus_tag and preserve eggNOG match
    bakta_ph = {
        "stats": {"size": 1000},
        "features": [
            {
                "type": "cds",
                "gene": "-",
                "locus_tag": "BAKTA_0001",
                "product": "DNA gyrase subunit A",
            },
            {
                "type": "cds",
                "gene": "gyrB",
                "locus": "   ",
                "locus_tag": "BAKTA_0002",
                "product": "DNA gyrase subunit B",
            },
        ],
    }
    egg_rows = [
        {
            "query": "BAKTA_0001",
            "COG_category": "L",
            "Description": "gyrA",
            "Preferred_name": "gyrA",
        },
        {
            "query": "BAKTA_0002",
            "COG_category": "L",
            "Description": "gyrB",
            "Preferred_name": "gyrB",
        },
    ]
    merged_ph = merge_annotation(bakta_ph, egg_rows, sample="S1")
    assert len(merged_ph["features"]) == 2
    by_locus = {f["locus_tag"]: f for f in merged_ph["features"]}
    assert set(by_locus) == {"BAKTA_0001", "BAKTA_0002"}
    assert by_locus["BAKTA_0001"]["eggnog"]["preferred_name"] == "gyrA"
    assert by_locus["BAKTA_0002"]["eggnog"]["preferred_name"] == "gyrB"


def test_w13_s02_4_parse_eggnog_ignores_post_header_single_hash_comments() -> None:
    egg_text = (
        "# pre-header comment\n"
        "#query\tCOG_category\tDescription\n"
        "L1\tJ\tfirst protein\n"
        "# mid-file comment\n"
        "L2\tK\tsecond protein\n"
    )
    rows = parse_eggnog(egg_text)
    assert [r["query"] for r in rows] == ["L1", "L2"]
    assert rows[1]["COG_category"] == "K"


# ---------------------------------------------------------------------------
# W13-S02-5: core/analysis/assembly_qc.py & core/summary_schema.py
# ---------------------------------------------------------------------------


def test_w13_s02_5_quast_trailing_empty_column_and_summary_view_extraction() -> None:
    quast_tsv = (
        "Assembly\t# contigs\tTotal length\tGC (%)\tN50\tNGA50\n"
        "contigs\t5\t5000000\t51.2\t2000000\t\n"
    )
    qm = quast_metrics(quast_tsv)
    assert qm["# contigs"] == "5"
    assert qm["Total length"] == "5000000"
    assert qm["GC (%)"] == "51.2"
    assert qm["N50"] == "2000000"
    assert qm["NGA50"] == ""

    sm = summary_metrics({"assembly_quast": quast_tsv})
    assert sm == {"genome_size": 5000000, "contigs": 5, "gc_pct": 51.2}

    sv = SummaryView.from_payload({"sample": "S1", "steps": {"assembly_quast": quast_tsv}})
    assert sv.genome_size == 5000000
    assert sv.contig_count == 5
    assert sv.gc_percent == 51.2
    assert sv.n50 == 2000000

    # Nested dict steps.species.verdict and gside_raw.verdict extraction
    sv_verdict = SummaryView.from_payload(
        {"sample": "S1", "steps": {"species": {"verdict": {"species": "Salmonella enterica"}}}}
    )
    assert sv_verdict.species_name == "Salmonella enterica"
    assert sv_verdict.species_code == "SEN"

    sv_gside = SummaryView.from_payload(
        {
            "sample": "S1",
            "steps": {
                "species": {"gside_raw": {"verdict": {"species": "Salmonella enterica"}}}
            },
        }
    )
    assert sv_gside.species_name == "Salmonella enterica"
    assert sv_gside.species_code == "SEN"

    # Negative counts/lengths and out-of-range GC% rejected
    sv_bad = SummaryView.from_payload(
        {
            "sample": "S1",
            "steps": {
                "assembly": {
                    "contigs": -5,
                    "genome_size": -100,
                    "gc_percent": 250.0,
                    "n50": -10,
                }
            },
        }
    )
    assert sv_bad.contig_count is None
    assert sv_bad.genome_size is None
    assert sv_bad.gc_percent is None
    assert sv_bad.n50 is None

    sm_bad = summary_metrics(
        {
            "assembly_quast": (
                "Assembly\tS1\n# contigs\t-3\nTotal length\t-500\nGC (%)\t120.5\n"
            )
        }
    )
    assert sm_bad == {"genome_size": None, "contigs": None, "gc_pct": None}

# ==========================================================================
# Slice S03
# ==========================================================================

def _s03_write_samples(home: Path, rows: list[str]) -> Path:
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tisolate\tspecimen\n" + "".join(f"{r}\n" for r in rows),
        encoding="utf-8",
    )
    return tsv


# ---------------------------------------------------------------------------
# W13-S03-1: SpecimenService.ensure() must not hijack foreign child isolates
# ---------------------------------------------------------------------------


def test_w13_s03_1_specimen_ensure_blocks_db_and_tsv_child_hijack(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"

    # Case A: isolate in DB points to orphan specimen ID SP-DB owned by bob
    with IsolateService(db) as iso:
        iso.ensure("ISO-BOB-DB", specimen_id="SP-DB", owner_user_id="bob")
    with SpecimenService(db) as sp:
        with pytest.raises(ValueError, match="another user"):
            sp.ensure("SP-DB", owner_user_id="alice")
        assert sp.get("SP-DB") is None
        # Same-owner creation succeeds
        sp.ensure("SP-DB", owner_user_id="bob")
        row = sp.get("SP-DB")
        assert row is not None and row["owner_user_id"] == "bob"
        # Existing specimen remains idempotent (does not overwrite owner)
        sp.ensure("SP-DB", owner_user_id="alice")
        row_after = sp.get("SP-DB")
        assert row_after is not None and row_after["owner_user_id"] == "bob"

    assert target_owner(home, "isolate", "ISO-BOB-DB") == "bob"

    # Case B: samples.tsv links >500 isolates to SP-TSV, with the 550th owned by bob
    tsv_rows = [f"LIB-{i:04d}\tISO-{i:04d}\tSP-TSV" for i in range(560)]
    _s03_write_samples(home, tsv_rows)
    with IsolateService(db) as iso:
        iso.ensure("ISO-0550", owner_user_id="bob")
    with SpecimenService(db) as sp:
        with pytest.raises(ValueError, match="another user"):
            sp.ensure("SP-TSV", owner_user_id="alice")
        assert sp.get("SP-TSV") is None
        # Unowned creation does not override isolate ownership, so remains allowed
        sp.ensure("SP-TSV", owner_user_id=None)
        row_unowned = sp.get("SP-TSV")
        assert row_unowned is not None and row_unowned["owner_user_id"] is None

    assert owner_for_isolate(home, "ISO-0550") == "bob"
    assert library_identity(home, "LIB-0550")["owner_user_id"] == "bob"


# ---------------------------------------------------------------------------
# W13-S03-2: IsolateService.list()/count()/ensure() RBAC & TSV consistency
# ---------------------------------------------------------------------------


def test_w13_s03_2_isolate_list_and_count_respect_tsv_specimen_owner_and_conflicts(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    _s03_write_samples(
        home,
        [
            "LIB-1\tISO-TSV-LEAK\tSP-BOB",
            "LIB-2\tISO-TSV-HIDDEN\tSP-BOB",
            "LIB-3\tISO-CONFLICT-MULTI\tSP-ALICE",
            "LIB-4\tISO-CONFLICT-MULTI\tSP-BOB",
            "LIB-5\tISO-CONFLICT-DB\tSP-BOB",
            "LIB-6\tISO-ALICE-OK\tSP-ALICE",
        ],
    )
    with SpecimenService(db) as sp:
        sp.ensure("SP-BOB", owner_user_id="bob")
        sp.ensure("SP-ALICE", owner_user_id="alice")
        sp.ensure("SP-EMPTY-STR")
        sp._conn.execute(
            "UPDATE specimens SET owner_user_id = '' WHERE specimen_id = 'SP-EMPTY-STR'"
        )
    with IsolateService(db) as iso:
        iso.ensure("ISO-TSV-LEAK", owner_user_id="alice")
        iso.ensure("ISO-TSV-HIDDEN")
        iso.ensure("ISO-CONFLICT-MULTI", owner_user_id="alice")
        iso.ensure("ISO-CONFLICT-DB", specimen_id="SP-ALICE", owner_user_id="alice")
        iso.ensure("ISO-ALICE-OK", owner_user_id="alice")
        iso.ensure("ISO-ALICE-EMPTY-SP", specimen_id="SP-EMPTY-STR", owner_user_id="alice")
        iso.ensure("ISO-UNOWNED")

        alice_rows = iso.list(owner_user_id="alice")
        alice_ids = [r["isolate_id"] for r in alice_rows]
        assert alice_ids == ["ISO-ALICE-EMPTY-SP", "ISO-ALICE-OK"]
        assert iso.count(owner_user_id="alice") == 2
        assert all("_db_spec_owner" not in r for r in alice_rows)

        bob_rows = iso.list(owner_user_id="bob")
        bob_ids = [r["isolate_id"] for r in bob_rows]
        assert bob_ids == ["ISO-TSV-HIDDEN", "ISO-TSV-LEAK"]
        assert iso.count(owner_user_id="bob") == 2

        # Pagination + query filtering stay consistent with count
        assert [r["isolate_id"] for r in iso.list(limit=1, offset=1, owner_user_id="bob")] == [
            "ISO-TSV-LEAK"
        ]
        assert iso.count(query="HIDDEN", owner_user_id="bob") == 1
        assert [r["isolate_id"] for r in iso.list(query="HIDDEN", owner_user_id="bob")] == [
            "ISO-TSV-HIDDEN"
        ]

        # Empty string owner_user_id must not match unowned rows
        assert iso.list(owner_user_id="") == []
        assert iso.count(owner_user_id="") == 0

        # Admin (owner_user_id=None) still sees all isolates
        assert iso.count(owner_user_id=None) == 7


def test_w13_s03_2_isolate_list_chunks_over_500_tsv_specimens_and_fail_closed_dup(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    rows = [f"LIB-{i:04d}\tISO-{i:04d}\tSP-{i:04d}" for i in range(520)]
    _s03_write_samples(home, rows)
    with SpecimenService(db) as sp:
        sp.ensure("SP-0515", owner_user_id="bob")
    with IsolateService(db) as iso:
        iso.ensure("ISO-0515")
        assert [r["isolate_id"] for r in iso.list(owner_user_id="bob")] == ["ISO-0515"]
        assert iso.count(owner_user_id="bob") == 1

    # Duplicate library id in samples.tsv must fail closed
    _s03_write_samples(home, ["DUP\tISO-0515\tSP-0515", "DUP\tISO-0516\tSP-0516"])
    with IsolateService(db) as iso:
        with pytest.raises(IdentityConflictError):
            iso.list(owner_user_id="bob")
        with pytest.raises(IdentityConflictError):
            iso.count(owner_user_id="bob")


def test_w13_s03_2_isolate_ensure_checks_inherited_owner_and_unowned_foreign_sibling(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    with SpecimenService(db) as sp:
        sp.ensure("SP-BOB", owner_user_id="bob")
        sp.ensure("SP-ALICE", owner_user_id="alice")
        sp.ensure("SP-UNOWNED")

    with IsolateService(db) as iso:
        iso.ensure("ISO-INHERITED", specimen_id="SP-BOB")
        iso.ensure("ISO-SIBLING", specimen_id="SP-UNOWNED", owner_user_id="bob")

        # Inherited specimen owner must block another user's ensure() on existing isolate
        with pytest.raises(ValueError, match="another user"):
            iso.ensure("ISO-INHERITED", specimen_id="SP-ALICE", owner_user_id="alice")

        # Same effective owner (bob) succeeds idempotently
        iso.ensure("ISO-INHERITED", specimen_id="SP-BOB", owner_user_id="bob")

        # Unowned specimen with bob's isolate must block alice creating a sibling isolate
        with pytest.raises(ValueError, match="another user"):
            iso.ensure("ISO-ALICE-SIB", specimen_id="SP-UNOWNED", owner_user_id="alice")
        assert iso.get("ISO-ALICE-SIB") is None

        # Same owner (bob) can add another isolate under the unowned specimen
        iso.ensure("ISO-BOB-SIB", specimen_id="SP-UNOWNED", owner_user_id="bob")
        assert iso.get("ISO-BOB-SIB") is not None


# ---------------------------------------------------------------------------
# W13-S03-3: DatasetRegistry.register() avoids hashing stale candidates under lock
# ---------------------------------------------------------------------------


def test_w13_s03_3_dataset_register_skips_settled_invalid_candidates_under_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "run1").mkdir()
    (tmp_path / "run2").mkdir()
    (tmp_path / "run3").mkdir()
    f_old = tmp_path / "run1" / "reads.fq"
    f_new = tmp_path / "run2" / "reads.fq"
    f_same = tmp_path / "run3" / "reads.fq"
    payload = b"ACGT" * 50_000
    f_old.write_bytes(payload)
    f_new.write_bytes(payload)
    f_same.write_bytes(payload)
    db = tmp_path / "gom.sqlite"

    # Deterministic settled timestamps (avoid wall-clock sleep flakiness)
    monkeypatch.setattr(datasets_mod, "_fingerprint_is_settled", lambda _fp, _now: True)

    with DatasetRegistry(db) as reg:
        ds_old = reg.register(f_old, registered_by="alice", data_class="D2")
        # Same-size content mutation on old path
        f_old.write_bytes(b"TGCA" * 50_000)

        locked_valid_calls = 0
        orig_valid = reg._candidate_valid

        def spy_valid(row: sqlite3.Row) -> bool:
            nonlocal locked_valid_calls
            if reg._conn.in_transaction:
                locked_valid_calls += 1
            return orig_valid(row)

        with patch.object(reg, "_candidate_valid", side_effect=spy_valid):
            ds_new = reg.register(f_new, registered_by="alice", data_class="D2")
            ds_reused = reg.register(f_new, registered_by="alice", data_class="D2")

        assert ds_new.dataset_id != ds_old.dataset_id
        assert ds_reused.dataset_id == ds_new.dataset_id
        assert locked_valid_calls == 0

        # Size-changed stale candidate must not even hash bytes in pre-check or lock
        f_old.write_bytes(b"X" * 10)
        hash_paths: list[Path] = []
        orig_hash_dataset = datasets_mod._hash_dataset

        def spy_hash_dataset(root: Path, kind: str) -> tuple[list[dict[str, Any]], str, int]:
            hash_paths.append(root)
            return orig_hash_dataset(root, kind)

        monkeypatch.setattr(datasets_mod, "_hash_dataset", spy_hash_dataset)
        ds_reused2 = reg.register(f_new, registered_by="alice", data_class="D2")
        assert ds_reused2.dataset_id == ds_new.dataset_id
        assert f_old.resolve() not in hash_paths

        # If old path is restored between pre-check and BEGIN IMMEDIATE, fingerprint
        # mismatch invalidates invalid_ids and old candidate is validly reused.
        monkeypatch.setattr(datasets_mod, "_hash_dataset", orig_hash_dataset)
        orig_locked = reg._register_locked

        def restore_before_locked(**kwargs: Any) -> Any:
            f_old.write_bytes(payload)
            return orig_locked(**kwargs)

        with patch.object(reg, "_register_locked", side_effect=restore_before_locked):
            restored = reg.register(f_same, registered_by="alice", data_class="D2")
        assert restored.dataset_id == ds_old.dataset_id


# ---------------------------------------------------------------------------
# W13-S03-4: StrainMetadataService.search(extra=...) & patient_age validation
# ---------------------------------------------------------------------------


def test_w13_s03_4_strain_metadata_extra_search_types_and_patient_age_validation(
    tmp_path: Path,
) -> None:
    db = tmp_path / "meta.sqlite"
    with StrainMetadataService(db) as svc:
        svc.upsert("S-BOOL-T", {"flag": True, "isolation_date": "2025-01-06"})
        svc.upsert("S-INT-1", {"flag": 1, "isolation_date": "2025-01-05"})
        svc.upsert("S-STR-1", {"flag": "1", "isolation_date": "2025-01-04"})
        svc.upsert("S-BOOL-F", {"flag": False, "isolation_date": "2025-01-03"})
        svc.upsert("S-INT-0", {"flag": 0, "isolation_date": "2025-01-02"})
        svc.upsert("S-NULL", {"note": None, "isolation_date": "2025-01-01"})
        svc.upsert(
            "S-COMP",
            {
                "tags": ["icu", "outbreak"],
                "nested": {"b": 2, "a": True},
                "isolation_date": "2025-01-07",
            },
        )
        svc.upsert(
            "S-COMP-INT",
            {
                "tags": ["icu", 1],
                "nested": {"b": 2, "a": 1},
                "isolation_date": "2025-01-08",
            },
        )

        # Strict JSON type separation
        assert [m.strain_id for m in svc.search(extra={"flag": True})] == ["S-BOOL-T"]
        assert [m.strain_id for m in svc.search(extra={"flag": 1})] == ["S-INT-1"]
        assert [m.strain_id for m in svc.search(extra={"flag": "1"})] == ["S-STR-1"]
        assert [m.strain_id for m in svc.search(extra={"flag": False})] == ["S-BOOL-F"]
        assert [m.strain_id for m in svc.search(extra={"flag": 0})] == ["S-INT-0"]

        # JSON null matches only explicit null, never missing keys
        assert [m.strain_id for m in svc.search(extra={"note": None})] == ["S-NULL"]

        # Composite list/dict search (including dict key order invariance and bool!=int)
        assert [m.strain_id for m in svc.search(extra={"tags": ["icu", "outbreak"]})] == [
            "S-COMP"
        ]
        assert [m.strain_id for m in svc.search(extra={"nested": {"a": True, "b": 2}})] == [
            "S-COMP"
        ]
        assert [m.strain_id for m in svc.search(extra={"nested": {"a": 1, "b": 2}})] == [
            "S-COMP-INT"
        ]

        # Non-finite float searches safely return []
        assert svc.search(extra={"flag": float("nan")}) == []
        assert svc.search(extra={"flag": float("inf")}) == []
        assert svc.search(extra={"tags": [float("nan")]}) == []

        # patient_age validation preserves valid inputs ("42", 0, None, "")
        m_str = svc.upsert("S-AGE-STR", {"patient_age": "42"})
        assert m_str.patient_age == 42
        m_zero = svc.upsert("S-AGE-ZERO", {"patient_age": 0})
        assert m_zero.patient_age == 0
        m_empty = svc.upsert("S-AGE-EMPTY", {"patient_age": ""})
        assert m_empty.patient_age is None

        # Invalid patient_age rejected cleanly with transaction rolled back
        for bad_age in (True, False, float("inf"), float("-inf"), float("nan"), 35.5, "abc"):
            with pytest.raises(ValueError, match="patient_age"):
                svc.upsert("S-AGE-BAD", {"patient_age": bad_age})
            assert not svc._conn.in_transaction
            assert svc.get("S-AGE-BAD") is None


# ---------------------------------------------------------------------------
# W13-S03-5: migrations._backup() preserves restrictive DB permissions
# ---------------------------------------------------------------------------


def test_w13_s03_5_migration_backup_preserves_restrictive_permissions(
    tmp_path: Path,
) -> None:
    db = tmp_path / "bacmap.sqlite"
    m1 = (Migration(1, "v1", ("CREATE TABLE IF NOT EXISTS secrets (k TEXT)",)),)
    m2 = (
        m1[0],
        Migration(2, "v2", ("ALTER TABLE secrets ADD COLUMN v TEXT",)),
    )
    migrate(db, m1)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO secrets (k) VALUES ('token_hash')")
        conn.commit()
    os.chmod(db, 0o600)
    assert stat.S_IMODE(db.stat().st_mode) == 0o600

    assert migrate(db, m2) == 2
    bak = db.with_name(f"{db.name}.bak-v1")
    assert bak.is_file()
    bak_mode = stat.S_IMODE(bak.stat().st_mode)
    assert bak_mode == 0o600
    assert (bak_mode & 0o077) == 0
    with sqlite3.connect(bak) as conn:
        assert conn.execute("SELECT k FROM secrets").fetchall() == [("token_hash",)]

    # 0o640 DB backup must never grant world-read bits (0o007)
    db2 = tmp_path / "group.sqlite"
    migrate(db2, m1)
    os.chmod(db2, 0o640)
    assert migrate(db2, m2) == 2
    bak2_mode = stat.S_IMODE(db2.with_name(f"{db2.name}.bak-v1").stat().st_mode)
    assert (bak2_mode & 0o007) == 0
    assert (bak2_mode & 0o600) == 0o600

# ==========================================================================
# Slice S04
# ==========================================================================

def _s04_custom_pipeline(name: str = "custom-pipe") -> pipelines.PipelineDefinition:
    return pipelines.BUILTIN_PIPELINES["qc-assembly-only"].model_copy(
        deep=True, update={"name": name, "title": f"Title {name}", "builtin": False}
    )


def _s04_make_custom_rule(rules_dir: Path, stem: str) -> None:
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / f"{stem}.smk").write_text("rule x:\n  output: 'a'\n", encoding="utf-8")
    (rules_dir / f"{stem}.module.yaml").write_text(
        f"id: custom:{stem}\nlabel: {stem}\nsmk_file: {stem}.smk\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# W13-S04-1: pipelines.py symlinked dir confinement + UTF-8/YAML edge cases
# ---------------------------------------------------------------------------


def test_w13_s04_1_pipelines_symlink_dir_confinement_and_home_parent_allowed(
    tmp_path: Path,
) -> None:
    # 1a. Symlinked config/pipelines must not allow read/write/delete outside home
    home = tmp_path / "home_sym_pipes"
    outside = tmp_path / "outside_pipes"
    outside.mkdir()
    (outside / "ext.yaml").write_text(
        pipelines.pipeline_to_yaml(_s04_custom_pipeline("ext")), encoding="utf-8"
    )
    (outside / "_default.json").write_text(json.dumps({"default": "ext"}), encoding="utf-8")
    (home / "config").mkdir(parents=True)
    (home / "config" / "pipelines").symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        pipelines.save_pipeline(home, _s04_custom_pipeline("escaped"))
    assert not (outside / "escaped.yaml").exists()

    with pytest.raises(ValueError, match="symlink"):
        pipelines.set_default_pipeline(home, "full")
    with pytest.raises(ValueError, match="symlink"):
        pipelines.delete_pipeline(home, "ext")
    assert (outside / "ext.yaml").is_file()

    assert pipelines.get_pipeline(home, "ext") is None
    assert pipelines.get_default_pipeline_name(home) == "full"
    listed_names = [r["name"] for r in pipelines.list_pipelines(home)]
    assert "ext" not in listed_names

    # 1b. Symlinked config/ ancestor directory also blocked
    home_cfg = tmp_path / "home_sym_cfg"
    ext_cfg = tmp_path / "ext_cfg"
    (ext_cfg / "pipelines").mkdir(parents=True)
    home_cfg.mkdir()
    (home_cfg / "config").symlink_to(ext_cfg)
    with pytest.raises(ValueError, match="symlink"):
        pipelines.save_pipeline(home_cfg, _s04_custom_pipeline("escaped2"))
    assert list((ext_cfg / "pipelines").iterdir()) == []

    # 1c. Symlinked workflows/custom_rules must not load untrusted .smk or leak path
    home_rules = tmp_path / "home_sym_rules"
    ext_rules = tmp_path / "ext_rules"
    _s04_make_custom_rule(ext_rules, "evil_mod")
    (home_rules / "workflows").mkdir(parents=True)
    (home_rules / "workflows" / "custom_rules").symlink_to(ext_rules)
    assert "custom:evil_mod" not in pipelines.module_catalog_for(home_rules)
    manifest = pipelines.build_runtime_manifest(home_rules, "full")
    assert manifest["custom_rules_root"] == ""

    # 1d. Symlinked _default.json rejected by set_default_pipeline
    home_def = tmp_path / "home_sym_default"
    pdir = home_def / "config" / "pipelines"
    pdir.mkdir(parents=True)
    victim = tmp_path / "victim.json"
    victim.write_text('{"keep": true}', encoding="utf-8")
    (pdir / "_default.json").symlink_to(victim)
    with pytest.raises(ValueError, match="symlink"):
        pipelines.set_default_pipeline(home_def, "full")
    assert victim.read_text(encoding="utf-8") == '{"keep": true}'

    # 1e. Positive control: symlinked home parent itself MUST remain allowed
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    _s04_make_custom_rule(real_home / "workflows" / "custom_rules", "local_mod")
    sym_home = tmp_path / "sym_home"
    sym_home.symlink_to(real_home)

    saved, val = pipelines.save_pipeline(sym_home, _s04_custom_pipeline("via-sym-home"))
    assert saved.name == "via-sym-home" and val.valid is True
    assert pipelines.set_default_pipeline(sym_home, "via-sym-home") == "via-sym-home"
    assert pipelines.get_default_pipeline_name(sym_home) == "via-sym-home"
    loaded = pipelines.get_pipeline(sym_home, "via-sym-home")
    assert loaded is not None and loaded.name == "via-sym-home"
    assert "custom:local_mod" in pipelines.module_catalog_for(sym_home)
    sym_manifest = pipelines.build_runtime_manifest(sym_home, "via-sym-home")
    assert sym_manifest["custom_rules_root"] == str(
        (real_home / "workflows" / "custom_rules").resolve()
    )
    pipelines.set_default_pipeline(sym_home, "full")
    assert pipelines.delete_pipeline(sym_home, "via-sym-home") is True


def test_w13_s04_1_pipelines_corrupt_utf8_deep_yaml_and_broken_default(
    tmp_path: Path,
) -> None:
    # Non-UTF-8 _default.json falls back cleanly instead of crashing
    home_utf8 = tmp_path / "home_utf8"
    (home_utf8 / "config" / "pipelines").mkdir(parents=True)
    (home_utf8 / "config" / "pipelines" / "_default.json").write_bytes(b"\xff\xfe\x00")
    assert pipelines.get_default_pipeline_name(home_utf8) == "full"
    assert pipelines.get_default_pipeline(home_utf8).name == "full"
    assert [r["name"] for r in pipelines.list_pipelines(home_utf8) if r["is_default"]] == [
        "full"
    ]

    # Deeply nested YAML does not crash list_pipelines with RecursionError
    home_deep = tmp_path / "home_deep"
    pdir_deep = home_deep / "config" / "pipelines"
    pdir_deep.mkdir(parents=True)
    deep_file = pdir_deep / "deep.yaml"
    deep_file.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
    listed = pipelines.list_pipelines(home_deep)
    assert any(r["name"] == "full" for r in listed)
    assert all(r["name"] != "deep" for r in listed)
    with pytest.raises(ValueError, match="nesting too deep"):
        pipelines.get_pipeline(home_deep, "deep")
    with pytest.raises(ValueError, match="nesting too deep"):
        pipelines.resolve_pipeline(home_deep, str(deep_file), allow_file_path=True)

    # Corrupt default YAML falls back consistently across name/pipeline/list/delete
    home_broken = tmp_path / "home_broken"
    pdir_broken = home_broken / "config" / "pipelines"
    pdir_broken.mkdir(parents=True)
    (pdir_broken / "broken.yaml").write_text(":::[bad yaml", encoding="utf-8")
    (pdir_broken / "_default.json").write_text('{"default": "broken"}', encoding="utf-8")
    assert pipelines.get_default_pipeline_name(home_broken) == "full"
    assert pipelines.get_default_pipeline(home_broken).name == "full"
    assert [r["name"] for r in pipelines.list_pipelines(home_broken) if r["is_default"]] == [
        "full"
    ]
    assert pipelines.delete_pipeline(home_broken, "broken") is True
    assert not (pdir_broken / "broken.yaml").exists()


# ---------------------------------------------------------------------------
# W13-S04-2: genome_object_service.py search plan, NUL/limit, version invariants
# ---------------------------------------------------------------------------


def test_w13_s04_2_gom_search_plan_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    db = tmp_path / "gom.sqlite"
    with GenomeObjectService(db) as gos:
        for oid, note in (
            ("obj-a", "needle alpha"),
            ("obj-b", "needle beta"),
            ("obj-c", "needle gamma"),
        ):
            gos.create(
                GenomeObject(
                    object_id=oid,
                    object_type=ObjectType.SAMPLE,
                    version=1,
                    schema_version="1.0.0",
                    created_at=t0,
                    created_by="u",
                    organism="Salmonella",
                    payload={"note": note},
                )
            )
        gos.create_new_version("obj-a", {"note": "needle refreshed"})

        # Capture SQL executed by search() without type-ignore
        executed: list[tuple[str, list[Any]]] = []
        orig_conn = gos._conn

        class _s04_SpyConn:
            def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
                executed.append(
                    (sql, list(params) if isinstance(params, (list, tuple)) else [])
                )
                return orig_conn.execute(sql, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(orig_conn, name)

        monkeypatch.setattr(gos, "_conn", _s04_SpyConn())
        hits = gos.search("needle")
        monkeypatch.setattr(gos, "_conn", orig_conn)

        assert len(hits) == 3
        # obj-a v2 has newer created_at, then obj-c / obj-b tie-break by object_id DESC
        assert [h.object_id for h in hits] == ["obj-a", "obj-c", "obj-b"]
        assert hits[0].version == 2
        assert gos.search("alpha") == []

        plan = [
            str(dict(r)["detail"])
            for r in gos._conn.execute(
                "EXPLAIN QUERY PLAN " + executed[0][0], executed[0][1]
            ).fetchall()
        ]
        assert any("CORRELATED SCALAR SUBQUERY" in step for step in plan), plan
        assert not any("CO-ROUTINE" in step for step in plan), plan
        assert not any("AUTOMATIC COVERING INDEX" in step for step in plan), plan
        assert not any("TEMP B-TREE FOR DISTINCT" in step for step in plan), plan

        # NUL bytes in query must not crash FTS5
        assert gos.search("a\x00b") == []
        assert gos.search("\x00\x00") == []

        # Non-positive limit returns empty; bool limit rejected
        assert gos.search("needle", limit=0) == []
        assert gos.search("needle", limit=-1) == []
        assert len(gos.search("needle", limit=1)) == 1
        with pytest.raises(GOMValidationError, match="bool"):
            gos.search("needle", limit=True)

        # Semver must reject trailing newline
        with pytest.raises(GOMValidationError):
            GenomeObject(
                object_id="obj-nl",
                object_type=ObjectType.SAMPLE,
                version=1,
                schema_version="1.0.0\n",
                created_at=t0,
                created_by="u",
            )

        # Cross-version object_type mutation via create() rejected
        with pytest.raises(GOMImmutableError, match="object_type"):
            gos.create(
                GenomeObject(
                    object_id="obj-b",
                    object_type=ObjectType.REPORT,
                    version=2,
                    schema_version="1.0.0",
                    created_at=t0,
                    created_by="u",
                )
            )

        # Even if a legacy DB had a mismatched older version, count_by_type matches list_by_type
        gos._conn.execute(
            "INSERT INTO genome_objects"
            " (object_id, object_type, version, schema_version, created_at,"
            "  created_by, payload_json)"
            " VALUES ('obj-legacy', 'sample', 1, '1.0.0', ?, 'u', '{}'),"
            "        ('obj-legacy', 'report', 2, '1.0.0', ?, 'u', '{}')",
            (t0.isoformat(), t0.isoformat()),
        )
        assert gos.count_by_type(ObjectType.SAMPLE) == len(gos.list_by_type(ObjectType.SAMPLE))
        assert gos.count_by_type(ObjectType.REPORT) == len(gos.list_by_type(ObjectType.REPORT))

        # register_file_artifact rejects bool/negative size_bytes and non-hex sha256
        f = tmp_path / "one.bin"
        f.write_bytes(b"x")
        sha = hashlib.sha256(b"x").hexdigest()
        with pytest.raises(GOMValidationError, match="size_bytes"):
            gos.register_file_artifact("obj-b", 1, "bin", f, sha, True)
        with pytest.raises(GOMValidationError, match="size_bytes"):
            gos.register_file_artifact("obj-b", 1, "bin", f, sha, -1)
        with pytest.raises(GOMValidationError, match="sha256"):
            gos.register_file_artifact("obj-b", 1, "bin", f, "z" * 64, 1)


# ---------------------------------------------------------------------------
# W13-S04-3: catalog.py UTF-8 BOM, extra TSV columns, snapshot isolation
# ---------------------------------------------------------------------------


def test_w13_s04_3_catalog_bom_extra_columns_and_snapshot_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(db)
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)

    # 3a. UTF-8 BOM in samples.tsv preserves all catalog lookups & ownership
    tsv.write_bytes(b"\xef\xbb\xbfsample\tisolate\tspecimen\nLIB1\tISO1\tSP1\n")
    with SpecimenService(db) as sp:
        sp.ensure("SP1", owner_user_id="alice")
        sp.ensure("SP2", owner_user_id="bob")
    with IsolateService(db) as iso:
        iso.ensure("ISO1", specimen_id="SP1", owner_user_id="alice")

    assert catalog.library_exists(home, "LIB1") is True
    assert catalog.library_links(home, "LIB1") == {"specimen_id": "SP1", "isolate_id": "ISO1"}
    assert catalog.library_identities(home, ["LIB1"])["LIB1"] == {
        "isolate_id": "ISO1",
        "specimen_id": "SP1",
        "owner_user_id": "alice",
    }
    assert "sample" in catalog.list_libraries(home)[0]

    # 3b. Extra tab columns do not inject bogus "None" key
    tsv.write_text("sample\tisolate\tspecimen\nLIB1\tISO1\tSP1\tEXTRA_VAL\n", encoding="utf-8")
    row0 = catalog.list_libraries(home)[0]
    assert "None" not in row0
    assert row0["sample"] == "LIB1"

    # 3c. Single-snapshot isolation in _apply_data_owners under concurrent transfer
    tsv.write_text("sample\tisolate\tspecimen\nLIB1\tISO1\t\n", encoding="utf-8")
    orig_load_owner = catalog._load_owner_column

    def _s04_mutate_mid_catalog(
        conn: sqlite3.Connection, table: str, key_column: str, values: list[str]
    ) -> dict[str, str]:
        if table == "specimens":
            with SpecimenService(db) as sp2:
                sp2.set_owner("SP1", "mallory")
            with IsolateService(db) as iso2:
                iso2.set_specimen("ISO1", "SP2")
                iso2.set_owner("ISO1", "bob")
        return orig_load_owner(conn, table, key_column, values)

    monkeypatch.setattr(catalog, "_load_owner_column", _s04_mutate_mid_catalog)
    snap_ident = catalog.library_identities(home, ["LIB1"])["LIB1"]
    monkeypatch.setattr(catalog, "_load_owner_column", orig_load_owner)
    assert snap_ident == {"isolate_id": "ISO1", "specimen_id": "SP1", "owner_user_id": "alice"}

    # Fresh read after commit observes new consistent state (SP2 / bob)
    after_ident = catalog.library_identities(home, ["LIB1"])["LIB1"]
    assert after_ident == {"isolate_id": "ISO1", "specimen_id": "SP2", "owner_user_id": "bob"}

    # 3d. Single-snapshot isolation in owner_for_isolate under concurrent transfer
    with SpecimenService(db) as sp:
        sp.set_owner("SP1", "alice")
        sp.set_owner("SP2", "bob")
    with IsolateService(db) as iso:
        iso.set_specimen("ISO1", "SP1")
        iso.set_owner("ISO1", "alice")

    orig_ro_snapshot = catalog._ro_snapshot

    class _s04_InterceptConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner
            self._mutated = False

        def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
            if "FROM specimens" in sql and not self._mutated:
                self._mutated = True
                with SpecimenService(db) as sp2:
                    sp2.set_owner("SP1", "mallory")
                with IsolateService(db) as iso2:
                    iso2.set_specimen("ISO1", "SP2")
                    iso2.set_owner("ISO1", "bob")
            return self._inner.execute(sql, params)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    @contextmanager
    def _s04_wrapped_snapshot(db_path: Path) -> Any:
        with orig_ro_snapshot(db_path) as conn:
            yield _s04_InterceptConn(conn)

    monkeypatch.setattr(catalog, "_ro_snapshot", _s04_wrapped_snapshot)
    owner_during = catalog.owner_for_isolate(home, "ISO1")
    monkeypatch.setattr(catalog, "_ro_snapshot", orig_ro_snapshot)
    assert owner_during == "alice"
    assert catalog.owner_for_isolate(home, "ISO1") == "bob"


# ---------------------------------------------------------------------------
# W13-S04-4: strain_index.py rebuild counts, comma summary, memory, owner sync
# ---------------------------------------------------------------------------


def test_w13_s04_4_strain_index_rebuild_counts_summaries_memory_and_owner_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "gom.sqlite"
    with GenomeObjectService(db) as gos:
        # S_INC: count grows 2 -> 10 card, 1 -> 4 vfdb, 1 -> 2 plasmid
        gos.create(
            GenomeObject(
                object_id="analysis:S_INC:r2",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
                created_by="t",
                payload={
                    "analysis_type": "sample_analysis",
                    "summary": {
                        "steps": {
                            "species": {"verdict": "Salmonella"},
                            "amr": {
                                "databases": {
                                    "card": [{"GENE": f"g{i}"} for i in range(10)],
                                    "vfdb": [{"GENE": f"v{i}"} for i in range(4)],
                                }
                            },
                            "plasmid": {
                                "plasmidfinder": [{"GENE": "IncF"}, {"GENE": "IncI1"}]
                            },
                        }
                    },
                },
                pipeline_version="1.0",
                tool_versions={"t": "1"},
                organism="Salmonella",
                strain_id="S_INC",
            )
        )
        # S_DROP: explicit empty amr/plasmid section lowers counts 5 -> 0
        gos.create(
            GenomeObject(
                object_id="analysis:S_DROP:r2",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
                created_by="t",
                payload={
                    "analysis_type": "sample_analysis",
                    "summary": {
                        "steps": {
                            "species": {"verdict": "Salmonella"},
                            "amr": {"databases": {"card": [], "vfdb": []}},
                            "plasmid": {"plasmidfinder": []},
                        }
                    },
                },
                pipeline_version="1.0",
                tool_versions={"t": "1"},
                organism="Salmonella",
                strain_id="S_DROP",
            )
        )
        # S_LEGACY: minimal GOM payload without amr/virulence/plasmid keeps prior non-zero counts
        gos.create(
            GenomeObject(
                object_id="analysis:S_LEGACY:r1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
                created_by="t",
                payload={
                    "analysis_type": "sample_analysis",
                    "summary": {"steps": {"species": {"verdict": "Salmonella"}}},
                },
                pipeline_version="1.0",
                tool_versions={"t": "1"},
                organism="Salmonella",
                strain_id="S_LEGACY",
            )
        )

    with strain_index.StrainGenotypeIndex(db) as idx:
        idx.upsert(strain_id="S_INC", n_card=2, n_vfdb=1, n_plasmid=1)
        idx.upsert(strain_id="S_DROP", n_card=5, n_vfdb=3, n_plasmid=2)
        idx.upsert(strain_id="S_LEGACY", n_card=4, n_vfdb=2, n_plasmid=1)
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            assert idx.rebuild_from_gom(conn) == 3
        finally:
            conn.close()

        s_inc = idx.get_sample("S_INC")
        s_drop = idx.get_sample("S_DROP")
        s_leg = idx.get_sample("S_LEGACY")
        assert s_inc is not None and (s_inc["n_card"], s_inc["n_vfdb"], s_inc["n_plasmid"]) == (
            10,
            4,
            2,
        )
        assert s_drop is not None and (
            s_drop["n_card"],
            s_drop["n_vfdb"],
            s_drop["n_plasmid"],
        ) == (0, 0, 0)
        assert s_leg is not None and (s_leg["n_card"], s_leg["n_vfdb"], s_leg["n_plasmid"]) == (
            4,
            2,
            1,
        )

    # 4b. specimen_summary & isolate_summary never emit leading/trailing comma
    with strain_index.StrainGenotypeIndex(tmp_path / "gom_sum.sqlite") as idx2:
        idx2.upsert(
            strain_id="S_RED", isolate_id="ISO1", specimen_id="SP1", organism="", species=""
        )
        idx2.upsert(
            strain_id="S_OK",
            isolate_id="ISO1",
            specimen_id="SP1",
            organism="Salmonella",
            species="SEN",
        )
        idx2.upsert(
            strain_id="S_EMPTY", isolate_id="ISO2", specimen_id="SP2", organism="", species=""
        )
        assert idx2.specimen_summary(["SP1", "SP2"])["SP1"]["species"] == "Salmonella"
        assert idx2.specimen_summary(["SP1", "SP2"])["SP2"]["species"] == ""
        assert idx2.isolate_summary(["ISO1", "ISO2"])["ISO1"]["species"] == "Salmonella"
        assert idx2.isolate_summary(["ISO1", "ISO2"])["ISO2"]["species"] == ""

    # 4c. set_identity(specimen_id='', new_isolate_id='ISO1') inherits parent specimen owner
    home = tmp_path / "home_owner"
    data_db = home / "data" / "bacmap.sqlite"
    ensure_data_schema(data_db)
    with SpecimenService(data_db) as sp:
        sp.ensure("SP1", owner_user_id="alice")
        sp.ensure("SP2", owner_user_id="bob")
    with IsolateService(data_db) as iso:
        iso.ensure("ISO1", specimen_id="SP1", owner_user_id=None)

    with strain_index.StrainGenotypeIndex(home / "gom.sqlite") as idx3:
        idx3.upsert(strain_id="LIB1", isolate_id="OLD_ISO", owner_user_id="alice")
        idx3.set_identity(sample_id="LIB1", specimen_id="", new_isolate_id="ISO1")
        raw = idx3._conn.execute(
            "SELECT owner_user_id FROM strain_genotype_index WHERE strain_id = 'LIB1'"
        ).fetchone()
        assert raw is not None and raw["owner_user_id"] == "alice"

        # Single-snapshot isolation in _compute_owner_updates under mid-read concurrent transfer
        idx3._conn.execute(
            "UPDATE strain_genotype_index SET specimen_id = NULL, owner_user_id = 'stale'"
            " WHERE strain_id = 'LIB1'"
        )
        orig_ro_snap = strain_index._ro_snapshot

        class _s04_SyncInterceptConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner
                self._mutated = False

            def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
                if "FROM specimens" in sql and not self._mutated:
                    self._mutated = True
                    with SpecimenService(data_db) as sp2:
                        sp2.set_owner("SP1", "mallory")
                    with IsolateService(data_db) as iso2:
                        iso2.set_specimen("ISO1", "SP2")
                        iso2.set_owner("ISO1", "bob")
                return self._inner.execute(sql, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        @contextmanager
        def _s04_wrapped_sync_snap(db_path: Path, *, timeout: float = 30.0) -> Any:
            with orig_ro_snap(db_path, timeout=timeout) as conn:
                yield _s04_SyncInterceptConn(conn)

        monkeypatch.setattr(strain_index, "_ro_snapshot", _s04_wrapped_sync_snap)
        updates = idx3._compute_owner_updates(data_db)
        monkeypatch.setattr(strain_index, "_ro_snapshot", orig_ro_snap)
        assert updates == [("SP1", "alice", "LIB1")]

    # 4d. StrainGenotypeIndex(":memory:") initializes schema cleanly
    with strain_index.StrainGenotypeIndex(":memory:") as mem_idx:
        assert mem_idx.count() == 0
        mem_idx.upsert(strain_id="M1", organism="Salmonella", species="SEN", mlst_st="ST19")
        assert mem_idx.count() == 1
        assert mem_idx.get_sample("M1") is not None


# ---------------------------------------------------------------------------
# W13-S04-5: sample_summary.py path/symlink confinement & N/A fallback
# ---------------------------------------------------------------------------


def test_w13_s04_5_sample_summary_confinement_flat_aliases_and_na_fallback(
    tmp_path: Path,
) -> None:
    res = tmp_path / "results"
    res.mkdir()

    # 5a. Invalid/traversal sample IDs rejected by summary_path and fail-closed on readers
    outside_trav = res / "../evil/report/../evil_summary.json"
    outside_trav.parent.mkdir(parents=True, exist_ok=True)
    outside_trav.write_text('{"escaped": true}', encoding="utf-8")

    for bad_id in ("../evil", "/etc/passwd", "a/b", "a\\b", ".", "..", "", "S1\x00"):
        with pytest.raises(ValueError, match="sample_id"):
            sample_summary.summary_path(res, bad_id)
        assert sample_summary.read_summary(res, bad_id) is None
        assert sample_summary.sample_status(res, bad_id) == "not-started"
        assert all(not v for v in sample_summary.sample_steps(res, bad_id).values())

    # 5b. Escaping directory symlink, file symlink, and symlink loop blocked
    ext_dir = tmp_path / "ext_sample"
    (ext_dir / "report").mkdir(parents=True)
    (ext_dir / "report" / "S_ESC_summary.json").write_text('{"secret": 1}', encoding="utf-8")
    (ext_dir / "assembly").mkdir(parents=True)
    (ext_dir / "assembly" / "contigs.fasta").write_text(">c\nACGT\n", encoding="utf-8")
    (res / "S_ESC").symlink_to(ext_dir)
    assert sample_summary.read_summary(res, "S_ESC") is None
    assert sample_summary.sample_status(res, "S_ESC") == "not-started"
    assert all(not v for v in sample_summary.sample_steps(res, "S_ESC").values())

    # File-level symlink escape inside real sample directory
    file_esc_rep = res / "S_FESC" / "report"
    file_esc_rep.mkdir(parents=True)
    outside_json = tmp_path / "outside.json"
    outside_json.write_text('{"leaked": true}', encoding="utf-8")
    (file_esc_rep / "S_FESC_summary.json").symlink_to(outside_json)
    assert sample_summary.read_summary(res, "S_FESC") is None
    assert sample_summary.sample_status(res, "S_FESC") == "not-started"

    # Symlink loop must not crash
    (res / "S_LOOP").symlink_to("S_LOOP")
    assert sample_summary.read_summary(res, "S_LOOP") is None
    assert sample_summary.sample_status(res, "S_LOOP") == "not-started"
    assert all(not v for v in sample_summary.sample_steps(res, "S_LOOP").values())

    # 5c. Positive control: valid intra-results_dir flat alias works cleanly
    run_sample = res / "runs" / "task-1" / "S_OK"
    (run_sample / "report").mkdir(parents=True)
    (run_sample / "report" / "S_OK_summary.json").write_text(
        json.dumps({"sample": "S_OK"}), encoding="utf-8"
    )
    (run_sample / "assembly").mkdir(parents=True)
    (run_sample / "assembly" / "contigs.fasta").write_text(">c1\nACGT\n", encoding="utf-8")
    (res / "S_OK").symlink_to(Path("runs") / "task-1" / "S_OK")
    assert sample_summary.read_summary(res, "S_OK") == {"sample": "S_OK"}
    assert sample_summary.sample_status(res, "S_OK") == "completed"
    steps = sample_summary.sample_steps(res, "S_OK")
    assert steps["report"] is True and steps["assembly"] is True
    classified = sample_summary.classify_samples(res, ["S_OK", "S_ESC", "../evil"])
    assert list(classified["done"]) == ["S_OK"]
    assert classified["not_started"] == ["S_ESC", "../evil"]

    # 5d. "N/A" / "-" placeholders fall back to verdict / sistr without breaking Unknown
    assert sample_summary.summary_fields(
        {
            "steps": {
                "species": {"species": "N/A", "verdict": "Salmonella"},
                "serotype": {"value": "N/A", "sistr": "Typhimurium"},
            }
        }
    ) == {"species": "Salmonella", "mlst_st": "N/A", "serotype": "Typhimurium"}
    assert sample_summary.summary_fields(
        {
            "steps": {
                "species": {"species": "-", "verdict": "Escherichia coli"},
                "serotype": {"value": " - ", "sistr": "O157:H7"},
            }
        }
    ) == {"species": "Escherichia coli", "mlst_st": "N/A", "serotype": "O157:H7"}
    assert sample_summary.summary_fields({"steps": {"species": "Unknown"}}) == {
        "species": "Unknown",
        "mlst_st": "N/A",
        "serotype": "N/A",
    }
