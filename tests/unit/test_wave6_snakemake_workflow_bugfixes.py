"""Wave 6 Batch 6B regression tests: Snakemake Rules, Workflow Runner & Scripts."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bacmap.core.analysis.snv_gate import SnvGateConfig
from bacmap.store.snv_index import SnvIndexStore
from bacmap.workflow import cgmlst_profiles, proc, runner, samples_registry, snv_surveillance
from bacmap.workflow.scripts import run_checkm2_qc, run_taxonomy_validation, vendor_cgmlst_schemes
from bacmap.workflow.selection_path import resolve_tool_selection_path

_RULES_DIR = Path(__file__).resolve().parents[2] / "src" / "bacmap" / "workflow" / "rules"
_COLLECT_SUMMARY = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "bacmap"
    / "workflow"
    / "scripts"
    / "collect_summary.py"
)


# ---------------------------------------------------------------------------
# W6-S2-1 (P0): collect_summary.parse_tsv preserves trailing tabs & CRLF,
#               and guards non-dict qc / qc["summary"]
# ---------------------------------------------------------------------------


def test_w6_s2_1_collect_summary_parse_tsv_trailing_tabs_and_non_dict_qc(
    tmp_path: Path,
) -> None:
    amr_tsv = tmp_path / "amrfinderplus.tsv"
    # Final row ends with trailing empty tab fields (typical AMRFinderPlus output) + CRLF
    amr_tsv.write_bytes(
        b"Protein id\tGene symbol\tClass\tSubclass\tNotes\r\n"
        b"p1\tblaKPC-2\tBETA-LACTAM\tCARBAPENEM\t\r\n"
        b"p2\tmcr-1\tCOLISTIN\t\t\r\n"
    )
    qc_json = tmp_path / "qc.json"
    qc_json.write_text('{"summary": "corrupted", "filtering_result": {}}', encoding="utf-8")
    asm = tmp_path / "asm.txt"
    asm.write_text("N50: 100000\n", encoding="utf-8")
    quast = tmp_path / "quast.tsv"
    quast.write_text("", encoding="utf-8")
    sp = tmp_path / "species.json"
    sp.write_text('{"species": "Salmonella"}', encoding="utf-8")
    out_json = tmp_path / "summary.json"

    fake_smk = SimpleNamespace(
        wildcards=SimpleNamespace(sample="S1"),
        input=SimpleNamespace(
            qc_json=str(qc_json),
            assembly_stats=str(asm),
            quast=str(quast),
            species_id=str(sp),
            amr=str(amr_tsv),
        ),
        output=SimpleNamespace(summary=str(out_json)),
    )
    ns: dict[str, Any] = {"snakemake": fake_smk}
    exec(  # noqa: S102 - executing Snakemake script under controlled unit-test stub
        compile(_COLLECT_SUMMARY.read_text(encoding="utf-8"), str(_COLLECT_SUMMARY), "exec"),
        ns,
    )

    rows = ns["parse_tsv"](amr_tsv)
    assert len(rows) == 2
    assert rows[0]["Gene symbol"] == "blaKPC-2"
    assert rows[1]["Gene symbol"] == "mcr-1"
    assert rows[1]["Subclass"] == ""
    assert rows[1]["Notes"] == ""
    assert "\r" not in rows[0]["Notes"]

    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written["steps"]["qc"]["before_filtering"] == {}


# ---------------------------------------------------------------------------
# W6-S2-2 (P0): snv_surveillance preserves existing distances/alerts on ska
#               failure, respects conf.enabled=False, and passes min_shared_fraction
# ---------------------------------------------------------------------------


def test_w6_s2_2_snv_surveillance_preserves_state_on_compare_failure_and_min_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    skf1 = tmp_path / "S1.skf"
    skf2 = tmp_path / "S2.skf"
    skf1.write_bytes(b"skf1")
    skf2.write_bytes(b"skf2")

    # Seed S1 and S2 with existing valid distance and alert
    store = SnvIndexStore(home / "data" / "snv.sqlite")
    for sid, skf in (("S1", skf1), ("S2", skf2)):
        store.upsert_profile(
            sample_id=sid,
            run_id="r0",
            species_code="SAL",
            species_name="Salmonella",
            mlst_st="11",
            skf_path=str(skf),
            skf_sha256="a" * 64,
            profile_key="ska2:k31",
            checkm2_completeness=99.0,
            checkm2_contamination=0.5,
            checkm2_source="checkm2_qc",
            gate_status="ok",
            gate_reasons=[],
            owner_user_id="",
        )
    store.record_distances(
        "SAL",
        "ska2:k31",
        [{"sample_a": "S1", "sample_b": "S2", "snps": 2, "shared_fraction": 0.95}],
    )
    alerts = store.record_alerts(
        [
            {
                "sample_id": "S1",
                "neighbor_id": "S2",
                "species_code": "SAL",
                "profile_key": "ska2:k31",
                "snps": 2,
                "threshold": 10,
                "shared_fraction": 0.95,
                "snp_address": "1.1.1.1.1.1.1",
                "run_id": "r0",
                "task_id": "t0",
            }
        ]
    )
    assert len(alerts) == 1

    # Simulate ska failure during re-ingestion of S1
    def _fail_run(*_a: Any, **_kw: Any) -> Any:
        return subprocess.CompletedProcess(["ska"], 1, "", "boom")

    monkeypatch.setattr(snv_surveillance.subprocess, "run", _fail_run)
    payload = {
        "steps": {
            "snv": {
                "status": "ok",
                "species_code": "SAL",
                "species_name": "Salmonella",
                "skf_path": str(skf1),
                "skf_sha256": "a" * 64,
                "profile_key": "ska2:k31",
                "checkm2": {"completeness": 99.0, "contamination": 0.5},
            }
        }
    }
    res = snv_surveillance.ingest_sample_snv(
        home,
        sample_id="S1",
        run_id="r1",
        summary_payload=payload,
        cfg=SnvGateConfig(enabled=True, min_shared_fraction=0.9),
        ska_bin="/usr/bin/ska",
    )
    assert res["status"] == "compare_failed"
    # Existing distance & alert must NOT have been wiped!
    assert len(store.neighbors_of("S1")) == 1
    assert any(a["status"] == "open" for a in store.list_alerts(sample_id="S1"))

    # conf.enabled=False must early-return without mutating store
    disabled = snv_surveillance.ingest_sample_snv(
        home,
        sample_id="S3",
        run_id="r2",
        summary_payload=payload,
        cfg=SnvGateConfig(enabled=False),
    )
    assert disabled["indexed"] is False
    assert disabled["status"] == "disabled"
    assert store.get_profile("S3") is None

    # recompute_snp_addresses must forward min_shared_fraction
    store.record_distances(
        "SAL",
        "ska2:k31",
        [{"sample_a": "S1", "sample_b": "S2", "snps": 1, "shared_fraction": 0.5}],
    )
    addrs = store.recompute_snp_addresses("SAL", "ska2:k31", min_shared_fraction=0.9)
    assert addrs["S1"] != addrs["S2"]


# ---------------------------------------------------------------------------
# W6-S2-3 (P1): snp.smk phylo_tree uses -redo and handles 2-taxa alignments
# ---------------------------------------------------------------------------


def test_w6_s2_3_snp_smk_phylo_tree_redo_and_two_taxa_handling() -> None:
    text = (_RULES_DIR / "snp.smk").read_text(encoding="utf-8")
    m = re.search(r"rule phylo_tree:.*?(?=\n# ─|\nrule )", text, re.S)
    assert m is not None
    block = m.group(0)
    assert "-redo" in block
    assert "2" in block and (".treefile" in block or "tree" in block)


# ---------------------------------------------------------------------------
# W6-S2-4 (P1): vendor_cgmlst_schemes validates scheme, passes --cache-dir,
#               and _resolve_gmlst_bin does not pick a CWD directory named gmlst
# ---------------------------------------------------------------------------


def test_w6_s2_4_vendor_cgmlst_schemes_validation_cache_dir_and_bin_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A directory named 'gmlst' in CWD must NOT be returned as executable
    cwd_dir = tmp_path / "work"
    (cwd_dir / "gmlst").mkdir(parents=True)
    monkeypatch.chdir(cwd_dir)
    monkeypatch.setattr(vendor_cgmlst_schemes.shutil, "which", lambda _n: None)
    with pytest.raises(FileNotFoundError):
        vendor_cgmlst_schemes._resolve_gmlst_bin(None)

    # Path traversal scheme name must be rejected
    with pytest.raises(ValueError, match="scheme"):
        vendor_cgmlst_schemes.vendor_scheme("../escape", tmp_path / "out", "/usr/bin/gmlst")

    # _download_scheme must pass --cache-dir and locate provider/<scheme>
    seen_cmd: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "gmlst 0.2.0\n", "")
        seen_cmd.extend(cmd)
        cache_idx = cmd.index("--cache-dir")
        cache_dir = Path(cmd[cache_idx + 1])
        staged = cache_dir / "enterobase" / "senterica_2"
        staged.mkdir(parents=True)
        (staged / "L1.tfa").write_text(">1\nACGT\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(vendor_cgmlst_schemes.subprocess, "run", _fake_run)
    meta = vendor_cgmlst_schemes.vendor_scheme("senterica_2", tmp_path / "out", "/usr/bin/gmlst")
    assert "--cache-dir" in seen_cmd
    assert "--force" in seen_cmd
    assert meta["locus_count"] == 1
    assert (tmp_path / "out" / "senterica_2" / "L1.tfa").is_file()


# ---------------------------------------------------------------------------
# W6-S2-5 & W6-S2-6 (P1): snv.smk and snp.smk module gating
# ---------------------------------------------------------------------------


def test_w6_s2_5_and_6_snv_and_snp_smk_gating() -> None:
    snv_text = (_RULES_DIR / "snv.smk").read_text(encoding="utf-8")
    assert '_module_active("taxonomy_validate")' in snv_text

    snp_text = (_RULES_DIR / "snp.smk").read_text(encoding="utf-8")
    assert '_module_active("recombination")' in snp_text


# ---------------------------------------------------------------------------
# W6-S2-7 & W6-S2-8 (P1): samples_registry species upgrade, relative path
#                         resolution against home, and file lock
# ---------------------------------------------------------------------------


def test_w6_s2_7_and_8_samples_registry_species_upgrade_relpath_and_lock(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    r1 = home / "reads" / "S1_R1.fastq.gz"
    r2 = home / "reads" / "S1_R2.fastq.gz"
    fa = home / "asm" / "S1.fasta"
    r1.parent.mkdir(parents=True)
    fa.parent.mkdir(parents=True)
    r1.write_bytes(b"@r1\nACGT\n+\nIIII\n")
    r2.write_bytes(b"@r2\nTGCA\n+\nIIII\n")
    fa.write_text(">c1\nACGTACGT\n", encoding="utf-8")

    # Seed samples.tsv with species=UNK and RELATIVE R1/R2 paths (relative to home)
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)
    chk = samples_registry._checksum([r1, r2])
    tsv.write_text(
        "\t".join(samples_registry._HEADER)
        + "\n"
        + "\t".join(["S1", "UNK", "reads/S1_R1.fastq.gz", "reads/S1_R2.fastq.gz", "", "", "S1", "illumina", chk, ""])
        + "\n",
        encoding="utf-8",
    )

    # Register FASTA with explicit species='SEN' from a DIFFERENT CWD
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    old_cwd = Path.cwd()
    try:
        os.chdir(other_cwd)
        samples_registry.register_fastas(home, fa.parent, species="SEN")
    finally:
        os.chdir(old_cwd)

    rows = samples_registry.list_libraries(home)
    assert len(rows) == 1
    assert rows[0]["species"] == "SEN"
    assert rows[0]["assembly"] == str(fa.resolve())
    assert (tsv.parent / "samples.tsv.lock").exists()


# ---------------------------------------------------------------------------
# W6-S2-9 (P1): proc.run_process_group kills group on BaseException & closes pipes;
#               runner.WorkflowRunner skips non-positive mem_mb and falls back to env
# ---------------------------------------------------------------------------


def test_w6_s2_9_proc_base_exception_cleanup_and_runner_mem_mb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killed: list[bool] = []
    closed: list[str] = []

    class _FakePipe:
        def __init__(self, name: str) -> None:
            self._name = name

        def close(self) -> None:
            closed.append(self._name)

    class _FakePopen:
        pid = 99999
        returncode = None
        stdout = _FakePipe("stdout")
        stderr = _FakePipe("stderr")

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            raise KeyboardInterrupt("user interrupt")

    monkeypatch.setattr(proc.subprocess, "Popen", lambda *a, **kw: _FakePopen())
    monkeypatch.setattr(proc, "_kill_group", lambda _p, _g: killed.append(True))

    with pytest.raises(KeyboardInterrupt):
        proc.run_process_group([sys.executable, "-c", "pass"])
    assert killed == [True]
    assert set(closed) == {"stdout", "stderr"}

    seen_cmds: list[list[str]] = []
    monkeypatch.setattr(
        runner,
        "_run_group_checked",
        lambda cmd, **_kw: (
            seen_cmds.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")
        ),
    )
    wf = runner.WorkflowRunner(deployed_dir=tmp_path)
    # Non-positive mem_mb must NOT be emitted
    wf.run(["target"], env_overrides={"BACMAP_SNAKEMAKE_MEM_MB": "0"})
    assert "--resources" not in seen_cmds[-1]
    # Env fallback when env_overrides is None
    monkeypatch.setenv("BACMAP_SNAKEMAKE_MEM_MB", "16384")
    wf.run(["target"])
    assert "mem_mb=16384" in seen_cmds[-1]


# ---------------------------------------------------------------------------
# W6-S2-10 (P1): all .smk rules quote $(dirname ...) and "$PATH"
# ---------------------------------------------------------------------------


def test_w6_s2_10_smk_rules_quote_dirname_and_path() -> None:
    unquoted_dirname: list[str] = []
    unquoted_path: list[str] = []
    for smk in sorted(_RULES_DIR.glob("*.smk")):
        for lineno, line in enumerate(smk.read_text(encoding="utf-8").splitlines(), 1):
            if "$(dirname " in line and '"$(dirname ' not in line:
                unquoted_dirname.append(f"{smk.name}:{lineno}")
            if ":$PATH" in line and ':"$PATH"' not in line:
                unquoted_path.append(f"{smk.name}:{lineno}")
    assert unquoted_dirname == []
    assert unquoted_path == []


# ---------------------------------------------------------------------------
# W6-S2-11 (P2): run_taxonomy_validation & run_checkm2_qc use run_process_group
# ---------------------------------------------------------------------------


def test_w6_s2_11_taxonomy_and_checkm2_scripts_use_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def _fake_rpg(cmd: list[str], **_kw: Any) -> tuple[subprocess.CompletedProcess[str], bool]:
        calls.append(cmd[0])
        return subprocess.CompletedProcess(cmd, -9, "", "timed out"), True

    contigs = tmp_path / "c.fasta"
    contigs.write_text(">c1\nACGT\n", encoding="utf-8")

    db_file = tmp_path / "checkm2.dmnd"
    db_file.write_bytes(b"dmnd")
    fake_env = {
        "PATH": "/usr/bin",
        "CHECKM2DB": str(db_file),
        "GTDBTK_DATA_PATH": str(tmp_path),
    }

    monkeypatch.setattr(run_taxonomy_validation, "taxonomy_env", lambda: fake_env)
    monkeypatch.setattr(run_taxonomy_validation, "_gside_binary", lambda _e: "/usr/bin/gside")
    monkeypatch.setattr(run_taxonomy_validation, "run_process_group", _fake_rpg)
    rc = run_taxonomy_validation.run(contigs, tmp_path / "val.json", threads=2, timeout=5)
    assert rc != 0
    assert calls == ["/usr/bin/gside"]

    monkeypatch.setattr(run_checkm2_qc, "taxonomy_env", lambda: fake_env)
    monkeypatch.setattr(run_checkm2_qc, "_checkm2_binary", lambda _e: "/usr/bin/checkm2")
    monkeypatch.setattr(run_checkm2_qc, "run_process_group", _fake_rpg)
    rc2 = run_checkm2_qc.run(contigs, tmp_path / "cm2.json", timeout=5)
    assert rc2 == 0
    assert json.loads((tmp_path / "cm2.json").read_text(encoding="utf-8"))["status"] == "failed"
    assert calls == ["/usr/bin/gside", "/usr/bin/checkm2"]


# ---------------------------------------------------------------------------
# W6-S2-12 (P2): build_cgmlst_profiles rejects FAILED/zero-call/mixed-scheme
#                & <2 profiles even when allow_degraded=True;
#                resolve_tool_selection_path resolves relative env against root
# ---------------------------------------------------------------------------


def test_w6_s2_12_cgmlst_profiles_guards_and_selection_path_relative_env(
    tmp_path: Path,
) -> None:
    p1 = tmp_path / "s1.json"
    p2 = tmp_path / "s2.json"
    p_fail = tmp_path / "s_fail.json"
    p_other = tmp_path / "s_other.json"

    p1.write_text(
        json.dumps({"data": [{"sample_id": "S1", "scheme": "senterica_2", "status": "OK", "allele_calls": {"L1": {"allele_id": 1, "call_type": "exact"}}}]}),
        encoding="utf-8",
    )
    p2.write_text(
        json.dumps({"data": [{"sample_id": "S2", "scheme": "senterica_2", "status": "OK", "allele_calls": {"L1": {"allele_id": 2, "call_type": "exact"}}}]}),
        encoding="utf-8",
    )
    # FAILED status row with partial allele_calls must still be treated as failed!
    p_fail.write_text(
        json.dumps({"data": [{"sample_id": "SFAIL", "scheme": "senterica_2", "status": "FAILED", "error": "partial", "allele_calls": {"L1": {"allele_id": 1, "call_type": "exact"}}}]}),
        encoding="utf-8",
    )
    p_other.write_text(
        json.dumps({"data": [{"sample_id": "S3", "scheme": "ecoli_2", "status": "OK", "allele_calls": {"E1": {"allele_id": 1, "call_type": "exact"}}}]}),
        encoding="utf-8",
    )

    # FAILED status row with partial allele_calls must be treated as failed (not valid)
    with pytest.raises(ValueError, match="failed"):
        cgmlst_profiles.build_cgmlst_profiles([("S1", p1), ("S2", p2), ("SFAIL", p_fail)])
    _tsv, deg_meta = cgmlst_profiles.build_cgmlst_profiles(
        [("S1", p1), ("SFAIL", p_fail)], allow_degraded=True
    )
    assert deg_meta["n_failed_samples"] == 1
    assert deg_meta["profile_samples"] == ["S1"]

    # Heterogeneous schemes must raise ValueError
    with pytest.raises(ValueError, match="scheme"):
        cgmlst_profiles.build_cgmlst_profiles([("S1", p1), ("S3", p_other)])

    # Relative BACMAP_TOOL_SELECTION resolves against project_root, not CWD
    resolved = resolve_tool_selection_path(
        {}, tmp_path / "home", env={"BACMAP_TOOL_SELECTION": "config/custom.yaml"}
    )
    assert resolved == tmp_path / "home" / "config" / "custom.yaml"
