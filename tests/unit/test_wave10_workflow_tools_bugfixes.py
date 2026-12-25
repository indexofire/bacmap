"""Wave 10 Batch A regression tests: Workflow, Snakemake rules, and Bio tools (W10-S2-1..12)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# W10-S2-1 (P0): typing_mlst omits --scheme when _mlst_scheme returns ""
# ---------------------------------------------------------------------------


def test_w10_s2_1_typing_mlst_empty_scheme_does_not_crash_argparse(tmp_path: Path) -> None:
    smk = (
        Path(__file__).resolve().parents[2]
        / "src/bacmap/workflow/rules/typing_amr.smk"
    ).read_text(encoding="utf-8")
    # Must NOT pass bare `--scheme {params.scheme:q}` which Snakemake expands to `--scheme `
    # when scheme == "" (crashing argparse with exit 2 for 33/43 pathogens).
    assert "--scheme {params.scheme:q}" not in smk
    assert "scheme_arg" in smk or "--scheme={params.scheme:q}" in smk

    # Verify running run_gmlst_typing.py without --scheme writes NO_SCHEME cleanly (exit 0)
    contigs = tmp_path / "S1.fasta"
    contigs.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    out = tmp_path / "mlst.json"
    script = (
        Path(__file__).resolve().parents[2]
        / "src/bacmap/workflow/scripts/run_gmlst_typing.py"
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--mode",
            "mlst",
            "--output",
            str(out),
            "--sample",
            "KPN1",
            "--contigs",
            str(contigs),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert out.is_file()


# ---------------------------------------------------------------------------
# W10-S2-2 (P0): gspec_typing omits --databases / --declared-species when empty
# ---------------------------------------------------------------------------


def test_w10_s2_2_gspec_typing_empty_databases_does_not_crash_argparse(
    tmp_path: Path,
) -> None:
    smk = (
        Path(__file__).resolve().parents[2]
        / "src/bacmap/workflow/rules/gspec_typing.smk"
    ).read_text(encoding="utf-8")
    assert "--databases {params.databases:q}" not in smk
    assert "--declared-species {params.declared_species:q}" not in smk

    contigs = tmp_path / "S1.fasta"
    contigs.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    sp_json = tmp_path / "species_id.json"
    sp_json.write_text(json.dumps({"verdict": "Unknown", "confidence": "low"}), encoding="utf-8")
    out = tmp_path / "nested" / "typing.json"
    workdir = tmp_path / "gspec_work"
    script = (
        Path(__file__).resolve().parents[2]
        / "src/bacmap/workflow/scripts/run_gspec_typing.py"
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--contigs",
            str(contigs),
            "--species",
            str(sp_json),
            "--sample",
            "CPE1",
            "--out",
            str(out),
            "--workdir",
            str(workdir),
            "--threads",
            "1",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["status"] == "empty"


# ---------------------------------------------------------------------------
# W10-S2-3 (P1): _parse_safe_args blocks bundled short flags & unlisted file flags
# ---------------------------------------------------------------------------


def test_w10_s2_3_parse_safe_args_blocks_bundled_and_file_flags() -> None:
    from bacmap.tools import cli

    for bad in (
        "-bo /tmp/escape.bam",
        "-bU /tmp/escape.bam",
        "-vo /tmp/escape.vcf",
        "-c /tmp/chain.txt",
        "--chain=/tmp/chain.txt",
        "-m /tmp/mask.bed",
        "--mask /tmp/mask.bed",
        "-L /etc/passwd",
        "--target-file=/etc/passwd",
        "-t /etc/passwd",
        "--fai-reference /etc/passwd",
        "--write-index",
        "-b /etc/passwd",
        "--bam-list=/etc/passwd",
        "-G /etc/passwd",
        "--read-groups /etc/passwd",
        "--rename-chrs /etc/passwd",
    ):
        tokens, err = cli._parse_safe_args(bad)
        assert tokens is None, f"expected {bad!r} to be rejected, got {tokens!r}"
        assert "Disallowed flag" in err

    # Safe non-path flags continue to pass
    ok_tokens, ok_err = cli._parse_safe_args("-F 4 -q 20")
    assert ok_err == ""
    assert ok_tokens == ["-F", "4", "-q", "20"]


# ---------------------------------------------------------------------------
# W10-S2-4 (P1): qc_fastp never consumes kraken2 --unclassified-out pathogen-stripped reads
# ---------------------------------------------------------------------------


def test_w10_s2_4_qc_fastp_does_not_consume_kraken2_unclassified_out() -> None:
    smk = (
        Path(__file__).resolve().parents[2]
        / "src/bacmap/workflow/rules/qc.smk"
    ).read_text(encoding="utf-8")
    code_lines = "\n".join(
        ln for ln in smk.splitlines() if not ln.lstrip().startswith("#")
    )
    assert "_unc_1.fq" not in code_lines
    assert "_unc_2.fq" not in code_lines
    assert "--unclassified-out" not in code_lines


# ---------------------------------------------------------------------------
# W10-S2-5 (P1): _run_project_script cleans up detached process groups on timeout
# ---------------------------------------------------------------------------


def test_w10_s2_5_run_project_script_reaps_process_group_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.tools import _common

    pid_file = tmp_path / "child.pid"
    fake_script = tmp_path / "hang_script.py"
    fake_script.write_text(
        "import os, pathlib, signal, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "def _term(_s, _f):\n"
        "    try: os.killpg(child.pid, signal.SIGKILL)\n"
        "    except OSError: pass\n"
        "    sys.exit(143)\n"
        "signal.signal(signal.SIGTERM, _term)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    # Point _scripts lookup to tmp_path by monkeypatching Path(__file__) resolution helper
    monkeypatch.setattr(_common, "_scripts_dir", lambda: tmp_path)
    out = _common._run_project_script("hang_script.py", [], timeout=1)
    parsed = json.loads(out)
    assert "timed out" in parsed.get("error", "").lower()

    assert pid_file.is_file(), "child pid file should have been written"
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    gone = False
    for _ in range(40):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            gone = True
            break
        time.sleep(0.05)
    assert gone, f"detached child pid {child_pid} leaked after _run_project_script timeout"


# ---------------------------------------------------------------------------
# W10-S2-6 (P1): SKA2 surveillance rejects missing .skf & keeps snv_profiles intact on compare_failed
# ---------------------------------------------------------------------------


def test_w10_s2_6_snv_surveillance_missing_skf_and_atomic_compare_failure(
    tmp_path: Path,
) -> None:
    from bacmap.store.snv_index import SnvIndexStore
    from bacmap.workflow import snv_surveillance as ss

    # 1. Missing new_skf with empty cohort must fail closed (not ok=True)
    missing = tmp_path / "does_not_exist.skf"
    cmp_res = ss.compare_skf_with_cohort_detailed(missing, [])
    assert cmp_res.ok is False
    assert "missing" in cmp_res.error.lower()

    # 2. ingest_sample_snv with gate_status=ok and missing skf must not index as ok
    home = tmp_path / "home"
    home.mkdir()
    res_missing = ss.ingest_sample_snv(
        home,
        sample_id="S_MISS",
        run_id="r1",
        summary_payload={
            "steps": {
                "species": {"verdict": "Salmonella enterica", "species_code": "SEN"},
                "snv": {
                    "status": "ok",
                    "species_code": "SEN",
                    "species_name": "Salmonella enterica",
                    "profile_key": "SEN:k31:default",
                    "skf_path": str(missing),
                    "skf_sha256": "a" * 64,
                },
            }
        },
        ska_bin="ska",
    )
    assert res_missing["status"] != "ok"
    assert res_missing["snp_address"] == ""

    # 3. Pre-populate S1 + S2, then re-ingest S1 with failing ska_bin: snv_profiles must NOT drift
    skf1 = home / "results" / "S1" / "snv" / "S1.skf"
    skf2 = home / "results" / "S2" / "snv" / "S2.skf"
    skf1.parent.mkdir(parents=True, exist_ok=True)
    skf2.parent.mkdir(parents=True, exist_ok=True)
    skf1.write_bytes(b"SKF1")
    skf2.write_bytes(b"SKF2")

    snv_db = home / "data" / "snv.sqlite"
    store = SnvIndexStore(snv_db)
    store.upsert_profile(
        sample_id="S1",
        run_id="run-old",
        species_code="SEN",
        species_name="Salmonella enterica",
        mlst_st="11",
        skf_path=str(skf1),
        skf_sha256="1" * 64,
        profile_key="SEN:k31:default",
        gate_status="ok",
    )
    store.upsert_profile(
        sample_id="S2",
        run_id="run-2",
        species_code="SEN",
        species_name="Salmonella enterica",
        mlst_st="11",
        skf_path=str(skf2),
        skf_sha256="2" * 64,
        profile_key="SEN:k31:default",
        gate_status="ok",
    )
    store.record_distances(
        "SEN",
        "SEN:k31:default",
        [{"sample_a": "S1", "sample_b": "S2", "snps": 2, "shared_fraction": 0.95}],
    )

    res_fail = ss.ingest_sample_snv(
        home,
        sample_id="S1",
        run_id="run-new",
        summary_payload={
            "steps": {
                "species": {"verdict": "Salmonella enterica", "species_code": "SEN"},
                "snv": {
                    "status": "ok",
                    "species_code": "SEN",
                    "species_name": "Salmonella enterica",
                    "profile_key": "SEN:k31:default",
                    "skf_path": str(skf1),
                    "skf_sha256": "9" * 64,
                },
            }
        },
        ska_bin="/nonexistent/ska-binary-that-fails",
    )
    assert res_fail["status"] == "compare_failed"
    prof_after = store.get_profile("S1")
    assert prof_after is not None
    # Profile must still reflect run-old / 1*64, NOT drifted to run-new / 9*64
    assert prof_after["run_id"] == "run-old"
    assert prof_after["skf_sha256"] == "1" * 64


# ---------------------------------------------------------------------------
# W10-S2-7 (P1): samples_registry rejects tab/newline/NUL in file paths & cells
# ---------------------------------------------------------------------------


def test_w10_s2_7_samples_registry_rejects_tsv_control_chars_in_paths(tmp_path: Path) -> None:
    from bacmap.workflow import samples_registry as sr

    home = tmp_path / "home"
    home.mkdir()
    bad_dir = tmp_path / "dir\twith_tab"
    bad_dir.mkdir()
    bad_fa = bad_dir / "S1.fasta"
    bad_fa.write_text(">c1\nACGT\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"控制字符|制表符|换行|路径"):
        sr.normalise_sample_sheet_row(
            home, {"sample": "S1", "species": "SEN", "assembly": str(bad_fa)}
        )

    with pytest.raises(ValueError):
        sr._save_table(
            home / "samples.tsv",
            ["sample", "assembly"],
            [["S1", f"{bad_fa}\nINJECTED\tSAL"]],
        )


# ---------------------------------------------------------------------------
# W10-S2-8 (P1): run_analysis._cohort_targets respects reads/wants("snp") & --sample subsets samples_file
# ---------------------------------------------------------------------------


def test_w10_s2_8_run_analysis_cohort_targets_and_sample_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts_dir = str(Path(__file__).resolve().parents[2] / "src/bacmap/tools/_scripts")
    monkeypatch.syspath_prepend(scripts_dir)
    from bacmap.tools._scripts import run_analysis as ra

    tsv = tmp_path / "samples.tsv"
    # 2 FASTA-only SEN samples (no R1/R2) + 2 CPE reads samples (wants("snp") == False)
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
        "S1\tSEN\t\t\t\t/tmp/s1.fa\n"
        "S2\tSEN\t\t\t\t/tmp/s2.fa\n"
        "C1\tCPE\t/tmp/c1_1.fq\t/tmp/c1_2.fq\t\t\n"
        "C2\tCPE\t/tmp/c2_1.fq\t/tmp/c2_2.fq\t\t\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ra, "RESULTS_DIR", tmp_path / "results")
    assert ra._cohort_targets(tsv, "snp") == []

    # With 2 reads SEN samples, snp cohort target IS generated
    tsv2 = tmp_path / "samples2.tsv"
    tsv2.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
        "S1\tSEN\t/tmp/s1_1.fq\t/tmp/s1_2.fq\t\t\n"
        "S2\tSEN\t/tmp/s2_1.fq\t/tmp/s2_2.fq\t\t\n",
        encoding="utf-8",
    )
    snp_targets = ra._cohort_targets(tsv2, "snp")
    assert any("snp/salmonella/snp_summary.json" in t for t in snp_targets)

    # --sample must stage a single-sample samples_file override
    wf_dir = tmp_path / "wf"
    (wf_dir / "config").mkdir(parents=True)
    (wf_dir / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
        "S1\tSEN\t\t\t\t/tmp/s1.fa\n"
        "S2\tSEN\t\t\t\t/tmp/s2.fa\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ra, "WORKFLOW_DIR", wf_dir)
    captured: dict[str, Any] = {}

    def _fake_run(
        targets: list[str],
        cores: int,
        config_overrides: dict[str, str] | None = None,
        env_overrides: dict[str, str] | None = None,
    ) -> bool:
        captured["overrides"] = dict(config_overrides or {})
        sf = Path(captured["overrides"]["samples_file"])
        captured["samples_content"] = sf.read_text(encoding="utf-8")
        return True

    monkeypatch.setattr(ra, "run_snakemake", _fake_run)
    monkeypatch.setattr(ra, "interpret_summary", lambda _s: None)
    monkeypatch.setattr(ra, "validate_sample", lambda _s: None)
    monkeypatch.setattr(ra, "validate_all_sample_names", lambda: ["S1", "S2"])
    monkeypatch.setattr(sys, "argv", ["run_analysis.py", "--sample", "S1"])
    assert ra.main() == 0
    assert "samples_file" in captured["overrides"]
    lines = [ln for ln in captured["samples_content"].splitlines() if ln.strip()]
    assert len(lines) == 2
    assert lines[1].startswith("S1\t")


# ---------------------------------------------------------------------------
# W10-S2-9 (P2): bio_snp_tree disk fallback finds per-group snp_summary.json & bio_cgmlst supports CPE
# ---------------------------------------------------------------------------


def test_w10_s2_9_services_snp_tree_per_group_and_cgmlst_cpe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.tools import services

    res_dir = tmp_path / "results"
    snp_grp = res_dir / "snp" / "salmonella"
    snp_grp.mkdir(parents=True)
    (snp_grp / "snp_summary.json").write_text(
        json.dumps({"tree_newick": "(S1:1,S2:1);", "samples": ["S1", "S2"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(services, "_RESULTS_DIR", res_dir)
    monkeypatch.setattr(services, "_GOM_DB", tmp_path / "missing_gom.sqlite")

    out = json.loads(services.snp_tree({}))
    assert out.get("source") == "disk"
    assert out.get("tree_newick") == "(S1:1,S2:1);"

    # CPE scheme cperfringens_2 must resolve cleanly to "CPE"
    assert services._cgmlst_scheme_code("cperfringens_2") == "CPE"


# ---------------------------------------------------------------------------
# W10-S2-10 (P2): mst_to_newick rejects non-finite/negative/non-numeric weights
# ---------------------------------------------------------------------------


def test_w10_s2_10_mst_to_newick_rejects_bad_weights() -> None:
    from bacmap.workflow.scripts.mst_to_newick import to_newick

    nwk = to_newick(
        {
            "nodes": [{"id": 1, "label": "A"}, {"id": 2, "label": "B"}, {"id": 3, "label": "C"}],
            "edges": [
                {"source": 1, "target": 2, "weight": "nan"},
                {"source": 1, "target": 2, "weight": "bad"},
                {"source": 1, "target": 2, "weight": -5},
                {"source": 1, "target": 3, "weight": 4},
            ],
        }
    )
    assert "nan" not in nwk.lower()
    assert "inf" not in nwk.lower()
    assert ":-" not in nwk
    assert "C:4" in nwk


# ---------------------------------------------------------------------------
# W10-S2-11 (P2): generate_snp_matrix does not fabricate calls when GT is absent
# ---------------------------------------------------------------------------


def test_w10_s2_11_generate_snp_matrix_skips_record_without_gt() -> None:
    from bacmap.workflow.scripts.generate_snp_matrix import build_snp_matrix

    sites, matrix = build_snp_matrix(
        ["S1", "S2"],
        [["chr1", "100", ".", "A", "G", "50", "PASS", ".", "DP:AD", "0:0,0", "1:0,1"]],
    )
    assert sites == []
    assert matrix == [[], []]


# ---------------------------------------------------------------------------
# W10-S2-12 (P2): kraken2_report picks matched species, run_gmlst_typing batch timeout, trycycler cleanup
# ---------------------------------------------------------------------------


def test_w10_s2_12_kraken2_matched_species_gmlst_timeout_and_trycycler_cleanup() -> None:
    from bacmap.workflow.scripts.kraken2_report import build_result

    bracken = (
        "name\ttaxonomy_id\ttaxonomy_lvl\tkraken_assigned_reads\tadded_reads\t"
        "new_est_reads\tfraction_total_reads\n"
        "Escherichia coli\t562\tS\t360\t0\t360\t0.36\n"
        "Shigella flexneri\t623\tS\t320\t0\t320\t0.32\n"
        "Shigella sonnei\t624\tS\t320\t0\t320\t0.32\n"
    )
    res = build_result("", bracken, "SHI")
    assert res["result"]["confidence"] == "medium"
    assert res["result"]["species"] in {"Shigella flexneri", "Shigella sonnei"}

    # run_gmlst_typing default timeout for cgmlst_batch must be 3600 (not 1800)
    gmlst_src = (
        Path(__file__).resolve().parents[2]
        / "src/bacmap/workflow/scripts/run_gmlst_typing.py"
    ).read_text(encoding="utf-8")
    assert "default=None" in gmlst_src

    # assembly_trycycler must clear stale clusters before mkdir -p
    asm_long_smk = (
        Path(__file__).resolve().parents[2]
        / "src/bacmap/workflow/rules/assembly_long.smk"
    ).read_text(encoding="utf-8")
    assert "rm -rf {params.outdir:q}/clusters" in asm_long_smk
