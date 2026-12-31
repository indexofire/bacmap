"""Wave 13 regression tests (S05, S06, S07)."""

from __future__ import annotations

import ast
import contextlib
import gzip
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
import types
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

import bacmap as _s05_bacmap
from bacmap.core.analysis.assembly_qc import summary_metrics
from bacmap.core.analysis.snv_gate import SnvGateConfig
from bacmap.store import runs as runs_store
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    ObjectType,
)
from bacmap.store.isolates import IsolateService
from bacmap.store.snv_index import SnvIndexStore
from bacmap.store.specimens import SpecimenService
from bacmap.tools import _common, cli, models, pipeline, registry, seq, services, tool_catalog
from bacmap.workflow import proc, progress, samples_registry, snp_pipeline, snv_surveillance
from bacmap.workflow import runner as wf_runner
from bacmap.workflow import trace_exchange as _s07_te

# ==========================================================================
# Slice S05
# ==========================================================================

_S05_CANDIDATE_ROOT = Path(__file__).resolve().parents[2]
_S05_REPO_ROOT = (
    _S05_CANDIDATE_ROOT
    if (_S05_CANDIDATE_ROOT / "src" / "bacmap").is_dir()
    else Path(_s05_bacmap.__file__).resolve().parents[2]
)
_S05_WORKFLOW_DIR = _S05_REPO_ROOT / "src" / "bacmap" / "workflow"
_S05_SCRIPTS_COMMON = _S05_REPO_ROOT / "src" / "bacmap" / "tools" / "_scripts" / "_common.py"


def _s05_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` exists and is not already a zombie."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("State:"):
                return not line.split(":", 1)[1].strip().startswith("Z")
    except OSError:
        return False
    return True


def _s05_make_bam(target_bam: Path, rg_sm: str, seq_bp: int = 10) -> None:
    sam = target_bam.with_suffix(".sam")
    bases = ("ACGT" * ((seq_bp // 4) + 1))[:seq_bp]
    quals = "I" * seq_bp
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n"
        f"@SQ\tSN:contig_alpha_0001\tLN:{max(100, seq_bp)}\n"
        f"@RG\tID:rg1\tSM:{rg_sm}\n"
        f"r1\t0\tcontig_alpha_0001\t1\t60\t{seq_bp}M\t*\t0\t0\t{bases}\t{quals}\tRG:Z:rg1\n",
        encoding="utf-8",
    )
    subprocess.run(["samtools", "view", "-bS", "-o", str(target_bam), str(sam)], check=True)
    subprocess.run(["samtools", "index", str(target_bam)], check=True)


def _s05_load_scripts_common() -> Any:
    spec = importlib.util.spec_from_file_location("_s05_scripts_common", str(_S05_SCRIPTS_COMMON))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# W13-S05-1: cli.py URI / @FILE / --alt / None confinement & FIFO output
# ---------------------------------------------------------------------------


def test_w13_s05_1_cli_uri_atfile_alt_and_fifo_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if any(shutil.which(b) is None for b in ("bgzip", "tabix", "samtools", "bcftools")):
        pytest.skip("bgzip/tabix/samtools/bcftools not available on PATH")
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    vcf_ok = allowed / "ok.vcf.gz"
    vcf_secret = outside / "secret.vcf.gz"
    for p, pos, vid in (
        (vcf_ok, 10, "PUBLIC_ID"),
        (vcf_secret, 20, "TOP_SECRET_PATIENT_999"),
    ):
        raw = p.with_suffix("")
        raw.write_text(
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=contig_alpha_0001,length=100>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            f"contig_alpha_0001\t{pos}\t{vid}\tA\tG\t50\tPASS\t.\n",
            encoding="utf-8",
        )
        subprocess.run(["bgzip", "-f", str(raw)], check=True)
        subprocess.run(["tabix", "-p", "vcf", str(p)], check=True)

    bam_ok = allowed / "ok.bam"
    bam_secret = outside / "secret.bam"
    _s05_make_bam(bam_ok, "PUBLIC_SAMPLE")
    _s05_make_bam(bam_secret, "SECRET_PATIENT_HEADER_888")
    ref = allowed / "ref.fa"
    ref.write_text(">contig_alpha_0001\n" + "ACGTACGTAC" * 10 + "\n", encoding="utf-8")

    secret_ids = outside / "secret_ids.txt"
    secret_ids.write_text("PUBLIC_ID\n", encoding="utf-8")

    fifo = allowed / "out.fifo"
    os.mkfifo(fifo)

    monkeypatch.setenv("BACMAP_TOOL_ALLOWED_ROOTS", str(allowed))

    # 1. samtools view --header-only file:// outside allowed root must be rejected
    r_sam = json.loads(
        cli.samtools_op(
            {
                "operation": "view",
                "input": str(bam_ok),
                "extra_args": f"--header-only file://{bam_secret}",
            }
        )
    )
    assert "error" in r_sam
    assert "SECRET_PATIENT_HEADER_888" not in json.dumps(r_sam)

    # 2. bcftools mpileup -B file:// outside allowed root must be rejected
    mp_out = allowed / "mp.vcf"
    r_mp = json.loads(
        cli.variant(
            {
                "operation": "mpileup_call",
                "input": str(bam_ok),
                "reference": str(ref),
                "output": str(mp_out),
                "extra_args": f"-B file://{bam_secret}",
            }
        )
    )
    assert "error" in r_mp
    assert not mp_out.exists()

    # 3. bcftools query -u file:// outside allowed root must be rejected
    r_q = json.loads(
        cli.variant(
            {
                "operation": "query",
                "input": str(vcf_ok),
                "query": "%ID\n",
                "extra_args": f"-u file://{vcf_secret}",
            }
        )
    )
    assert "error" in r_q

    # 4. bcftools filter @FILE in filter_expr and -i/@FILE in extra_args must be rejected
    filt_out = allowed / "filt.vcf"
    r_f = json.loads(
        cli.variant(
            {
                "operation": "filter",
                "input": str(vcf_ok),
                "output": str(filt_out),
                "filter_expr": f"ID=@{secret_ids}",
            }
        )
    )
    assert "error" in r_f
    assert not filt_out.exists()

    for bad in (
        "-u http://127.0.0.1:9999/exfil.vcf",
        "-u https://example.invalid/x.bam",
        "-u ftp://example.invalid/x.bam",
        "-u file:///etc/passwd",
        "--alt alt.fa",
        "-i ID=@/etc/passwd",
        "--include=ID=@/etc/passwd",
        "-e @/etc/passwd",
        "-r ~root/.ssh/id_rsa",
        "-r ^/etc/passwd",
        "-r RG:/etc/passwd",
    ):
        tokens, err = cli._parse_safe_args(bad)
        assert tokens is None and err, f"expected rejection for {bad!r}"

    # Legitimate expressions and options remain allowed
    for good in (
        "-F 4",
        "-q 20",
        "-i 'INFO/DP>10 && QUAL>=30'",
        "-e 'FMT/DP<5'",
        "--regions contig_alpha_0001:1-50",
        "-@ 4",
    ):
        tokens, err = cli._parse_safe_args(good)
        assert tokens is not None and not err, f"unexpected rejection for {good!r}: {err}"

    # Valid filter_expr still succeeds on real bcftools
    r_ok_filt = json.loads(
        cli.variant(
            {
                "operation": "filter",
                "input": str(vcf_ok),
                "output": str(filt_out),
                "filter_expr": "QUAL>30",
            }
        )
    )
    assert "error" not in r_ok_filt, r_ok_filt
    assert r_ok_filt["filtered_variants"] == 1

    # 5. _validate_output_file rejects FIFO while preserving "is a directory" message
    fifo_p, fifo_err = _common._validate_output_file(str(fifo), label="output")
    assert fifo_p is None and "not a regular file" in fifo_err
    dir_p, dir_err = _common._validate_output_file(str(allowed), label="output")
    assert dir_p is None and "is a directory" in dir_err

    # 6. cli.align handles extra_args=None cleanly without stringifying to "None"
    captured: dict[str, Any] = {}

    class _FakeMapper:
        @classmethod
        def map(cls, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {"aligner": "minimap2", "output_bam": kwargs["out_bam"]}

    monkeypatch.setattr("bacmap.core.engine.ReadMapper", _FakeMapper)
    r_align = json.loads(
        cli.align(
            {
                "aligner": "minimap2",
                "reference": str(ref),
                "reads": [str(ref)],
                "output_bam": str(allowed / "out.bam"),
                "extra_args": None,
            }
        )
    )
    assert "error" not in r_align, r_align
    assert "extra_args" not in captured


# ---------------------------------------------------------------------------
# W13-S05-2: bio_seq_stats histogram_bins DoS bound & seq.py param validation
# ---------------------------------------------------------------------------


def test_w13_s05_2_seq_stats_histogram_bound_and_seq_param_validation(tmp_path: Path) -> None:
    fa = tmp_path / "tiny.fa"
    fa.write_text(">s1\nACGT\n>s2\nACGTACGT\n", encoding="utf-8")
    fq = tmp_path / "tiny.fastq"
    fq.write_text("@r1\nACGT\n+\nIIII\n@r2\nTTTT\n+\nIIII\n", encoding="utf-8")

    # 1. Pydantic model and handler both enforce MAX_HISTOGRAM_BINS
    with pytest.raises(ValidationError):
        models.BioSeqStatsInput.model_validate(
            {"file": str(fa), "histogram_bins": models.MAX_HISTOGRAM_BINS + 1}
        )
    r_huge = json.loads(
        seq.seq_stats({"file": str(fa), "histogram_bins": models.MAX_HISTOGRAM_BINS + 1})
    )
    assert "error" in r_huge

    # 2. Explicit None defaults cleanly; 0 / bool rejected with clean error
    r_none_ok = json.loads(seq.seq_stats({"file": str(fa), "format": None, "histogram_bins": None}))
    assert "error" not in r_none_ok, r_none_ok
    assert r_none_ok["format"] == "fasta"
    assert r_none_ok["record_count"] == 2

    for bad_bins in (0, -5, True):
        r_bad = json.loads(seq.seq_stats({"file": str(fa), "histogram_bins": bad_bins}))
        assert "error" in r_bad and "ZeroDivisionError" not in r_bad["error"]

    # 3. fastq_qc surfaces missing / control-char adapter_file & validates sample_reads
    r_missing_ad = json.loads(
        seq.fastq_qc({"files": [str(fq)], "adapter_file": str(tmp_path / "missing.fa")})
    )
    assert "error" in r_missing_ad

    r_ctrl_ad = json.loads(
        seq.fastq_qc({"files": [str(fq)], "adapter_file": "bad\nadapter.fa"})
    )
    assert "error" in r_ctrl_ad

    r_neg_sr = json.loads(seq.fastq_qc({"files": [str(fq)], "sample_reads": -1}))
    assert "error" in r_neg_sr

    r_none_sr = json.loads(seq.fastq_qc({"files": [str(fq)], "sample_reads": None}))
    assert "error" not in r_none_sr and r_none_sr["files"][0]["reads_sampled"] == 2

    # 4. seq_ops validates window / k / top / min_orf_len / frame
    r_win0 = json.loads(seq.seq_ops({"operation": "gc_skew", "sequence": "ACGT", "window": 0}))
    assert "error" in r_win0 and "window" in r_win0["error"]

    r_win_none = json.loads(
        seq.seq_ops({"operation": "gc_skew", "sequence": "ACGT", "window": None})
    )
    assert "error" not in r_win_none and r_win_none["window_size"] == 1000

    r_k_none = json.loads(
        seq.seq_ops({"operation": "kmer_count", "sequence": "ACGTACGT", "k": None, "top": None})
    )
    assert "error" not in r_k_none and r_k_none["k"] == 3

    r_orf_none = json.loads(
        seq.seq_ops(
            {"operation": "find_orfs", "sequence": "ATGAAATAA", "min_orf_len": None}
        )
    )
    assert "error" not in r_orf_none

    r_frame_none = json.loads(
        seq.seq_ops({"operation": "translate", "sequence": "ATGAAATAG", "frame": None})
    )
    assert "error" not in r_frame_none and r_frame_none["protein"] == "MK*"


# ---------------------------------------------------------------------------
# W13-S05-3: D0 path leak & symlink escape, CLI option injection, gene_scan, manifest probe
# ---------------------------------------------------------------------------


def test_w13_s05_3_d0_redaction_symlink_option_injection_and_gene_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "secret_host_home"
    cfg = home / "config"
    cfg.mkdir(parents=True)
    sel_file = cfg / "tool_selection.yaml"
    sel_file.write_text("schema: [unterminated\n", encoding="utf-8")

    monkeypatch.setattr(tool_catalog, "_config", types.SimpleNamespace(BACMAP_HOME=home))

    # 1. D0 tool_selection_options never leaks host path or raw file lines on SelectionError
    raw_err = tool_catalog.tool_selection_options(
        {"tool": "gspec", "selection_path": str(sel_file)}
    )
    err_obj = json.loads(raw_err)
    assert "error" in err_obj
    assert str(home) not in raw_err
    assert str(tmp_path) not in raw_err
    assert "[unterminated" not in raw_err

    # 2. _restrict_selection_path blocks symlink pointing outside $BACMAP_HOME
    outside_yaml = tmp_path / "outside.yaml"
    outside_yaml.write_text("schema: bacmap.tool_selection/1\n", encoding="utf-8")
    sel_file.unlink()
    sel_file.symlink_to(outside_yaml)
    with pytest.raises(tool_catalog.SelectionError):
        tool_catalog._restrict_selection_path(str(outside_yaml))
    with pytest.raises(tool_catalog.SelectionError):
        tool_catalog._restrict_selection_path(str(sel_file))

    # 3. fetch_gmlst_scheme & fetch_gmlst_schemes reject option-like values
    called_cmds: list[list[str]] = []
    monkeypatch.setattr(
        tool_catalog.shutil, "which", lambda name: "/usr/bin/gmlst" if name == "gmlst" else None
    )
    monkeypatch.setattr(
        tool_catalog.subprocess,
        "run",
        lambda cmd, **kw: called_cmds.append(cmd)
        or types.SimpleNamespace(returncode=0, stdout="{}", stderr=""),
    )
    assert tool_catalog.fetch_gmlst_scheme("--help") is None
    assert tool_catalog.fetch_gmlst_scheme("-f") is None
    assert tool_catalog.fetch_gmlst_schemes(name_pattern="--help") == {}
    assert called_cmds == []

    # 4. pipeline.gene_scan rejects '.' / '..' and normalizes None thresholds
    contigs = tmp_path / "contigs.fa"
    contigs.write_text(">c1\nACGT\n", encoding="utf-8")
    gspec_cmds: list[list[str]] = []
    monkeypatch.setattr(
        pipeline.subprocess,
        "run",
        lambda cmd, **kw: gspec_cmds.append(cmd)
        or types.SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    for bad_db in (".", ".."):
        r_bad = json.loads(pipeline.gene_scan({"contigs_path": str(contigs), "database": bad_db}))
        assert "invalid database name" in r_bad.get("error", "")
    assert gspec_cmds == []

    r_ok = json.loads(
        pipeline.gene_scan(
            {
                "contigs_path": str(contigs),
                "database": "card",
                "min_identity": None,
                "min_coverage": None,
            }
        )
    )
    assert "error" not in r_ok and len(gspec_cmds) == 1
    assert "None" not in gspec_cmds[0]

    # analyze_pathogen rejects bool / <1 cores and defaults None -> 8
    r_bad_cores = json.loads(pipeline.analyze_pathogen({"sample_id": "S1", "cores": True}))
    assert "invalid cores" in r_bad_cores.get("error", "")
    r_zero_cores = json.loads(pipeline.analyze_pathogen({"sample_id": "S1", "cores": 0}))
    assert "invalid cores" in r_zero_cores.get("error", "")

    # 5. D0 services.list_reference_genomes handles YAMLError, non-dict YAML, and confines out
    bad_home = tmp_path / "bad_home"
    bad_cfg = bad_home / "workflows" / "bacmap" / "config"
    bad_cfg.mkdir(parents=True)
    (bad_cfg / "reference_accessions.yaml").write_text("genomes: [unterminated\n", encoding="utf-8")
    r_yaml = json.loads(services.list_reference_genomes({}, home=bad_home))
    assert r_yaml.get("error", "").startswith("manifest parse failed:")

    (bad_cfg / "reference_accessions.yaml").write_text("- not-a-mapping\n", encoding="utf-8")
    r_list = json.loads(services.list_reference_genomes({}, home=bad_home))
    assert r_list.get("error", "").startswith("manifest parse failed:")

    (bad_cfg / "reference_accessions.yaml").write_text(
        "genomes:\n  evil:\n    out: /etc/passwd\n    organism: X\n    accessions: []\n",
        encoding="utf-8",
    )
    r_trav = json.loads(services.list_reference_genomes({}, home=bad_home))
    assert r_trav["genomes"][0]["present"] is False
    assert r_trav["genomes"][0]["out"] == ""


# ---------------------------------------------------------------------------
# W13-S05-4: services.py bio_cgmlst serotype/species, compare_runs, search_samples, _parse_limit
# ---------------------------------------------------------------------------


def test_w13_s05_4_cgmlst_verdict_caveats_compare_runs_and_search_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results_dir = tmp_path / "results"
    data_dir = tmp_path / "data"
    gom_db = tmp_path / "gom.sqlite"
    runs_db = tmp_path / "runs.sqlite"

    ref_dir = data_dir / "reference" / "cgmlst" / "ecoli_2"
    ref_dir.mkdir(parents=True)
    header = "File\tScheme\tST\t" + "\t".join(f"L{i:02d}" for i in range(1, 21))
    row_12 = "REF_12\tecoli_2\t11\t" + "\t".join(["2"] * 12 + ["1"] * 8)
    (ref_dir / "reference_profiles.tsv").write_text(f"{header}\n{row_12}\n", encoding="utf-8")

    loci_all_1 = {f"L{i:02d}": {"allele_id": 1, "call_type": "exact"} for i in range(1, 21)}

    # Sample 1: E. coli O157:H7 at dist 12 -> OUTBREAK (threshold 16)
    s_o157 = results_dir / "EC_O157"
    (s_o157 / "typing").mkdir(parents=True)
    (s_o157 / "report").mkdir(parents=True)
    (s_o157 / "typing" / "cgmlst.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "data": [
                    {
                        "sample_id": "EC_O157",
                        "scheme": "ecoli_2",
                        "st": "11",
                        "allele_calls": loci_all_1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (s_o157 / "report" / "EC_O157_summary.json").write_text(
        json.dumps(
            {
                "sample": "EC_O157",
                "steps": {
                    "species": {"species": "Escherichia_coli"},
                    "serotype": {"value": "O157:H7", "antigen_formula": "O157:H7"},
                },
            }
        ),
        encoding="utf-8",
    )

    # Sample 2: Shigella sonnei sharing ecoli_2 -> emits S. sonnei HC5/HC10 caveat
    s_sonnei = results_dir / "SH_SONNEI"
    (s_sonnei / "typing").mkdir(parents=True)
    (s_sonnei / "report").mkdir(parents=True)
    (s_sonnei / "typing" / "cgmlst.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "data": [
                    {
                        "sample_id": "SH_SONNEI",
                        "scheme": "ecoli_2",
                        "st": "152",
                        "allele_calls": loci_all_1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (s_sonnei / "report" / "SH_SONNEI_summary.json").write_text(
        json.dumps(
            {
                "sample": "SH_SONNEI",
                "steps": {
                    "species": {"species": "Shigella_sonnei"},
                    "serotype": {"value": "Shigella sonnei"},
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(services, "_RESULTS_DIR", results_dir)
    monkeypatch.setattr(services, "_DATA_DIR", data_dir)
    monkeypatch.setattr(services, "_DEPLOYED_WORKFLOWS_DIR", _S05_WORKFLOW_DIR)
    monkeypatch.setattr(services, "_GOM_DB", gom_db)
    monkeypatch.setattr(services, "_RUNS_DB", runs_db)

    r_o157 = json.loads(services.cgmlst_traceback({"sample_id": "EC_O157"}))
    assert r_o157["verdict"] == "outbreak"
    assert r_o157["nearest"][0]["distance"] == 12

    r_sonnei = json.loads(services.cgmlst_traceback({"sample_id": "SH_SONNEI"}))
    assert any("S. sonnei" in c for c in r_sonnei["caveats"])

    # compare_runs must not be shadowed by a newer secondary ANALYSIS object sharing run_id
    wf_tmp = tmp_path / "wf"
    (wf_tmp / "config").mkdir(parents=True)
    (wf_tmp / "config" / "config.yaml").write_text("threads: 4\n", encoding="utf-8")
    monkeypatch.setattr(runs_store, "probe_tool_versions", lambda tools: {"snakemake": "9"})
    r1 = runs_store.create_run(
        workflow="bacmap", workflow_dir=wf_tmp, strain_ids=["S1"], input_files=[], db_path=runs_db
    )
    r2 = runs_store.create_run(
        workflow="bacmap", workflow_dir=wf_tmp, strain_ids=["S1"], input_files=[], db_path=runs_db
    )
    t0 = datetime.now(UTC)
    with GenomeObjectService(gom_db) as gos:
        gos.create(
            GenomeObject(
                object_id=f"analysis:S1:{r1.run_id}",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=t0,
                created_by="test",
                payload={
                    "analysis_type": "sample_analysis",
                    "run_id": r1.run_id,
                    "summary": {"serotype": "Typhimurium"},
                },
                pipeline_version="t",
                tool_versions={"workflow": "t"},
                strain_id="S1",
            )
        )
        gos.create(
            GenomeObject(
                object_id=f"analysis:S1:{r2.run_id}",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=t0 + timedelta(seconds=1),
                created_by="test",
                payload={
                    "analysis_type": "sample_analysis",
                    "run_id": r2.run_id,
                    "summary": {"serotype": "Typhimurium"},
                },
                pipeline_version="t",
                tool_versions={"workflow": "t"},
                strain_id="S1",
            )
        )
        gos.create(
            GenomeObject(
                object_id=f"cgmlst_profile:S1:{r2.run_id}",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=t0 + timedelta(seconds=2),
                created_by="test",
                payload={
                    "analysis_type": "cgmlst_profile",
                    "run_id": r2.run_id,
                    "scheme": "senterica_2",
                    "n_loci": 20,
                    "alleles": {},
                },
                pipeline_version="t",
                tool_versions={"workflow": "t"},
                strain_id="S1",
            )
        )

    r_cmp = json.loads(
        services.compare_runs({"sample_id": "S1", "run_a": r1.run_id, "run_b": r2.run_id})
    )
    assert r_cmp["verdict"] == "IDENTICAL"
    assert r_cmp["summary_a_found"] is True
    assert r_cmp["summary_b_found"] is True

    # search_samples tolerates explicit None optional filters; _parse_limit rejects bool/Inf
    r_search = json.loads(
        services.search_samples(
            {"query": "Typhimurium", "serotype": None, "mlst_st": None, "limit": None}
        )
    )
    assert "error" not in r_search, r_search
    assert services._parse_limit({"limit": True}, default=50) == 50
    assert services._parse_limit({"limit": float("inf")}, default=50) == 50
    assert services._parse_limit({"limit": float("nan")}, default=50) == 50


# ---------------------------------------------------------------------------
# W13-S05-5: _run_cmd pgrp cleanup, samtools_op full output, BLAST cache/FASTA, download_database
# ---------------------------------------------------------------------------


def test_w13_s05_5_run_cmd_pgrp_cleanup_and_samtools_full_lines(tmp_path: Path) -> None:
    if shutil.which("samtools") is None:
        pytest.skip("samtools not available on PATH")
    # 1. _run_cmd kills SIGTERM-ignoring grandchild in process group on timeout
    pid_file = tmp_path / "gc.pid"
    parent_script = (
        "import os, signal, subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', "
        "\"import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)\"])\n"
        f"while not os.path.exists({str(pid_file)!r}): time.sleep(0.02)\n"
        "time.sleep(60)\n"
    )
    gc_pid = 0
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            _common._run_cmd([sys.executable, "-c", parent_script], timeout=1)
        assert pid_file.is_file()
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while _s05_pid_alive(gc_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _s05_pid_alive(gc_pid), "grandchild survived _run_cmd timeout"
    finally:
        if gc_pid and _s05_pid_alive(gc_pid):
            os.kill(gc_pid, signal.SIGKILL)

    # 2. samtools_op depth on 1000 bp (>8 KB) preserves exact line 0 and stdout_lines == 1000
    bam = tmp_path / "long.bam"
    _s05_make_bam(bam, "S1", seq_bp=1000)
    r_depth = json.loads(cli.samtools_op({"operation": "depth", "input": str(bam)}))
    assert "error" not in r_depth, r_depth
    assert r_depth["stdout_lines"] == 1000
    assert r_depth["stdout"].splitlines()[0] == "contig_alpha_0001\t1\t1"


def test_w13_s05_5_blast_stale_db_fasta_query_and_download_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. BLAST rebuilds stale DB, keeps FASTA header, and handles None expect/max_hits
    subj = tmp_path / "subj.fa"
    subj.write_text(">old_seq\n" + "ACGT" * 20 + "\n", encoding="utf-8")
    db_marker = tmp_path / "subj.fa.blastdb.nhr"
    db_marker.write_text("", encoding="utf-8")
    old_ts = subj.stat().st_mtime - 10
    os.utime(db_marker, (old_ts, old_ts))

    calls: list[list[str]] = []
    written_queries: list[str] = []
    monkeypatch.setattr(cli, "_which_or_error", lambda cmd: f"/usr/bin/{cmd}")

    def _fake_run(
        cmd: list[str], timeout: int = 3600, max_stdout: int | None = 8000
    ) -> dict[str, Any]:
        calls.append(cmd)
        if "-query" in cmd:
            qp = cmd[cmd.index("-query") + 1]
            written_queries.append(Path(qp).read_text(encoding="utf-8"))
        return {"returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(cli, "_run_cmd", _fake_run)
    r_blast = json.loads(
        cli.blast(
            {
                "mode": "local",
                "query": ">my_header\nACGTACGT\n",
                "database": str(subj),
                "expect": None,
                "max_hits": None,
            }
        )
    )
    assert "error" not in r_blast, r_blast
    assert any("makeblastdb" in c[0] for c in calls), "stale BLAST DB must be rebuilt"
    blast_cmd = next(c for c in calls if "blastn" in c[0])
    assert "None" not in blast_cmd
    assert written_queries == [">my_header\nACGTACGT\n"]

    # 2. _scripts/_common.py download_database safety
    smod = _s05_load_scripts_common()

    with pytest.raises(smod.DatabaseDownloadError):
        smod.download_database("good_db", [], tmp_path / "dest")

    with pytest.raises(smod.DatabaseDownloadError):
        smod.download_database("../escaped", ["https://example.invalid/x"], tmp_path / "dest")

    # _fetch guards URL with '--', rejects leading '-', cleans failed mirror partial bytes
    with pytest.raises(smod.DatabaseDownloadError):
        smod._fetch(["--evil-flag"], tmp_path / "p.bin")

    seen_wget: list[list[str]] = []

    def _fake_wget(cmd: list[str]) -> types.SimpleNamespace:
        seen_wget.append(cmd)
        dest_p = Path(cmd[cmd.index("-O") + 1])
        if len(seen_wget) == 1:
            dest_p.write_bytes(b"CORRUPT_PARTIAL")
            return types.SimpleNamespace(returncode=1)
        assert not dest_p.exists(), "partial file from failed mirror must be removed before retry"
        dest_p.write_bytes(b"GOOD_PAYLOAD")
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(smod.subprocess, "run", _fake_wget)
    payload_file = tmp_path / "payload.bin"
    smod._fetch(["https://m1.invalid/a", "https://m2.invalid/b"], payload_file)
    assert payload_file.read_bytes() == b"GOOD_PAYLOAD"
    assert all("--" in cmd for cmd in seen_wget)

    # Registry call sanity for bio_seq_stats with valid bins
    fa = tmp_path / "ok.fa"
    fa.write_text(">a\nACGT\n>b\nACGTACGT\n", encoding="utf-8")
    spec = registry.get("bio_seq_stats")
    tr = spec.call({"file": str(fa), "histogram_bins": 5})
    assert tr.ok is True and len(tr.data["length_histogram"]) == 5

# ==========================================================================
# Slice S06
# ==========================================================================

def _s06_deploy_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "home"
) -> Path:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
    monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
    wf_runner.deploy()
    return home


def _s06_write_samples(home: Path, rows: list[list[str]]) -> Path:
    header = "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum"
    body = "\n".join("\t".join(r) for r in rows)
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.write_text(header + "\n" + body + "\n", encoding="utf-8")
    return tsv


def _s06_make_fq(path: Path, lengths: list[int]) -> None:
    lines: list[str] = []
    for i, n in enumerate(lengths):
        lines.extend([f"@r{i}", "A" * n, "+", "I" * n])
    path.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))


# ---------------------------------------------------------------------------
# W13-S06-1: Stale outdir cleanup in assembly_unicycler/flye & read-only FASTA
# ---------------------------------------------------------------------------
def test_w13_s06_1_assembly_rules_clean_outdir_and_rebuild_readonly_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("snakemake") is None:
        pytest.skip("snakemake not available on PATH")
    home = _s06_deploy_home(tmp_path, monkeypatch, "s06_1")
    raw = home / "raw"
    raw.mkdir()
    r1 = raw / "HYB1_R1.fastq.gz"
    r2 = raw / "HYB1_R2.fastq.gz"
    lr = raw / "HYB1.fastq.gz"
    _s06_make_fq(r1, [150] * 10)
    _s06_make_fq(r2, [150] * 10)
    _s06_make_fq(lr, [4000] * 10)

    fa = raw / "RO1.fasta"
    fa.write_text(">c1\nACGTACGTACGT\n", encoding="utf-8")
    os.chmod(fa, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)

    _s06_write_samples(
        home,
        [
            ["HYB1", "SAL", str(r1), str(r2), str(lr), "", "HYB1", "ont", ""],
            ["RO1", "SAL", "", "", "", str(fa), "RO1", "asm", ""],
        ],
    )
    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")

    # (a) Both assembly_unicycler and assembly_flye clear outdir before running
    uni_target = str(home / "results" / "HYB1" / "assembly" / "unicycler" / "contigs.fa")
    flye_target = str(home / "results" / "HYB1" / "assembly" / "flye" / "contigs.fa")
    dr_uni = runner.dry_run([uni_target])
    assert dr_uni.returncode == 0, dr_uni.stderr[-1200:]
    uni_cmd = next(
        ln for ln in dr_uni.stdout.splitlines()
        if ln.startswith("Shell command:") and "unicycler " in ln
    )
    assert "rm -rf " in uni_cmd

    dr_flye = runner.dry_run([flye_target])
    assert dr_flye.returncode == 0, dr_flye.stderr[-1200:]
    flye_cmd = next(
        ln for ln in dr_flye.stdout.splitlines()
        if ln.startswith("Shell command:") and "flye " in ln
    )
    assert "rm -rf " in flye_cmd

    # (b) Execute assembly_unicycler with a pre-existing stale 002_depth_filter.gfa:
    # the rule must purge outdir before invoking unicycler so stale graphs cannot be reused.
    qc_dir = home / "results" / "HYB1" / "qc"
    qc_dir.mkdir(parents=True)
    shutil.copy2(r1, qc_dir / "HYB1_clean_R1.fastq.gz")
    shutil.copy2(r2, qc_dir / "HYB1_clean_R2.fastq.gz")
    (qc_dir / "HYB1_fastp.json").write_text("{}", encoding="utf-8")
    (qc_dir / "HYB1_fastp.html").write_text("", encoding="utf-8")

    uni_dir = home / "results" / "HYB1" / "assembly" / "unicycler"
    uni_dir.mkdir(parents=True)
    stale_graph = uni_dir / "002_depth_filter.gfa"
    stale_graph.write_text("H\tVN:Z:1.0\nS\t1\tGCTAGCTA\n", encoding="utf-8")

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_uni = fake_bin / "unicycler"
    fake_uni.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "out=''\n"
        "while [[ $# -gt 0 ]]; do\n"
        "  if [[ \"$1\" == '-o' ]]; then out=\"$2\"; shift 2; else shift; fi\n"
        "done\n"
        "if [[ -e \"$out/002_depth_filter.gfa\" ]]; then\n"
        "  echo 'STALE GRAPH STILL PRESENT' >&2\n"
        "  exit 42\n"
        "fi\n"
        "printf '>fresh_1\\nACGTACGTACGT\\n' > \"$out/assembly.fasta\"\n",
        encoding="utf-8",
    )
    os.chmod(fake_uni, 0o700)
    p_uni = runner.run(
        [uni_target],
        cores=1,
        env_overrides={"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"},
    )
    assert p_uni.returncode == 0, p_uni.stderr[-1200:]
    assert not stale_graph.exists()
    assert ">fresh_1" in Path(uni_target).read_text(encoding="utf-8")

    # (c) contigs_finalize on 0444 archival FASTA produces writable output and rebuilds cleanly
    ro_target = home / "results" / "RO1" / "assembly" / "RO1.fasta"
    p1 = runner.run([str(ro_target)], cores=1)
    assert p1.returncode == 0, p1.stderr[-1200:]
    assert bool(os.stat(ro_target).st_mode & stat.S_IWUSR)
    assert "ACGTACGTACGT" in ro_target.read_text(encoding="utf-8")

    past = os.path.getmtime(ro_target) - 10
    os.utime(ro_target, (past, past))
    os.chmod(fa, 0o644)
    fa.write_text(">c1\nTTTTAAAACCCCGGGG\n", encoding="utf-8")
    os.chmod(fa, 0o444)

    p2 = runner.run([str(ro_target)], cores=1)
    assert p2.returncode == 0, p2.stderr[-1200:]
    assert "TTTTAAAACCCCGGGG" in ro_target.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# W13-S06-2: runner.py mem_budget sync & species.smk GTDB-Tk mem_mb
# ---------------------------------------------------------------------------
def test_w13_s06_2_runner_mem_budget_sync_and_species_gtdbtk_mem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _s06_deploy_home(tmp_path, monkeypatch, "s06_2")
    fa = home / "S1.fasta"
    fa.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    meta = home / "refs" / "gside" / "bac120_metadata.tsv.gz"
    meta.parent.mkdir(parents=True)
    meta.write_bytes(b"")
    _s06_write_samples(home, [["S1", "SAL", "", "", "", str(fa), "S1", "asm", ""]])

    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")
    checkm2_target = str(home / "results" / "S1" / "qc" / "checkm2.json")

    captured: list[tuple[list[str], str | None]] = []
    orig_rpg = wf_runner._run_process_group

    def _spy(cmd: list[str], **kwargs: Any) -> Any:
        env = kwargs.get("env") or {}
        captured.append((list(cmd), env.get("BACMAP_SNAKEMAKE_MEM_MB")))
        return orig_rpg(cmd, **kwargs)

    monkeypatch.setattr(wf_runner, "_run_process_group", _spy)

    # (a1) Inherited env=4096 overridden with "" or "0" must uncap (no --resources)
    monkeypatch.setenv("BACMAP_SNAKEMAKE_MEM_MB", "4096")
    for uncap_val in ("", "0"):
        res = runner.run(
            [checkm2_target, "-n"],
            cores=1,
            env_overrides={"BACMAP_SNAKEMAKE_MEM_MB": uncap_val},
        )
        assert res.returncode == 0, res.stderr[-1200:]
        cmd, child_env = captured[-1]
        assert child_env == uncap_val
        assert "--resources" not in cmd

    # (a2) config_overrides mem_budget_mb=16384 wins over inherited env=4096
    res_hi = runner.run(
        [checkm2_target, "-n"],
        cores=1,
        config_overrides={"mem_budget_mb": "16384"},
    )
    assert res_hi.returncode == 0, res_hi.stderr[-1200:]
    cmd_hi, _ = captured[-1]
    assert "mem_mb=16384" in cmd_hi and "mem_mb=4096" not in cmd_hi

    # (a3) config_overrides mem_budget_mb=4096 without env still enforces --resources
    monkeypatch.delenv("BACMAP_SNAKEMAKE_MEM_MB", raising=False)
    res_lo = runner.run(
        [checkm2_target, "-n"],
        cores=1,
        config_overrides={"mem_budget_mb": "4096"},
    )
    assert res_lo.returncode == 0, res_lo.stderr[-1200:]
    cmd_lo, _ = captured[-1]
    assert "mem_mb=4096" in cmd_lo

    # (b) species_identify mem_mb scales to gtdbtk_mb when GTDB-Tk is in the ladder
    species_target = str(home / "results" / "S1" / "species" / "species_id.json")
    local_cfg = home / "workflows" / "bacmap" / "config" / "config.local.yaml"

    def _species_res_line(env_over: dict[str, str] | None = None) -> str:
        dr = runner.dry_run([species_target], env_overrides=env_over)
        assert dr.returncode == 0, dr.stderr[-1200:]
        lines = dr.stdout.splitlines()
        idx = next(i for i, ln in enumerate(lines) if "rule species_identify:" in ln)
        return next(ln.strip() for ln in lines[idx : idx + 12] if "resources:" in ln)

    local_cfg.write_text("species_mode: marker\nspecies_escalation: false\n", encoding="utf-8")
    assert "mem_mb=2048" in _species_res_line()

    local_cfg.write_text("species_mode: gtdbtk\n", encoding="utf-8")
    assert "mem_mb=65536" in _species_res_line()
    assert "mem_mb=16384" in _species_res_line({"BACMAP_SNAKEMAKE_MEM_MB": "16384"})

    local_cfg.write_text(
        "species_mode: marker\nspecies_escalation: true\nspecies_mode_max: all\n",
        encoding="utf-8",
    )
    assert "mem_mb=65536" in _species_res_line()


# ---------------------------------------------------------------------------
# W13-S06-3: Snakefile manifest fail-closed, deep merge, annotation=False
# ---------------------------------------------------------------------------
def test_w13_s06_3_snakefile_manifest_fail_closed_deep_merge_and_annotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _s06_deploy_home(tmp_path, monkeypatch, "s06_3")
    fa = home / "S1.fasta"
    fa.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    _s06_write_samples(home, [["S1", "SAL", "", "", "", str(fa), "S1", "asm", ""]])

    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")
    summary_target = str(home / "results" / "S1" / "report" / "S1_summary.json")
    ann_target = str(home / "results" / "S1" / "annotation" / "annotation.json")
    eggnog_target = str(
        home / "results" / "S1" / "annotation" / "eggnog" / "S1.emapper.annotations"
    )

    # (a) Missing manifest fails closed instead of silently running full pipeline
    dr_missing = runner.dry_run(
        [summary_target],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": str(home / "missing_manifest.json")},
    )
    assert dr_missing.returncode != 0
    assert "BACMAP_PIPELINE_MANIFEST not found" in (dr_missing.stderr + dr_missing.stdout)

    # (b) Non-dict JSON manifest fails closed
    bad_json = home / "list_manifest.json"
    bad_json.write_text("[]\n", encoding="utf-8")
    dr_bad = runner.dry_run(
        [summary_target],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": str(bad_json)},
    )
    assert dr_bad.returncode != 0
    assert "JSON object" in (dr_bad.stderr + dr_bad.stdout)

    # (c) PROJECT_ROOT-relative manifest resolves and honors enabled_modules
    rel_mf = home / "results" / "min_manifest.json"
    rel_mf.parent.mkdir(parents=True, exist_ok=True)
    rel_mf.write_text(
        json.dumps(
            {
                "enabled_modules": ["input_samples", "assembly", "species", "report"],
                "compiled_config": {"annotation": False},
            }
        ),
        encoding="utf-8",
    )
    dr_rel = runner.dry_run(
        [summary_target],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": "results/min_manifest.json"},
    )
    assert dr_rel.returncode == 0, dr_rel.stderr[-1200:]
    assert "typing_mlst" not in dr_rel.stdout

    # (d) Nested dict merge preserves config.local.yaml eggnog data_dir & iterate=false
    local_cfg = home / "workflows" / "bacmap" / "config" / "config.local.yaml"
    local_cfg.write_text(
        "tools:\n"
        "  annotation:\n"
        "    eggnog:\n"
        "      data_dir: /custom/ssd/eggnog\n"
        "      iterate: false\n",
        encoding="utf-8",
    )
    mf_egg = home / "egg_manifest.json"
    mf_egg.write_text(
        json.dumps(
            {
                "enabled_modules": [
                    "input_samples",
                    "assembly",
                    "species",
                    "annotation",
                    "report",
                ],
                "compiled_config": {
                    "annotation": True,
                    "snv": {"alert_thresholds": {"SAL": 3}},
                    "tools": {
                        "annotation": {
                            "eggnog": {"sensmode": "sensitive"},
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    dr_egg = runner.dry_run(
        [eggnog_target],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": str(mf_egg)},
    )
    assert dr_egg.returncode == 0, dr_egg.stderr[-1200:]
    emapper_cmd = next(
        ln for ln in dr_egg.stdout.splitlines()
        if ln.startswith("Shell command:") and "emapper.py" in ln
    )
    assert "/custom/ssd/eggnog" in emapper_cmd
    assert "--sensmode sensitive" in emapper_cmd
    assert "--dmnd_iterate no" in emapper_cmd

    # (e) compiled_config.annotation=False disables Bakta/eggNOG unless env forces it on
    local_cfg.write_text("{}\n", encoding="utf-8")
    dr_noann = runner.dry_run(
        [ann_target],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": "results/min_manifest.json"},
    )
    assert dr_noann.returncode == 0, dr_noann.stderr[-1200:]
    assert "bakta_annotate" not in dr_noann.stdout
    assert "genome_annotation" in dr_noann.stdout

    # Guardrail: BACMAP_ANNOTATION_ENABLED=1 env still takes precedence in annotation.smk
    dr_env_on = runner.dry_run(
        [ann_target],
        env_overrides={
            "BACMAP_PIPELINE_MANIFEST": "results/min_manifest.json",
            "BACMAP_ANNOTATION_ENABLED": "1",
        },
    )
    assert dr_env_on.returncode == 0, dr_env_on.stderr[-1200:]
    assert "bakta_annotate" in dr_env_on.stdout


# ---------------------------------------------------------------------------
# W13-S06-4: samples_registry UTF-8 BOM preservation & backfill lock TOCTOU
# ---------------------------------------------------------------------------
def test_w13_s06_4_samples_registry_bom_preservation_and_backfill_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _s06_deploy_home(tmp_path, monkeypatch, "s06_4")
    fa_dir = home / "fastas"
    fa_dir.mkdir()
    fa1 = fa_dir / "EXISTING1.fasta"
    fa1.write_text(">c1\nACGTACGT\n", encoding="utf-8")

    # (a) UTF-8 BOM in samples.tsv must not zero out rows or cause wipe on next registration
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.write_bytes(
        b"\xef\xbb\xbf"
        + (
            "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
            f"EXISTING1\tSAL\t\t\t\t{fa1}\tEXISTING1\tasm\t\t\n"
        ).encode()
    )
    libs_before = samples_registry.list_libraries(home)
    assert [row["sample"] for row in libs_before] == ["EXISTING1"]

    fa2_dir = home / "fastas2"
    fa2_dir.mkdir()
    (fa2_dir / "NEW2.fasta").write_text(">c1\nTTTTAAAA\n", encoding="utf-8")
    samples_registry.register_fastas(home, fa2_dir, species="SAL")
    libs_after = [row["sample"] for row in samples_registry.list_libraries(home)]
    assert libs_after == ["EXISTING1", "NEW2"]

    # (b) Concurrent assign_specimens arriving before backfill takes lock is not clobbered
    home2 = _s06_deploy_home(tmp_path, monkeypatch, "s06_4_toc")
    iso_dir = home2 / "iso_fastas"
    iso_dir.mkdir()
    (iso_dir / "ISO1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
    samples_registry.register_fastas(home2, iso_dir, species="SAL")

    dry = samples_registry.backfill_same_name_specimens(home2, dry_run=True)
    assert dry["dry_run"] is True and dry["candidates"] == 1

    orig_lock = samples_registry._samples_table_lock
    interleaved = False

    @contextlib.contextmanager
    def _interleaving_lock(h: Path) -> Iterator[None]:
        nonlocal interleaved
        if not interleaved:
            interleaved = True
            with orig_lock(h):
                db = h / "data" / "bacmap.sqlite"
                with SpecimenService(db) as sp, IsolateService(db) as iso:
                    sp.ensure("REAL_SPEC_001", origin="import")
                    iso.set_specimen("ISO1", "REAL_SPEC_001")
                tsv_p, hdr, rows = samples_registry._load_table(h)
                rows[0][hdr.index("specimen")] = "REAL_SPEC_001"
                samples_registry._save_table(tsv_p, hdr, rows)
        with orig_lock(h):
            yield

    monkeypatch.setattr(samples_registry, "_samples_table_lock", _interleaving_lock)
    res = samples_registry.backfill_same_name_specimens(home2)
    assert res["created"] == 0 and res["linked"] == 0

    with IsolateService(home2 / "data" / "bacmap.sqlite") as iso:
        rec = iso.get("ISO1")
        assert rec is not None and rec["specimen_id"] == "REAL_SPEC_001"
    assert samples_registry.list_libraries(home2)[0]["specimen"] == "REAL_SPEC_001"


# ---------------------------------------------------------------------------
# W13-S06-5: seqkit stats -a -T (N50/GC) & progress.py parser hardening
# ---------------------------------------------------------------------------
def test_w13_s06_5_assembly_stats_n50_gc_and_progress_parsers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("seqkit") is None:
        pytest.skip("seqkit not available on PATH")

    home = _s06_deploy_home(tmp_path, monkeypatch, "s06_5")
    fa = home / "S1.fasta"
    fa.write_text(">c1\n" + "ACGT" * 250 + "\n>c2\n" + "GGCC" * 100 + "\n", encoding="utf-8")
    _s06_write_samples(home, [["S1", "SAL", "", "", "", str(fa), "S1", "asm", ""]])

    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")
    stats_path = home / "results" / "S1" / "assembly" / "assembly_stats.tsv"
    proc = runner.run([str(stats_path)], cores=1)
    assert proc.returncode == 0, proc.stderr[-1200:]

    raw = stats_path.read_text(encoding="utf-8")
    header_cols = raw.splitlines()[0].split("\t")
    # Guardrail: columns 0-7 keep exact positions expected by assembly_qc.py fallback
    assert header_cols[:8] == [
        "file",
        "format",
        "type",
        "num_seqs",
        "sum_len",
        "min_len",
        "avg_len",
        "max_len",
    ]
    assert "N50" in header_cols and "GC(%)" in header_cols

    legacy_metrics = summary_metrics({"assembly": raw})
    assert legacy_metrics["contigs"] == 2
    assert legacy_metrics["genome_size"] == 1400

    parsed = progress.parse_assembly_stats(stats_path)
    assert parsed["contigs"] == 2
    assert parsed["total_length"] == 1400
    assert parsed["n50"] == 1000
    assert parsed["gc_pct"] == pytest.approx(64.29, abs=0.02)

    # (b) parse_species handles dict verdict, direct methods.<m>.species, and empty first method
    p_dict = tmp_path / "sp_dict.json"
    p_dict.write_text(
        json.dumps({"verdict": {"species": "Salmonella enterica", "confidence": "high"}}),
        encoding="utf-8",
    )
    assert progress.parse_species(p_dict) == {"species": "Salmonella enterica"}

    p_empty_first = tmp_path / "sp_empty_first.json"
    p_empty_first.write_text(
        json.dumps(
            {
                "methods": {
                    "marker": {"result": {"species": "   "}},
                    "ani": {"result": {"species": "Salmonella enterica"}},
                }
            }
        ),
        encoding="utf-8",
    )
    assert progress.parse_species(p_empty_first) == {"species": "Salmonella enterica"}

    p_direct = tmp_path / "sp_direct.json"
    p_direct.write_text(
        json.dumps({"methods": {"marker": {"species": "Vibrio parahaemolyticus"}}}),
        encoding="utf-8",
    )
    assert progress.parse_species(p_direct) == {"species": "Vibrio parahaemolyticus"}

    # (c) _num rejects non-finite NaN/Inf/bool and parses scientific notation
    assert progress._num(float("nan")) is None
    assert progress._num(float("inf")) is None
    assert progress._num(float("-inf")) is None
    assert progress._num(True) is None
    assert progress._num("5e6") == 5_000_000.0
    assert progress._num("NaN") is None
    assert progress._num("1e1000") is None

    p_sci = tmp_path / "stats_sci.tsv"
    p_sci.write_text(
        "file\tnum_seqs\tsum_len\tN50\tGC(%)\n"
        "x.fa\t10\t5e6\t100000\tNaN\n",
        encoding="utf-8",
    )
    sci_out = progress.parse_assembly_stats(p_sci)
    assert sci_out == {"contigs": 10, "total_length": 5_000_000, "n50": 100_000}

    p_inf_json = tmp_path / "screen_inf.json"
    p_inf_json.write_text('{"hit_count": Infinity}', encoding="utf-8")
    assert progress.parse_step_result("card", p_inf_json) == {}

    # (d) _MAX_BYTES guard protects parse_assembly_stats and parse_amrfinder
    monkeypatch.setattr(progress, "_MAX_BYTES", 32)
    big_tsv = tmp_path / "big.tsv"
    big_tsv.write_text("col1\tcol2\n" + ("a\tb\n" * 20), encoding="utf-8")
    assert progress.parse_assembly_stats(big_tsv) == {}
    assert progress.parse_amrfinder(big_tsv) == {}

# ==========================================================================
# Slice S07
# ==========================================================================

_S07_REPO_CANDIDATE = Path(__file__).resolve().parents[2]
_S07_SCRIPTS_DIR = (
    _S07_REPO_CANDIDATE / "src" / "bacmap" / "workflow" / "scripts"
    if (_S07_REPO_CANDIDATE / "src" / "bacmap" / "workflow" / "scripts").is_dir()
    else Path(proc.__file__).resolve().parent / "scripts"
)


def _s07_load_script(name: str) -> ModuleType:
    path = _S07_SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_w13_s07_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _s07_write_disk_cgmlst(sample_dir: Path, sample_id: str, scheme: str = "senterica_2") -> None:
    typing_dir = sample_dir / "typing"
    typing_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "gmlst-typing-v1",
        "data": [
            {
                "sample_id": sample_id,
                "scheme": scheme,
                "st": "1",
                "allele_calls": {
                    "L1": {"call_type": "exact", "allele_id": 1},
                    "L2": {"call_type": "exact", "allele_id": 2},
                },
            }
        ],
    }
    (typing_dir / "cgmlst.json").write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------------------
# W13-S07-1: CheckM2 RED-QC, species hard-conflict & fallback SKF integrity
# ---------------------------------------------------------------------------


def test_w13_s07_1_red_qc_and_species_conflict_blocked_across_snv_and_trace(
    tmp_path: Path,
) -> None:
    home = tmp_path

    # 1) RED genome arriving with run_ska2_build status="skipped_gate" must be stored as
    # blocked_genome_qc_red and backfill CheckM2 metrics from steps.checkm2 when absent on snv.
    red_summary: dict[str, Any] = {
        "sample": "S_RED",
        "qc_blocked": True,
        "genome_qc": {
            "status": "red",
            "label": "质控未通过",
            "blocks_downstream": True,
            "completeness": 70.0,
            "contamination": 30.0,
        },
        "steps": {
            "checkm2": {"status": "ok", "completeness": 70.0, "contamination": 30.0},
            "species": {"species": "Salmonella enterica", "confidence": "high"},
            "snv": {
                "status": "skipped_gate",
                "species_code": "SEN",
                "species_name": "Salmonella enterica",
                "reasons": ["checkm2_completeness_low"],
            },
        },
    }
    res_ingest = snv_surveillance.ingest_sample_snv(
        home,
        sample_id="S_RED",
        run_id="r1",
        summary_payload=red_summary,
        cfg=SnvGateConfig(),
    )
    assert res_ingest["status"] == "blocked_genome_qc_red"
    store = SnvIndexStore(home / "data" / "snv.sqlite")
    prof_red = store.get_profile("S_RED")
    assert prof_red is not None
    assert prof_red["gate_status"] == "blocked_genome_qc_red"
    assert prof_red["checkm2_completeness"] == pytest.approx(70.0)
    assert prof_red["checkm2_contamination"] == pytest.approx(30.0)

    # 2) Trace export and local cgMLST compare must both reject S_RED even without qc/checkm2.json
    _s07_write_disk_cgmlst(home / "results" / "S_RED", "S_RED")
    with pytest.raises(ValueError, match="CheckM2 genome QC"):
        _s07_te.export_trace_bundle(home, "S_RED", include_skf=False)
    assert _s07_te._iter_local_cgmlst_profiles(home, "senterica_2") == []

    # 3) Legacy snv.sqlite row with gate_status="skipped_gate" + RED metrics is ALSO blocked
    store.upsert_profile(
        sample_id="S_RED_LEGACY",
        species_code="SEN",
        species_name="Salmonella enterica",
        checkm2_completeness=68.0,
        checkm2_contamination=25.0,
        gate_status="skipped_gate",
    )
    _s07_write_disk_cgmlst(home / "results" / "S_RED_LEGACY", "S_RED_LEGACY")
    with pytest.raises(ValueError, match="CheckM2 genome QC"):
        _s07_te.export_trace_bundle(home, "S_RED_LEGACY", include_skf=False)
    assert _s07_te._iter_local_cgmlst_profiles(home, "senterica_2") == []

    # 4) YELLOW CheckM2 (cont=19%, comp=99%) still exports cgMLST-only bundle cleanly
    store.upsert_profile(
        sample_id="S_YELLOW",
        species_code="SEN",
        species_name="Salmonella enterica",
        checkm2_completeness=99.0,
        checkm2_contamination=19.0,
        gate_status="skipped_gate",
    )
    _s07_write_disk_cgmlst(home / "results" / "S_YELLOW", "S_YELLOW")
    exported_yellow = _s07_te.export_trace_bundle(home, "S_YELLOW", include_skf=True)
    assert exported_yellow["manifest"]["modalities"]["cgmlst"]["included"] is True
    assert exported_yellow["manifest"]["modalities"]["skf"]["included"] is False

    # 5) species/species_id.json hard_conflict (without summary JSON) blocks SKF export & peer use
    s_conf = home / "results" / "S_CONF"
    (s_conf / "species").mkdir(parents=True)
    (s_conf / "snv").mkdir(parents=True)
    skf_conf = s_conf / "snv" / "S_CONF.skf"
    skf_conf.write_bytes(b"FAKE-SKF-CONF")
    (s_conf / "snv" / "ska_status.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "species_code": "ECO",
                "species_name": "Escherichia coli",
                "profile_key": "ska2:0.3.7:k31:fasta",
                "kmer_size": 31,
                "skf_path": str(skf_conf),
            }
        ),
        encoding="utf-8",
    )
    (s_conf / "species" / "species_id.json").write_text(
        json.dumps(
            {
                "species": "Escherichia coli",
                "conflict_level": "hard_conflict",
                "gside_raw": {
                    "verdict": {"species": "Escherichia coli", "basis": ["ani"]},
                    "methods": {
                        "marker": {"species": "Salmonella enterica", "confidence": "high"},
                        "ani": {"result": {"species": "Escherichia coli", "confidence": "high"}},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot export trace bundle"):
        _s07_te.export_trace_bundle(home, "S_CONF", include_cgmlst=False, include_skf=True)

    store.upsert_profile(
        sample_id="S_CONF",
        species_code="ECO",
        species_name="Escherichia coli",
        skf_path=str(skf_conf),
        profile_key="ska2:0.3.7:k31:fasta",
        gate_status="ok",
    )
    peers, _live = _s07_te._collect_local_snv_peers(
        home, home / "data" / "snv.sqlite", "ECO", "ska2:0.3.7:k31:fasta"
    )
    assert [p["sample_id"] for p in peers] == []


def test_w13_s07_1_resolve_skf_traversal_sha256_dedup_and_nan_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path

    # 1) Traversal sample_id must never resolve a file outside home/results
    (home / "escape").mkdir()
    (home / "escape" / "escape.skf").write_bytes(b"OUTSIDE-RESULTS")
    assert snv_surveillance.resolve_live_skf_path(home, "../escape", "") is None

    # 2) Stale fallback .skf rejected on 64-hex mismatch; matching/synthetic passes
    old_bytes = b"RUN1-OLD-GENOME"
    old_sha = hashlib.sha256(old_bytes).hexdigest()
    new_sha = hashlib.sha256(b"RUN2-NEW-GENOME").hexdigest()
    fb = home / "results" / "S1" / "snv" / "S1.skf"
    fb.parent.mkdir(parents=True)
    fb.write_bytes(old_bytes)
    missing_run2 = str(home / "results" / "runs" / "run2" / "S1" / "snv" / "S1.skf")
    assert (
        snv_surveillance.resolve_live_skf_path(
            home, "S1", missing_run2, expected_sha256=new_sha
        )
        is None
    )
    assert (
        snv_surveillance.resolve_live_skf_path(
            home, "S1", missing_run2, expected_sha256=old_sha
        )
        == fb
    )
    # Synthetic non-64-hex test hash preserved
    assert (
        snv_surveillance.resolve_live_skf_path(
            home, "S1", missing_run2, expected_sha256="sha-S1"
        )
        == fb
    )

    # 3) _compare_skf_with_cohort_detailed deduplicates duplicate resolved paths
    q_skf = home / "q.skf"
    p_skf = home / "p.skf"
    p_link = home / "p_link.skf"
    q_skf.write_bytes(b"Q")
    p_skf.write_bytes(b"P")
    p_link.symlink_to(p_skf)
    seen_cmds: list[list[str]] = []

    def _s07_fake_run(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        seen_cmds.append(list(cmd))
        if cmd[1] == "merge":
            out = Path(cmd[cmd.index("-o") + 1])
            out.write_bytes(b"MERGED")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout="Sample1\tSample2\tDistance\tMatches\nQ\tP\t2\t0.99\n",
            stderr="",
        )

    monkeypatch.setattr(snv_surveillance.subprocess, "run", _s07_fake_run)
    cmp_res = snv_surveillance.compare_skf_with_cohort_detailed(
        q_skf, [p_skf, p_link, p_skf], ska_bin="/usr/bin/ska"
    )
    assert cmp_res.ok is True
    assert len(seen_cmds[0]) == 6  # ska merge -o merged q_skf p_skf (deduped)

    # 4) NaN / bool shared_fraction rejected in trace_exchange & snv_surveillance
    nan_matches = _s07_te._collect_snv_matches(
        [
            {"sample_a": "Q1", "sample_b": "L1", "snps": 1, "shared_fraction": float("nan")},
            {"sample_a": "Q1", "sample_b": "L2", "snps": 1, "shared_fraction": True},
            {"sample_a": "Q1", "sample_b": "L3", "snps": 1, "shared_fraction": 0.95},
        ],
        "Q1",
        {
            "L1": {"snp_address": "", "mlst_st": ""},
            "L2": {"snp_address": "", "mlst_st": ""},
            "L3": {"snp_address": "", "mlst_st": ""},
        },
        max_snps=50,
        snp_threshold=5,
        min_shared_fraction=0.8,
    )
    assert [m["local_sample_id"] for m in nan_matches] == ["L3"]

    # NaN shared_fraction and self-pair must not trigger alerts in ingest_sample_snv
    monkeypatch.setattr(
        snv_surveillance,
        "_compare_skf_with_cohort_detailed",
        lambda *_a, **_k: snv_surveillance.CohortCompareResult(
            ok=True,
            pairs=[
                {"sample_a": "S1", "sample_b": "S1", "snps": 0, "shared_fraction": 1.0},
                {"sample_a": "S1", "sample_b": "S2", "snps": 1, "shared_fraction": float("nan")},
            ],
        ),
    )
    ing = snv_surveillance.ingest_sample_snv(
        home,
        sample_id="S1",
        run_id="r1",
        summary_payload={
            "sample": "S1",
            "steps": {
                "species": {"species": "Salmonella enterica"},
                "snv": {
                    "status": "ok",
                    "species_code": "SEN",
                    "species_name": "Salmonella enterica",
                    "skf_path": str(fb),
                    "skf_sha256": old_sha,
                    "profile_key": "ska2:0.3.7:k31:fasta",
                    "checkm2": {"completeness": 98.0, "contamination": 0.5},
                },
            },
        },
        cfg=SnvGateConfig(),
    )
    assert ing["status"] == "ok"
    assert ing["alerts"] == []


# ---------------------------------------------------------------------------
# W13-S07-2: Path traversal unlink & symlink workdir wipe prevention
# ---------------------------------------------------------------------------


def test_w13_s07_2_gspec_dec_db_traversal_and_recomb_symlink_workdir_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gspec_mod = _s07_load_script("run_gspec_typing")
    dec_mod = _s07_load_script("run_dec_typing")
    recomb_mod = _s07_load_script("run_recombination")

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    contigs = tmp_path / "c.fasta"
    contigs.write_text(">c1\nACGT\n", encoding="utf-8")

    # 1) run_gspec_typing blocks db="../victim" & "-flag" without deleting outside files
    victim_gspec = tmp_path / "victim_screen.json"
    victim_gspec.write_text('{"important": true}', encoding="utf-8")

    def _s07_never_run(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("subprocess must not run on invalid db name")

    monkeypatch.setattr(gspec_mod.subprocess, "run", _s07_never_run)
    for bad_db in ("../victim", "../../etc/passwd", "-o/tmp/pwn", ""):
        res_g = gspec_mod._screen_and_type(
            "gspec", contigs, bad_db, workdir, 5, kind="gene"
        )
        assert res_g["status"] == "failed"
        assert "invalid gspec database" in res_g["error"]
    assert victim_gspec.is_file()

    # 2) run_dec_typing blocks db="../victim_dec" without deleting outside files
    victim_dec = tmp_path / "victim_dec_screen.tsv"
    victim_dec.write_text("KEEP\n", encoding="utf-8")
    dec_out = tmp_path / "dec.json"
    monkeypatch.setattr(dec_mod.shutil, "which", lambda _n: "/usr/bin/gspec")
    monkeypatch.setattr(dec_mod.subprocess, "run", _s07_never_run)
    rc_dec = dec_mod.run(contigs, dec_out, workdir, db="../victim_dec", timeout=5)
    assert rc_dec == 1
    assert victim_dec.is_file()
    assert json.loads(dec_out.read_text(encoding="utf-8"))["status"] == "failed"

    # 3) run_recombination refuses to wipe symlinked workdir
    important_dir = tmp_path / "important_target"
    important_dir.mkdir()
    keep_file = important_dir / "keep_me.txt"
    keep_file.write_text("DO NOT DELETE", encoding="utf-8")
    sym_workdir = tmp_path / "sym_work"
    sym_workdir.symlink_to(important_dir)
    aln = tmp_path / "aln.fasta"
    aln.write_text(">a\nACGT\n>b\nACGA\n", encoding="utf-8")
    recomb_out = tmp_path / "recomb.json"
    monkeypatch.setattr(recomb_mod.shutil, "which", lambda _n: "/usr/bin/run_gubbins.py")
    rc_rec = recomb_mod.run(aln, recomb_out, sym_workdir, threads=1, seed=42, timeout=5)
    assert rc_rec == 1
    assert keep_file.is_file()
    assert "symlink" in json.loads(recomb_out.read_text(encoding="utf-8"))["error"]


# ---------------------------------------------------------------------------
# W13-S07-3: gside_species._is_identified, escalation, non-dict JSON & metadata
# ---------------------------------------------------------------------------


def test_w13_s07_3_gside_rejects_error_gtdb_empty_ranks_and_escalates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _s07_load_script("gside_species")

    for bad in (
        "failed",
        "error",
        "contaminated",
        "conflict",
        "qc_blocked",
        "blocked",
        "Salmonella enterica (N/A)",
        "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__",
        "d__Bacteria;s__",
        "Unknown",
        "N/A",
        "",
        None,
    ):
        assert mod._is_identified(bad) is False, f"expected False for {bad!r}"

    for good in (
        "Salmonella",
        "Salmonella_enterica",
        "Klebsiella_pneumoniae",
        "DEC",
        "Shigella_EIEC",
        "V_parahaemolyticus",
        "d__Bacteria;p__Firmicutes;g__Listeria;s__Listeria monocytogenes",
    ):
        assert mod._is_identified(good) is True, f"expected True for {good!r}"

    # Escalation continues past tier 1 returning "contaminated" and picks tier 2 ani
    out = tmp_path / "species_id.json"
    tier_calls: list[str] = []

    def _s07_fake_call(
        contigs: str, mode: str, db: Any = "", ncbi_metadata: str = ""
    ) -> tuple[dict[str, Any] | None, str | None]:
        tier_calls.append(mode)
        if mode == "marker":
            return {
                "version": "0.2.7",
                "verdict": {"species": "contaminated", "confidence": "low", "basis": ["marker"]},
                "methods": {"marker": {"species": "contaminated"}},
            }, None
        return {
            "version": "0.2.7",
            "verdict": {"species": "Salmonella_enterica", "confidence": "high", "basis": ["ani"]},
            "methods": {"ani": {"result": {"species": "Salmonella_enterica", "ani": 99.2}}},
        }, None

    orig_call_gside = mod._call_gside
    monkeypatch.setattr(mod, "_call_gside", _s07_fake_call)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gside_species.py",
            "--contigs",
            "c.fasta",
            "--out",
            str(out),
            "--mode",
            "marker",
            "--escalation",
            "--mode-max",
            "ani",
        ],
    )
    assert mod.main() == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert tier_calls == ["marker", "ani"]
    assert doc["species"] == "Salmonella_enterica"
    assert doc["escalated"] is True

    # _reported_species must not let invalid gtdbtk ncbi_species override valid verdict
    raw_bad_ncbi = {
        "verdict": {"species": "Salmonella_enterica", "basis": ["gtdbtk"]},
        "methods": {
            "gtdbtk": {
                "result": {
                    "species": "Salmonella_enterica",
                    "ncbi_species": "d__Bacteria;p__Pseudomonadota;g__Salmonella;s__",
                }
            }
        },
    }
    assert mod._reported_species(raw_bad_ncbi, "gtdbtk") == "Salmonella_enterica"

    # _call_gside reports explicit error for non-dict JSON & rejects whitespace metadata
    monkeypatch.setattr(mod, "_call_gside", orig_call_gside)
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="[]", stderr=""),
    )
    raw_nd, err_nd = mod._call_gside("c.fasta", "marker", timeout=0)
    assert raw_nd is None and err_nd is not None and "expected object" in err_nd

    with pytest.raises(ValueError, match="gtdbtk-ncbi-metadata"):
        mod._call_gside("c.fasta", "gtdbtk", ncbi_metadata="   ")


# ---------------------------------------------------------------------------
# W13-S07-4: kraken2_report matching, negative abundances, O(1) lookup, atomic I/O
# ---------------------------------------------------------------------------


def test_w13_s07_4_kraken2_genus_negative_single_lookup_and_atomic_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _s07_load_script("kraken2_report")

    # parse_kraken2_report remains exported and functional
    parsed_rep = mod.parse_kraken2_report("95.0\t950\t950\tS\t28901\tSalmonella enterica\n")
    assert parsed_rep == {"Salmonella enterica": 95.0}

    # 1) Genus-only Bracken row must NOT match a specific binomial declared species
    res_genus = mod.build_result(
        "", "name\tfraction_total_reads\tnew_est_reads\nVibrio\t0.96\t9600\n", "Vibrio cholerae"
    )
    assert res_genus["result"]["species"] == "Off-target"
    assert res_genus["result"]["declared_abundance_pct"] == 0.0

    # 2) Non-taxonomic 'DEC' alias must NOT match 'Dec virus', while ECO matches E. coli
    res_dec = mod.build_result(
        "", "name\tfraction_total_reads\tnew_est_reads\nDec virus\t0.95\t9500\n", "ECO"
    )
    assert res_dec["result"]["species"] == "Off-target"
    assert res_dec["result"]["declared_abundance_pct"] == 0.0

    res_eco = mod.build_result(
        "", "name\tfraction_total_reads\tnew_est_reads\nEscherichia coli\t0.95\t9500\n", "ECO"
    )
    assert res_eco["result"]["species"] == "Escherichia coli"
    assert res_eco["result"]["confidence"] == "high"

    # Genus-level SAL/SHI declarations and VCH/VPA still match properly
    assert (
        mod.build_result(
            "", "name\tfraction_total_reads\tnew_est_reads\nSalmonella enterica\t0.95\t950\n", "SAL"
        )["result"]["confidence"]
        == "high"
    )
    assert (
        mod.build_result(
            "", "name\tfraction_total_reads\tnew_est_reads\nVibrio cholerae\t0.95\t950\n", "VCH"
        )["result"]["confidence"]
        == "high"
    )

    # 3) Negative fraction_total_reads & negative host pct clamped to 0.0
    neg_bracken = (
        "name\tfraction_total_reads\tnew_est_reads\n"
        "Salmonella enterica\t0.95\t9500\n"
        "Salmonella enterica\t-0.50\t-5000\n"
    )
    res_neg = mod.build_result("-15.0\t10\t10\tS\t9606\tHomo sapiens\n", neg_bracken, "SEN")
    assert res_neg["result"]["species"] == "Salmonella enterica"
    assert res_neg["result"]["declared_abundance_pct"] == 95.0
    assert res_neg["result"]["host_reads_removed_pct"] == 0.0

    # 4) _declared_candidates invoked ONCE across 500 Bracken rows (not 500 times)
    orig_cand = mod._declared_candidates
    cand_calls = 0

    def _s07_count_cand(declared: str) -> set[tuple[str, ...]]:
        nonlocal cand_calls
        cand_calls += 1
        return orig_cand(declared)

    monkeypatch.setattr(mod, "_declared_candidates", _s07_count_cand)
    many_rows = "name\tfraction_total_reads\tnew_est_reads\n" + "".join(
        f"Species_{i} sp\t0.001\t10\n" for i in range(500)
    )
    mod.build_result("", many_rows, "SEN")
    assert cand_calls == 1

    # 5) main() tolerates non-UTF-8 input bytes and writes atomically
    rep_p = tmp_path / "rep.txt"
    brk_p = tmp_path / "brk.tsv"
    out_p = tmp_path / "out.json"
    rep_p.write_bytes(b"\xff12.0\t10\t10\tS\t9606\tHomo sapiens\n")
    brk_p.write_bytes(
        b"name\tfraction_total_reads\tnew_est_reads\nSalmonella enterica\t0.95\t950\n"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "kraken2_report.py",
            "--report",
            str(rep_p),
            "--bracken",
            str(brk_p),
            "--declared-species",
            "SEN",
            "--output",
            str(out_p),
        ],
    )
    assert mod.main() == 0
    written = json.loads(out_p.read_text(encoding="utf-8"))
    assert written["result"]["species"] == "Salmonella enterica"


# ---------------------------------------------------------------------------
# W13-S07-5: mst_to_newick, run_checkm2_qc, snp_pipeline, merge_annotation, vendor
# ---------------------------------------------------------------------------


def test_w13_s07_5_mst_checkm2_snp_merge_and_vendor_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mst_mod = _s07_load_script("mst_to_newick")
    cm2_mod = _s07_load_script("run_checkm2_qc")
    vendor_mod = _s07_load_script("vendor_cgmlst_schemes")

    # 1) mst_to_newick survives unhashable ids, null labels/members, -0.0 weights & duplicate ids
    assert (
        mst_mod.to_newick(
            {
                "nodes": [
                    {"id": ["bad"], "label": "X"},
                    {"id": "S1", "label": None, "members": [None]},
                    {"id": "S2", "label": None},
                ],
                "edges": [
                    {"source": {"bad": 1}, "target": "S1", "weight": 2},
                    {"source": "S1", "target": "S2", "weight": -0.0},
                ],
            }
        )
        == "(S2:0)S1;"
    )
    nwk_dup = mst_mod.to_newick(
        {
            "nodes": [
                {"id": 0, "members": ["S1"]},
                {"id": 0, "members": ["S2"]},
            ],
            "edges": [],
        }
    )
    assert "S1" in nwk_dup and "S2" in nwk_dup

    # 2) run_checkm2_qc handles non-UTF-8 validation, extra TSV col, atomic write & subprocess
    assert hasattr(cm2_mod, "subprocess")
    bad_val = tmp_path / "validation.json"
    bad_val.write_bytes(b"\xff\xfe\x00invalid")
    assert cm2_mod._try_reuse_validation(bad_val) is None

    extra_tsv = tmp_path / "quality_report.tsv"
    extra_tsv.write_text(
        "Name\tCompleteness\tContamination\nS1\t98.0\t1.0\textra_col\n",
        encoding="utf-8",
    )
    parsed_cm2 = cm2_mod._parse_quality_report(extra_tsv)
    assert parsed_cm2 is not None and None not in parsed_cm2["raw"]
    assert json.dumps(parsed_cm2, sort_keys=True)

    out_cm2 = tmp_path / "qc" / "checkm2.json"
    cm2_mod._write_json(out_cm2, {"status": "ok"})
    assert json.loads(out_cm2.read_text(encoding="utf-8")) == {"status": "ok"}

    # 3) snp_pipeline avoids leading-colon PATH hijack and validates sample/BAM strings
    seen_envs: list[dict[str, str]] = []
    monkeypatch.setattr(
        snp_pipeline.subprocess,
        "run",
        lambda cmd, **kw: (
            seen_envs.append(dict(kw.get("env") or {})),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
        )[1],
    )
    monkeypatch.setattr(snp_pipeline.shutil, "which", lambda _n, path=None: "/usr/bin/bcftools")

    with pytest.raises(ValueError, match="control/tab"):
        snp_pipeline.run_joint_variant_calling(
            ref="ref.fa",
            samples=["S1", "S2\tBAD"],
            bams=["a.bam", "b.bam"],
            out_dir=tmp_path / "snp_bad",
            vcfgz=tmp_path / "snp_bad" / "joint.vcf.gz",
            pixi_bin="",
        )
    with pytest.raises(ValueError, match="duplicate sample"):
        snp_pipeline.run_joint_variant_calling(
            ref="ref.fa",
            samples=["S1", "S1"],
            bams=["a.bam", "b.bam"],
            out_dir=tmp_path / "snp_dup",
            vcfgz=tmp_path / "snp_dup" / "joint.vcf.gz",
            pixi_bin="",
        )
    snp_pipeline.run_joint_variant_calling(
        ref="ref.fa",
        samples=["S1", "S2"],
        bams=["a.bam", "b.bam"],
        out_dir=tmp_path / "snp_ok",
        vcfgz=tmp_path / "snp_ok" / "joint.vcf.gz",
        pixi_bin="",
    )
    assert not seen_envs[0].get("PATH", "").startswith(":")
    assert (tmp_path / "snp_ok" / "joint.vcf.gz.rename.tsv").is_file()

    # 4) merge_annotation.py uses atomic os.replace and keeps ZERO from __future__ import
    merge_src = (_S07_SCRIPTS_DIR / "merge_annotation.py").read_text(encoding="utf-8")
    tree = ast.parse(merge_src)
    assert not any(
        isinstance(node, ast.ImportFrom) and node.module == "__future__"
        for node in ast.walk(tree)
    )
    assert "os.replace" in merge_src

    # 5) vendor_cgmlst_schemes.main catches ValueError on invalid scheme name & exits 1
    fake_gmlst = tmp_path / "gmlst"
    fake_gmlst.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_gmlst.chmod(fake_gmlst.stat().st_mode | stat.S_IXUSR)
    rc_vendor = vendor_mod.main(
        [
            "--schemes",
            "../evil",
            "--output-dir",
            str(tmp_path / "cg"),
            "--gmlst-bin",
            str(fake_gmlst),
        ]
    )
    assert rc_vendor == 1
