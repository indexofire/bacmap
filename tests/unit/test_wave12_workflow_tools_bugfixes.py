"""Wave 12 regression tests (S05, S06, S07)."""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import importlib.util
import json
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from pydantic import ValidationError

from bacmap.core.analysis.genome_qc import extract_genome_qc_from_summary
from bacmap.core.analysis.trace_bundle import TraceBundleManifest, write_trace_bundle
from bacmap.store import runs as runs_store
from bacmap.store.catalog import sample_owner
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    ObjectType,
    ensure_gom_schema,
)
from bacmap.store.isolates import IsolateService
from bacmap.store.specimens import SpecimenService
from bacmap.tools import _common, cli, models, seq, services, typed
from bacmap.tools._scripts import generate_report as gr
from bacmap.workflow import cgmlst_profiles, proc, samples_registry, snp_pipeline, snv_surveillance
from bacmap.workflow import runner as wf_runner
from bacmap.workflow import trace_exchange as te
from bacmap.workflow.selection_path import resolve_tool_selection_path

# ==========================================================================
# Slice S05
# ==========================================================================

def _s05_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` exists and is not already a dead zombie (State: Z)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    status_path = Path(f"/proc/{pid}/status")
    try:
        for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("State:"):
                return not line.split(":", 1)[1].strip().startswith("Z")
    except OSError:
        return False
    return True


def _s05_make_bam(target_bam: Path, read_name: str = "r1") -> None:
    sam = target_bam.with_suffix(".sam")
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n"
        "@SQ\tSN:chr1\tLN:100\n"
        f"{read_name}\t0\tchr1\t1\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\n"
        f"{read_name}_u\t4\t*\t0\t0\t*\t*\t0\t0\tGGGGGGGGGG\tIIIIIIIIII\n",
        encoding="utf-8",
    )
    subprocess.run(["samtools", "view", "-bS", "-o", str(target_bam), str(sam)], check=True)
    subprocess.run(["samtools", "index", str(target_bam)], check=True)


# ---------------------------------------------------------------------------
# W12-S05-1: cli.py confinement bypasses (getopt_long prefixes, --/positional,
#            minimap2 -j, samtools --input-fmt-option)
# ---------------------------------------------------------------------------


def test_w12_s05_1_getopt_prefix_positional_and_io_flags_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    bam = allowed / "tiny.bam"
    _s05_make_bam(bam, "r1")
    secret_bam = outside / "secret.bam"
    _s05_make_bam(secret_bam, "SECRET_READ_42")

    ref = allowed / "ref.fa"
    ref.write_text(">chr1\n" + "ACGTACGTAC" * 10 + "\n", encoding="utf-8")
    vcf = allowed / "in.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=100>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\n",
        encoding="utf-8",
    )
    bam_list = outside / "bams.list"
    bam_list.write_text(f"{secret_bam}\n", encoding="utf-8")

    monkeypatch.setenv("BACMAP_TOOL_ALLOWED_ROOTS", str(allowed))

    # 1. GNU getopt_long prefix abbreviations writing outside allowed root
    for expr, hijack in (
        (f"--unout {outside / 'unout.sam'}", outside / "unout.sam"),
        (f"--output-u={outside / 'output_u.sam'}", outside / "output_u.sam"),
        (f"--save-c {outside / 'counts.txt'}", outside / "counts.txt"),
    ):
        res = json.loads(
            cli.samtools_op(
                {
                    "operation": "view",
                    "input": str(bam),
                    "output": str(allowed / "safe.sam"),
                    "flags": "-F 4",
                    "extra_args": expr,
                }
            )
        )
        assert "error" in res, f"expected rejection for {expr!r}"
        assert not hijack.exists()

    hijack_q = outside / "query_outp.txt"
    res_q = json.loads(
        cli.variant(
            {
                "operation": "query",
                "input": str(vcf),
                "extra_args": f"--outp {hijack_q}",
            }
        )
    )
    assert "error" in res_q
    assert not hijack_q.exists()

    # 2. Positional & --bam-l reading secret BAM outside allowed root
    for expr in (str(secret_bam), f"--bam-l {bam_list}", f"-- {secret_bam}"):
        out_vcf = allowed / "mpileup.vcf"
        out_vcf.unlink(missing_ok=True)
        res_m = json.loads(
            cli.variant(
                {
                    "operation": "mpileup_call",
                    "input": str(bam),
                    "reference": str(ref),
                    "output": str(out_vcf),
                    "extra_args": expr,
                }
            )
        )
        assert "error" in res_m, f"expected rejection for {expr!r}"
        assert not out_vcf.exists()

    # 3. Additional file-I/O flags, prefixes, option terminator, and path-like tokens
    for bad in (
        "-j /etc/passwd",
        "-j/etc/passwd",
        "--input-fmt-option filter=foo",
        "--input-fmt-o filter=foo",
        "--fasta-r /etc/passwd",
        "--chai /tmp/evil.chain",
        "--write-i",
        "--regions-f /etc/passwd",
        "--targets-f /etc/passwd",
        "--samples-f /etc/passwd",
        "--",
        f"-u {secret_bam}",
        "-q 20 extra_positional",
    ):
        tokens, err = cli._parse_safe_args(bad)
        assert tokens is None and err, f"expected rejection for {bad!r}"

    # 4. Safe flags and exact long options remain allowed
    for good in (
        "-F 4",
        "-q 20",
        "-x asm5",
        "-n",
        "-i 'INFO/DP>10'",
        "--regions chr1:1-50",
        "--targets chr1:1-50",
        "--samples S1",
        "--output-type z",
        "--header-line '##INFO=<ID=X,Number=1,Type=String,Description=\"x\">'",
    ):
        tokens, err = cli._parse_safe_args(good)
        assert tokens is not None and not err, f"unexpected rejection for {good!r}: {err}"


# ---------------------------------------------------------------------------
# W12-S05-2: process-group orphan leaks, nested session grace race & html_to_pdf
# ---------------------------------------------------------------------------


def test_w12_s05_2_terminate_pgrp_kills_sigterm_ignoring_child(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = (
        "import os, signal, subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', "
        "\"import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)\"])\n"
        f"while not os.path.exists({str(pid_file)!r}): time.sleep(0.02)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid = 0
    try:
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _s05_pid_alive(child_pid)

        _common._terminate_pgrp(proc, grace=0.5)
        time.sleep(0.15)
        assert not _s05_pid_alive(child_pid), "child in pgrp survived _terminate_pgrp"
    finally:
        if child_pid and _s05_pid_alive(child_pid):
            os.kill(child_pid, signal.SIGKILL)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_w12_s05_2_run_project_script_kills_nested_run_analysis_snakemake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "snakemake.pid"
    wf_dir = tmp_path / "wf"
    wf_dir.mkdir()
    (wf_dir / "Snakefile").write_text("", encoding="utf-8")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_smk = fake_bin / "snakemake"
    fake_smk.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_smk.chmod(fake_smk.stat().st_mode | stat.S_IXUSR)

    harness = tmp_path / "invoke_real_run_analysis.py"
    scripts_real = str(Path(_common._scripts_dir()).resolve())
    harness.write_text(
        "import sys\n"
        f"sys.path.insert(0, {scripts_real!r})\n"
        "from pathlib import Path\n"
        "import run_analysis\n"
        f"run_analysis.PIXI_BIN = Path({str(fake_bin)!r})\n"
        f"run_analysis.WORKFLOW_DIR = Path({str(wf_dir)!r})\n"
        "run_analysis.run_snakemake(['target'], cores=1, timeout=60)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(_common, "_scripts_dir", lambda: tmp_path)
    smk_pid = 0
    try:
        out = json.loads(
            _common._run_project_script("invoke_real_run_analysis.py", [], timeout=1)
        )
        assert "timed out" in out.get("error", "")
        time.sleep(0.25)
        assert pid_file.exists()
        smk_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert not _s05_pid_alive(smk_pid), "nested snakemake survived timeout"
    finally:
        if smk_pid and _s05_pid_alive(smk_pid):
            os.kill(smk_pid, signal.SIGKILL)


def test_w12_s05_2_html_to_pdf_stale_pdf_and_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html_p = tmp_path / "r.html"
    pdf_p = tmp_path / "r.pdf"
    html_p.write_text("<html><body>fresh</body></html>", encoding="utf-8")
    pdf_p.write_bytes(b"%PDF-1.4 STALE OLD CONTENT")

    # No-op chromium exiting 0 without writing must NOT report True on stale PDF
    noop_chrome = tmp_path / "chromium"
    noop_chrome.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    noop_chrome.chmod(0o755)
    monkeypatch.setattr(
        gr.shutil, "which", lambda name: str(noop_chrome) if name == "chromium" else None
    )
    # Block weasyprint fallback to isolate chromium behavior
    monkeypatch.setitem(sys.modules, "weasyprint", None)
    assert gr.html_to_pdf(html_p, pdf_p) is False
    assert pdf_p.read_bytes() == b"%PDF-1.4 STALE OLD CONTENT"

    # Non-executable chromium binary must NOT raise uncaught PermissionError
    bad_chrome = tmp_path / "bad_chromium"
    bad_chrome.write_text("not executable", encoding="utf-8")
    bad_chrome.chmod(0o644)
    monkeypatch.setattr(
        gr.shutil, "which", lambda name: str(bad_chrome) if name == "chromium" else None
    )
    assert gr.html_to_pdf(html_p, tmp_path / "r2.pdf") is False

    # Real writing chromium succeeds atomically via temp file
    ok_chrome = tmp_path / "ok_chromium"
    ok_chrome.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "for a in sys.argv[1:]:\n"
        "    if a.startswith('--print-to-pdf='):\n"
        "        open(a.split('=', 1)[1], 'wb').write(b'%PDF-1.4 FRESH')\n",
        encoding="utf-8",
    )
    ok_chrome.chmod(0o755)
    monkeypatch.setattr(
        gr.shutil, "which", lambda name: str(ok_chrome) if name == "chromium" else None
    )
    assert gr.html_to_pdf(html_p, pdf_p) is True
    assert pdf_p.read_bytes() == b"%PDF-1.4 FRESH"

    # Timed-out chromium spawning a SIGTERM-ignoring child must clean up entire process group
    gc_pid_file = tmp_path / "chrome_child.pid"
    slow_chrome = tmp_path / "slow_chromium"
    slow_chrome.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', "
        "\"import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"open({str(gc_pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)\"])\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    slow_chrome.chmod(0o755)
    monkeypatch.setattr(
        gr.shutil, "which", lambda name: str(slow_chrome) if name == "chromium" else None
    )
    # Trigger immediate timeout via a short communicate wrapper on the real Popen
    class _ShortTimeoutPopen(subprocess.Popen[bytes]):
        def communicate(
            self, input: bytes | None = None, timeout: float | None = None
        ) -> tuple[bytes, bytes]:
            deadline = time.monotonic() + 5.0
            while not gc_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            return super().communicate(input=input, timeout=0.2 if timeout == 120 else timeout)

    monkeypatch.setattr(gr.subprocess, "Popen", _ShortTimeoutPopen)
    gc_pid = 0
    try:
        assert gr.html_to_pdf(html_p, tmp_path / "timeout.pdf") is False
        time.sleep(0.15)
        gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
        assert not _s05_pid_alive(gc_pid), "chromium child survived html_to_pdf timeout"
    finally:
        if gc_pid and _s05_pid_alive(gc_pid):
            os.kill(gc_pid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# W12-S05-3: cli.py _run_mpileup_pipe FD leak & hang, .vcf.gz crash, output=None
# ---------------------------------------------------------------------------


def test_w12_s05_3_mpileup_pipe_no_fd_leak_and_fast_abort_on_p2_failure(
    tmp_path: Path,
) -> None:
    out_path = tmp_path / "out.vcf"
    before_fds = len(os.listdir("/proc/self/fd"))
    for _ in range(5):
        with pytest.raises(FileNotFoundError):
            cli._run_mpileup_pipe(
                ["/nonexistent_binary_bacmap_w12_s05"],
                ["true"],
                out_path,
            )
    after_fds = len(os.listdir("/proc/self/fd"))
    assert after_fds == before_fds, f"leaked {after_fds - before_fds} file descriptors"

    # p1 sleeps 6s without writing; p2 exits nonzero immediately -> must abort well under 3s
    t0 = time.monotonic()
    err_json = cli._run_mpileup_pipe(
        [sys.executable, "-c", "import time; time.sleep(6.0)"],
        [sys.executable, "-c", "import sys; sys.stderr.write('call boom'); sys.exit(1)"],
        out_path,
    )
    elapsed = time.monotonic() - t0
    assert err_json is not None and "failed" in json.loads(err_json)["error"]
    assert elapsed < 3.0, f"_run_mpileup_pipe waited {elapsed:.2f}s instead of terminating p1"


def test_w12_s05_3_var_filter_vcf_gz_and_output_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vcf_txt = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=100>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\n"
        "chr1\t20\t.\tC\tT\t5\tPASS\t.\n"
    )
    vcf_gz = tmp_path / "in.vcf.gz"
    with gzip.open(vcf_gz, "wt", encoding="utf-8") as fh:
        fh.write(vcf_txt)

    # .vcf.gz input + .vcf.gz compressed output (-Oz)
    out_gz = tmp_path / "filtered.vcf.gz"
    res_gz = json.loads(
        cli.variant(
            {
                "operation": "filter",
                "input": str(vcf_gz),
                "output": str(out_gz),
                "filter_expr": "QUAL>30",
                "extra_args": "-Oz",
            }
        )
    )
    assert "error" not in res_gz, res_gz
    assert res_gz["input_variants"] == 2
    assert res_gz["filtered_variants"] == 1

    # output=None must NOT create literal ./None in CWD
    plain_vcf = tmp_path / "plain.vcf"
    plain_vcf.write_text(vcf_txt, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    res_none = json.loads(
        cli.variant(
            {
                "operation": "filter",
                "input": str(plain_vcf),
                "output": None,
                "filter_expr": "QUAL>30",
            }
        )
    )
    assert "error" not in res_none, res_none
    assert not (tmp_path / "None").exists()
    assert res_none["output"] == str(plain_vcf) + ".filtered.vcf"
    assert res_none["filtered_variants"] == 1


# ---------------------------------------------------------------------------
# W12-S05-4: seq.py seq_convert streaming memory, atomic rollback & .gz output
# ---------------------------------------------------------------------------


def test_w12_s05_4_seq_convert_streaming_atomic_and_gzip(tmp_path: Path) -> None:
    # 1. Streaming memory bound on 20,000 x 300 bp FASTQ (~12 MB; previously ~84 MB heap)
    fq = tmp_path / "reads.fastq"
    s = "ACGTACGTAC" * 30
    q = "I" * 300
    with fq.open("w", encoding="utf-8") as fh:
        for i in range(20000):
            fh.write(f"@r{i}\n{s}\n+\n{q}\n")
    out_fa = tmp_path / "reads.fasta"

    tracemalloc.start()
    res = json.loads(
        seq.seq_convert(
            {"input_file": str(fq), "output_file": str(out_fa), "output_format": "fasta"}
        )
    )
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert "error" not in res, res
    assert res["records_converted"] == 20000
    assert peak < 15 * 1024 * 1024, f"seq_convert peak heap too high: {peak / 1048576:.1f} MB"

    # 2. Failed conversion (FASTA -> FASTQ) preserves pre-existing file untouched
    fa = tmp_path / "small.fasta"
    fa.write_text(">seq1\nACGTACGT\n", encoding="utf-8")
    existing = tmp_path / "keep.fastq"
    existing.write_text("KEEP_ME\n", encoding="utf-8")
    res_fail = json.loads(
        seq.seq_convert(
            {"input_file": str(fa), "output_file": str(existing), "output_format": "fastq"}
        )
    )
    assert "error" in res_fail
    assert existing.read_text(encoding="utf-8") == "KEEP_ME\n"

    # 3. Nested non-existent parent directory is created automatically
    nested = tmp_path / "nested" / "sub" / "out.fasta"
    res_nested = json.loads(
        seq.seq_convert(
            {"input_file": str(fa), "output_file": str(nested), "output_format": "fasta"}
        )
    )
    assert "error" not in res_nested and nested.is_file()

    # 4. .gz output is actually gzip-compressed and round-trips through seq_stats
    gz_out = tmp_path / "out.fasta.gz"
    res_gz = json.loads(
        seq.seq_convert(
            {"input_file": str(fa), "output_file": str(gz_out), "output_format": "fasta"}
        )
    )
    assert "error" not in res_gz
    assert gz_out.read_bytes()[:2] == b"\x1f\x8b"
    stats = json.loads(seq.seq_stats({"file": str(gz_out)}))
    assert "error" not in stats and stats["record_count"] == 1


# ---------------------------------------------------------------------------
# W12-S05-5: non-finite Inf/NaN, bool-is-int, corrupt JSON & double ref load
# ---------------------------------------------------------------------------


def test_w12_s05_5_generate_report_nonfinite_corrupt_json_and_single_ref_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inf / NaN / bool handling
    assert gr._safe_int(float("inf"), 7) == 7
    assert gr._safe_int(float("-inf"), 7) == 7
    assert gr._safe_int(True, 7) == 7
    inf_dist: dict[str, Any] = {"A|B": float("inf")}
    assert gr._lookup_pair_distance(inf_dist, "A", "B") is None
    assert gr._fmt_bp(float("inf")) == "—"
    assert gr._fmt_bp(float("nan")) == "—"
    assert gr._num("nan") == 0.0
    assert gr._num("inf") == 0.0

    # _bar_chart with NaN must not collapse valid 99.5% bar to 1.0%
    bar_html = gr._bar_chart([("g1", float("nan")), ("g2", 99.5)], "%")
    assert "nan%" not in bar_html.lower()
    assert "width:100.0%" in bar_html

    # Negative distance heatmap must clamp RGB to valid [0, 255]
    hm = gr._distance_heatmap_html(["A", "B", "C"], {"A|B": -5, "A|C": 10})
    assert "rgb(-" not in hm

    # Cohort HTML functions must not raise OverflowError on inf or render bool n_samples
    c_out = tmp_path / "cohort.html"
    gr.generate_cohort_html(
        {
            "n_snp_sites": float("inf"),
            "n_samples": True,
            "missing_rate": float("nan"),
            "samples": ["A", "B"],
            "pairwise_distances": {"A|B": float("inf")},
        },
        c_out,
    )
    c_html = c_out.read_text(encoding="utf-8")
    assert ">True<" not in c_html

    cg_out = tmp_path / "cg_cohort.html"
    gr.generate_cgmlst_cohort_html(
        {
            "scheme": "senterica_2",
            "n_loci": float("inf"),
            "n_samples": True,
            "samples": ["A", "B"],
            "allele_distances": {"A|B": float("inf")},
            "thresholds_applied": None,
        },
        cg_out,
    )
    assert ">True<" not in cg_out.read_text(encoding="utf-8")

    # _nx_svg tolerates non-dict items & non-finite points
    bad_pts: list[Any] = [None, {"x": float("nan"), "length": float("inf")}]
    assert gr._nx_svg(bad_pts) == ""
    mixed_pts: list[Any] = [None, {"x": 0, "length": 1000}, {"x": 50, "length": 500}]
    svg_ok = gr._nx_svg(mixed_pts)
    assert "<svg" in svg_ok and "nan" not in svg_ok.lower()

    # _render_pai_section & _vpa_formula_from_screen tolerate non-dict JSON & non-numeric fields
    monkeypatch.setattr(gr, "RESULTS_DIR", tmp_path)
    sdir = tmp_path / "S_PAI"
    (sdir / "gspec").mkdir(parents=True)
    (sdir / "gspec" / "vpa_pai_screen.json").write_text("[]", encoding="utf-8")
    assert gr._render_pai_section("S_PAI", {}) == ""
    (sdir / "gspec" / "vpa_ok_screen.json").write_text("null", encoding="utf-8")
    assert gr._vpa_formula_from_screen(sdir) == ""
    (sdir / "gspec" / "vpa_pai_screen.json").write_text(
        json.dumps(
            {
                "files": [
                    {"loci": [{"label": "VPaI-1", "coverage_pct": "N/A", "genes": []}]}
                ]
            }
        ),
        encoding="utf-8",
    )
    assert "VPaI-1" in gr._render_pai_section("S_PAI", {})

    # _render_quast_section tolerates non-numeric bucket count
    q_html = gr._render_quast_section(
        "",
        {
            "length_bins": [
                {"label": "1-10kb", "count": "bad", "bp": 100},
                {"label": ">10kb", "count": 2, "bp": 50000},
            ]
        },
    )
    assert "&gt;10kb" in q_html

    # _render_cgmlst_section must load reference profiles at most ONCE when projection fails
    cg_dir = tmp_path / "S_CG" / "typing"
    cg_dir.mkdir(parents=True)
    loci = {f"L{i}": {"allele_id": 1, "call_type": "exact"} for i in range(5)}
    (cg_dir / "cgmlst.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "data": [
                    {
                        "sample_id": "S_CG",
                        "scheme": "senterica_2",
                        "st": "1",
                        "allele_calls": loci,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gr, "CONFIG_PATH", tmp_path / "missing_config.yaml")
    load_calls = 0

    def _s05_counting_load(scheme: str) -> list[gr.CgmlstProfile]:
        nonlocal load_calls
        load_calls += 1
        return [gr.CgmlstProfile("REF1", scheme, "1", {"L0": 1}, 1, 5)]

    monkeypatch.setattr(gr, "_load_reference_profiles", _s05_counting_load)
    gr._render_cgmlst_section("S_CG", {"steps": {"species": {"species": "Salmonella_enterica"}}})
    assert load_calls == 1


def test_w12_s05_5_services_models_and_typed_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. _diff_mapping: bool-vs-int, missing-vs-None, NaN==NaN
    assert len(services._diff_mapping({"passed": True}, {"passed": 1})) == 1
    assert len(services._diff_mapping({"serotype": None}, {})) == 1
    assert services._diff_mapping({"score": float("nan")}, {"score": float("nan")}) == []

    # 2. _payload_to_cgmlst_profile: bool/float/null resilience
    prof = services._payload_to_cgmlst_profile(
        {
            "sample_id": "S1",
            "scheme": "senterica_2",
            "alleles": {"L1": True, "L2": False, "L3": 1.9, "L4": 2.0, "L5": 7},
            "missing_loci": None,
        },
        "S1",
    )
    assert prof.alleles == {"L1": None, "L2": None, "L3": None, "L4": 2, "L5": 7}
    assert prof.missing_loci == []

    prof_null = services._payload_to_cgmlst_profile(
        {"sample_id": "S1", "scheme": "senterica_2", "alleles": None}, "S1"
    )
    assert prof_null.alleles == {}

    # 3. One unrelated corrupt JSON row in genome_objects must not crash compare_runs
    gom_db = tmp_path / "gom.sqlite"
    runs_db = tmp_path / "runs.sqlite"
    wf_dir = tmp_path / "wf"
    (wf_dir / "config").mkdir(parents=True)
    (wf_dir / "config" / "config.yaml").write_text("threads: 4\n", encoding="utf-8")

    r1 = runs_store.create_run(
        workflow="bacmap", workflow_dir=wf_dir, strain_ids=["S1"], input_files=[], db_path=runs_db
    )
    r2 = runs_store.create_run(
        workflow="bacmap", workflow_dir=wf_dir, strain_ids=["S1"], input_files=[], db_path=runs_db
    )
    now = datetime.now(UTC)
    with GenomeObjectService(gom_db) as gos:
        for oid, payload in (
            ("obj_r1", {"run_id": r1.run_id, "summary": {"serotype": "Typhimurium"}}),
            ("obj_r2", {"run_id": r2.run_id, "summary": {"serotype": "Typhimurium"}}),
            ("obj_bad", {"run_id": "old", "summary": {}}),
        ):
            gos.create(
                GenomeObject(
                    object_id=oid,
                    object_type=ObjectType.ANALYSIS,
                    version=1,
                    schema_version="1.0.0",
                    created_at=now,
                    created_by="test",
                    strain_id="S1",
                    pipeline_version="1.0.0",
                    database_versions={"card": "1.0"},
                    payload=payload,
                )
            )
    with sqlite3.connect(str(gom_db)) as conn:
        conn.execute("UPDATE genome_objects SET payload_json = '{bad' WHERE object_id = 'obj_bad'")
        conn.commit()

    monkeypatch.setattr(services, "_GOM_DB", gom_db)
    monkeypatch.setattr(services, "_RUNS_DB", runs_db)
    cmp_res = json.loads(
        services.compare_runs({"sample_id": "S1", "run_a": r1.run_id, "run_b": r2.run_id})
    )
    assert cmp_res["verdict"] == "IDENTICAL", cmp_res

    # 4. typed._evidence_for rejects bool version & models.ToolInput rejects inf/nan
    ev = typed._evidence_for("bio_snp_tree", {"object_id": "obj1", "version": True})
    assert len(ev) == 1 and ev[0].version is None

    with pytest.raises(ValidationError):
        models.BioBlastInput(mode="local", query="ACGT", expect=float("inf"))
    with pytest.raises(ValidationError):
        models.BioGeneScanInput(
            contigs_path=str(tmp_path / "c.fa"),
            database="card",
            min_identity=float("nan"),
        )

# ==========================================================================
# Slice S06
# ==========================================================================

def _s06_setup_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "home"
) -> tuple[Path, Path]:
    home = tmp_path / name
    monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
    monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
    deployed = wf_runner.deploy(force=True)
    return home, deployed


def _s06_write_reads(
    directory: Path, stem: str, seq_r1: str = "ACGT", seq_r2: str = "TGCA"
) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    r1 = directory / f"{stem}_R1.fastq.gz"
    r2 = directory / f"{stem}_R2.fastq.gz"
    r1.write_text(f"@r1\n{seq_r1}\n+\n{'I' * len(seq_r1)}\n", encoding="utf-8")
    r2.write_text(f"@r2\n{seq_r2}\n+\n{'I' * len(seq_r2)}\n", encoding="utf-8")
    return r1, r2


# ---------------------------------------------------------------------------
# W12-S06-1: Multi-user _ensure_isolates ownership preservation, legacy row
#            non-hijacking, and cross-tenant specimen linking guard
# ---------------------------------------------------------------------------


def test_w12_s06_1_multiuser_registration_preserves_bob_owner_and_blocks_cross_tenant_specimen(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    fa_a = tmp_path / "ALICE-01.fasta"
    fa_b_sheet = tmp_path / "BOB-SHEET.fasta"
    fa_b_bad = tmp_path / "BOB-BAD.fasta"
    fa_a.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    fa_b_sheet.write_text(">c1\nGCTAGCTA\n", encoding="utf-8")
    fa_b_bad.write_text(">c1\nGGGGCCCC\n", encoding="utf-8")

    # Alice registers ALICE-01 linked to SPEC-A
    samples_registry.register_sample_sheet_rows(
        home,
        [
            {
                "sample": "ALICE-01",
                "species": "SAL",
                "assembly": str(fa_a),
                "isolate": "ALICE-01",
                "specimen": "SPEC-A",
            }
        ],
        owner_user_id="alice",
    )
    assert sample_owner(home, "ALICE-01") == "alice"

    # Bob registers via register_fastas: Alice's row 0 must not abort Bob's isolate sync
    bob_fa_dir = tmp_path / "bob_fastas"
    bob_fa_dir.mkdir()
    (bob_fa_dir / "BOB-01.fasta").write_text(">c1\nTGCATGCA\n", encoding="utf-8")
    res_fa = samples_registry.register_fastas(home, bob_fa_dir, species="SAL", owner_user_id="bob")
    assert res_fa["samples"] == ["BOB-01"]
    assert sample_owner(home, "BOB-01") == "bob"
    with IsolateService(home / "data" / "bacmap.sqlite") as iso_svc:
        bob_iso = iso_svc.get("BOB-01")
    assert bob_iso is not None and bob_iso["owner_user_id"] == "bob"

    # Bob registers via register_fastqs_dir
    bob_fq_dir = tmp_path / "bob_fastqs"
    _s06_write_reads(bob_fq_dir, "BOB-FQ")
    res_fq = samples_registry.register_fastqs_dir(
        home, bob_fq_dir, species="SAL", owner_user_id="bob"
    )
    assert res_fq["samples"] == ["BOB-FQ"]
    assert sample_owner(home, "BOB-FQ") == "bob"

    # Bob registers via register_sample_sheet_rows with his own specimen
    samples_registry.register_sample_sheet_rows(
        home,
        [
            {
                "sample": "BOB-SHEET",
                "species": "SAL",
                "assembly": str(fa_b_sheet),
                "isolate": "BOB-SHEET",
                "specimen": "SPEC-B",
            }
        ],
        owner_user_id="bob",
    )
    assert sample_owner(home, "BOB-SHEET") == "bob"
    with SpecimenService(home / "data" / "bacmap.sqlite") as spec_svc:
        spec_b = spec_svc.get("SPEC-B")
    assert spec_b is not None and spec_b["owner_user_id"] == "bob"

    # Bob attempting to link a new row to Alice's SPEC-A must fail closed before writing samples.tsv
    with pytest.raises(ValueError, match="specimen 'SPEC-A' belongs to another user"):
        samples_registry.register_sample_sheet_rows(
            home,
            [
                {
                    "sample": "BOB-BAD",
                    "species": "SAL",
                    "assembly": str(fa_b_bad),
                    "isolate": "BOB-BAD",
                    "specimen": "SPEC-A",
                }
            ],
            owner_user_id="bob",
        )
    assert all(r["sample"] != "BOB-BAD" for r in samples_registry.list_libraries(home))
    assert sample_owner(home, "ALICE-01") == "alice"


def test_w12_s06_1_unowned_legacy_rows_not_hijacked_by_later_user(tmp_path: Path) -> None:
    home = tmp_path / "home"
    fa_leg = tmp_path / "LEGACY-01.fasta"
    fa_leg.write_text(">c1\nAAAATTTT\n", encoding="utf-8")
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        f"LEGACY-01\tSAL\t\t\t\t{fa_leg}\tLEGACY-01\tunknown\t\tSPEC-LEG\n",
        encoding="utf-8",
    )

    bob_dir = tmp_path / "bob_dir"
    bob_dir.mkdir()
    (bob_dir / "BOB-01.fasta").write_text(">c1\nCCCCGGGG\n", encoding="utf-8")
    samples_registry.register_fastas(home, bob_dir, species="SAL", owner_user_id="bob")

    # Bob owns BOB-01, but untouched LEGACY-01 and SPEC-LEG must remain unowned
    assert sample_owner(home, "BOB-01") == "bob"
    assert sample_owner(home, "LEGACY-01") == ""
    with (
        IsolateService(home / "data" / "bacmap.sqlite") as iso_svc,
        SpecimenService(home / "data" / "bacmap.sqlite") as spec_svc,
    ):
        assert iso_svc.get("LEGACY-01") is None
        assert spec_svc.get("SPEC-LEG") is None


# ---------------------------------------------------------------------------
# W12-S06-2: runner.deploy() vs samples_registry lock coordination, stable
#            lock inode across swaps, and locked delete_isolate
# ---------------------------------------------------------------------------


def test_w12_s06_2_deploy_and_register_serialize_without_lost_updates_or_inode_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, deployed = _s06_setup_home(tmp_path, monkeypatch, "home_lock")
    d_old = tmp_path / "d_old"
    d_old.mkdir()
    (d_old / "S_OLD.fasta").write_text(">c1\nACGT\n", encoding="utf-8")
    samples_registry.register_fastas(home, d_old, species="SAL")

    d_new = tmp_path / "d_new"
    d_new.mkdir()
    (d_new / "S_NEW.fasta").write_text(">c1\nTGCA\n", encoding="utf-8")

    # Synchronize deterministically: deploy enters its copy2 of samples.tsv while holding
    # the shared lock, triggers the writer thread, and releases the lock only after swap.
    # The writer must block until deploy completes and then append S_NEW without loss.
    deploy_copied = threading.Event()
    writer_started = threading.Event()
    orig_copy2 = shutil.copy2

    def hooked_copy2(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        res = orig_copy2(src, dst, *args, **kwargs)
        if Path(src).name == "samples.tsv" and not deploy_copied.is_set():
            deploy_copied.set()
            writer_started.wait(timeout=5.0)
        return res

    writer_errors: list[BaseException] = []

    def writer() -> None:
        try:
            deploy_copied.wait(timeout=5.0)
            writer_started.set()
            samples_registry.register_fastas(home, d_new, species="SAL")
        except BaseException as exc:  # pragma: no cover - assertion target
            writer_errors.append(exc)

    monkeypatch.setattr(shutil, "copy2", hooked_copy2)
    t = threading.Thread(target=writer)
    t.start()
    try:
        wf_runner.deploy(force=True)
    finally:
        t.join(timeout=10.0)

    assert not t.is_alive()
    assert not writer_errors, writer_errors
    after_samples = [r["sample"] for r in samples_registry.list_libraries(home)]
    assert after_samples == ["S_OLD", "S_NEW"]

    # Lock inode via legacy config/samples.tsv.lock stays identical across deploy() swaps,
    # and an external flock holder on config/samples.tsv.lock blocks a concurrent deploy().
    legacy_lock = deployed / "config" / "samples.tsv.lock"
    assert legacy_lock.exists()
    ino_before = legacy_lock.stat().st_ino
    wf_runner.deploy(force=True)
    ino_after = legacy_lock.stat().st_ino
    assert ino_before == ino_after

    # Verify external flock holder actually blocks concurrent flock on the refreshed path
    fh1 = legacy_lock.open("a+", encoding="utf-8")
    try:
        fcntl.flock(fh1.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh2 = legacy_lock.open("a+", encoding="utf-8")
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fh2.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            fh2.close()
    finally:
        fcntl.flock(fh1.fileno(), fcntl.LOCK_UN)
        fh1.close()

    # Verify delete_isolate holds _samples_table_lock
    import inspect

    assert "_samples_table_lock(" in inspect.getsource(samples_registry.delete_isolate)


# ---------------------------------------------------------------------------
# W12-S06-3: rules/snp.smk::phylo_tree handles clonal outbreak cohorts
#            (N_KEPT < 4) and 1-site SNP alignments (-st DNA) while keeping
#            UFBoot for alignments with N_KEPT >= 4
# ---------------------------------------------------------------------------


def _s06_run_phylo_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    fasta_content: str,
    sample_ids: list[str],
) -> tuple[int, str, Path, Path]:
    home, deployed = _s06_setup_home(tmp_path, monkeypatch, f"home_snp_{case_name}")
    rows = ["sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum"]
    for sid in sample_ids:
        r1 = home / f"{sid}_R1.fastq.gz"
        r2 = home / f"{sid}_R2.fastq.gz"
        r1.write_bytes(b"")
        r2.write_bytes(b"")
        rows.append(f"{sid}\tSAL\t{r1}\t{r2}\t\t\t{sid}\tilm\t")
    (deployed / "config" / "samples.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")

    snp_dir = home / "results" / "snp" / "salmonella"
    snp_dir.mkdir(parents=True, exist_ok=True)
    (snp_dir / "core_snps.fasta").write_text(fasta_content, encoding="utf-8")

    tree = snp_dir / "core.treefile"
    report = snp_dir / "core.iqtree"
    runner = wf_runner.WorkflowRunner(deployed_dir=deployed, timeout=120)
    res = runner.run([str(tree)], cores=1)
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    return res.returncode, combined, tree, report


def test_w12_s06_3_snp_phylo_tree_clonal_outbreak_and_one_site_alignments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # (a) 4 identical clonal outbreak strains sharing 10 SNPs vs reference (N_KEPT=2 < 4)
    rc_a, out_a, tree_a, rep_a = _s06_run_phylo_tree(
        tmp_path,
        monkeypatch,
        "clonal4",
        ">S1\nACGTACGTAC\n>S2\nACGTACGTAC\n>S3\nACGTACGTAC\n>S4\nACGTACGTAC\n",
        ["S1", "S2", "S3", "S4"],
    )
    assert rc_a == 0, out_a[-1500:]
    assert tree_a.is_file() and tree_a.read_text(encoding="utf-8").strip().endswith(";")
    assert rep_a.is_file() and rep_a.stat().st_size > 0

    # (b) 3 identical + 1 differing at 1 site (N_KEPT=3 < 4)
    rc_b, out_b, tree_b, rep_b = _s06_run_phylo_tree(
        tmp_path,
        monkeypatch,
        "clonal3p1",
        ">S1\nACGTACGTAC\n>S2\nACGTACGTAC\n>S3\nACGTACGTAC\n>S4\nACGTACGTAT\n",
        ["S1", "S2", "S3", "S4"],
    )
    assert rc_b == 0, out_b[-1500:]
    assert tree_b.is_file() and tree_b.read_text(encoding="utf-8").strip().endswith(";")
    assert rep_b.is_file() and rep_b.stat().st_size > 0

    # (c) 4 distinct strains differing at 1 SNP site (requires -st DNA; N_KEPT=4 -> UFBoot runs)
    rc_c, out_c, tree_c, rep_c = _s06_run_phylo_tree(
        tmp_path,
        monkeypatch,
        "onesite4",
        ">S1\nA\n>S2\nC\n>S3\nG\n>S4\nT\n",
        ["S1", "S2", "S3", "S4"],
    )
    assert rc_c == 0, out_c[-1500:]
    assert tree_c.is_file() and tree_c.read_text(encoding="utf-8").strip().endswith(";")
    assert "Ultrafast bootstrap" in rep_c.read_text(encoding="utf-8") or "-bb 1000" in out_c


# ---------------------------------------------------------------------------
# W12-S06-4: preflight.smk invalidation on .bacmap_request.json /
#            BACMAP_PIPELINE_MANIFEST, empty BACMAP_AMRFINDER_DB="",
#            and whitespace tool_selection fallback to db_selection
# ---------------------------------------------------------------------------


def test_w12_s06_4_preflight_invalidation_empty_amrfinder_env_and_selection_whitespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, deployed = _s06_setup_home(tmp_path, monkeypatch, "home_pre")
    fa = home / "S1.fasta"
    fa.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    (deployed / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\n"
        f"S1\tSAL\t\t\t\t{fa}\tS1\tasm\t\n",
        encoding="utf-8",
    )

    workdir = home / "results"
    workdir.mkdir(parents=True, exist_ok=True)
    marker = workdir / ".database_preflight.json"
    marker.write_text(json.dumps({"ok": True}), encoding="utf-8")

    t_setup = time.time() - 120
    t_initial = time.time() - 60
    for path in (
        deployed / "config" / "config.yaml",
        deployed / "config" / "config.local.yaml",
        deployed / "config" / "samples.tsv",
        deployed / "config",
        home,
    ):
        os.utime(path, (t_setup, t_setup))
    os.utime(marker, (t_initial, t_initial))

    runner = wf_runner.WorkflowRunner(deployed_dir=deployed, timeout=60)

    # Without newer request/manifest, preflight marker is up to date
    dr_clean = runner.dry_run([str(marker)])
    assert dr_clean.returncode == 0, dr_clean.stderr[-1000:]
    assert "Nothing to be done" in (dr_clean.stdout + dr_clean.stderr)

    # (a1) Updating .bacmap_request.json inside WORKDIR must invalidate database_preflight
    req = workdir / ".bacmap_request.json"
    req.write_text(json.dumps({"samples": ["S1"], "annotation": True}), encoding="utf-8")
    dr_req = runner.dry_run([str(marker)])
    combined_req = dr_req.stdout + dr_req.stderr
    assert dr_req.returncode == 0, combined_req[-1000:]
    assert "rule database_preflight:" in combined_req

    # (a2) Backdating .bacmap_request.json and updating BACMAP_PIPELINE_MANIFEST
    #      must also invalidate database_preflight
    os.utime(req, (t_setup, t_setup))
    manifest = workdir / ".bacmap_pipeline.json"
    manifest.write_text(
        json.dumps(
            {
                "enabled_modules": ["species", "annotation"],
                "compiled_config": {"annotation": True},
            }
        ),
        encoding="utf-8",
    )
    dr_pm = runner.dry_run(
        [str(marker)],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": str(manifest)},
    )
    combined_pm = dr_pm.stdout + dr_pm.stderr
    assert dr_pm.returncode == 0, combined_pm[-1000:]
    assert "rule database_preflight:" in combined_pm

    # (b) Empty BACMAP_AMRFINDER_DB="" must fall back to <home>/data/db/amrfinderplus (not ".")
    dr_amr = runner.dry_run(
        [str(workdir / "S1" / "amr" / "amrfinderplus.tsv")],
        env_overrides={"BACMAP_AMRFINDER_DB": ""},
    )
    combined_amr = dr_amr.stdout + dr_amr.stderr
    assert dr_amr.returncode == 0, combined_amr[-1000:]
    expected_db = str(home / "data" / "db" / "amrfinderplus")
    assert expected_db in combined_amr
    assert "-d ." not in combined_amr and "-d '.'" not in combined_amr

    # (c) Whitespace-only tool_selection falls through to legacy db_selection
    resolved = resolve_tool_selection_path(
        {"tool_selection": "   ", "db_selection": "config/legacy_custom.yaml"},
        home,
        env={},
    )
    assert resolved == home / "config" / "legacy_custom.yaml"


# ---------------------------------------------------------------------------
# W12-S06-5: samples_registry._merge_registration accepts and upgrades valid
#            legacy hybrid subset checksums during idempotent re-registration
# ---------------------------------------------------------------------------


def test_w12_s06_5_legacy_hybrid_row_idempotent_reregistration_upgrades_checksum(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    r1, r2 = _s06_write_reads(tmp_path / "reads", "H1")
    lr = tmp_path / "reads" / "H1_ont.fastq.gz"
    lr.write_text("@lr\n" + "ACGT" * 400 + "\n+\n" + "I" * 1600 + "\n", encoding="utf-8")

    # Seed legacy hybrid row whose checksum only covers R1+R2
    legacy_sum = samples_registry._checksum([r1, r2])
    full_sum = samples_registry._checksum([r1, r2, lr])
    assert legacy_sum != full_sum

    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True)
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        f"H1\tSAL\t{r1}\t{r2}\t{lr}\t\tH1\tnanopore\t{legacy_sum}\t\n",
        encoding="utf-8",
    )

    out = samples_registry.register_sample_sheet_rows(
        home,
        [
            {
                "sample": "H1",
                "species": "SAL",
                "R1": str(r1),
                "R2": str(r2),
                "longread": str(lr),
            }
        ],
    )
    assert out["samples"] == ["H1"] and out["added"] == 0 and out["reused"] == 1
    libs = samples_registry.list_libraries(home)
    assert len(libs) == 1 and libs[0]["checksum"] == full_sum

    # Genuinely inconsistent stored checksum must still fail closed
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        f"H1\tSAL\t{r1}\t{r2}\t{lr}\t\tH1\tnanopore\tdeadbeef00000000\t\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="dataset id collision"):
        samples_registry.register_sample_sheet_rows(
            home,
            [
                {
                    "sample": "H1",
                    "species": "SAL",
                    "R1": str(r1),
                    "R2": str(r2),
                    "longread": str(lr),
                }
            ],
        )

# ==========================================================================
# Slice S07
# ==========================================================================

_S07_SCRIPTS_DIR = Path(proc.__file__).resolve().parent / "scripts"


def _s07_load_script(name: str) -> ModuleType:
    path = _S07_SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_w12_s07_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _s07_make_spawner_tool(path: Path, pid_file: Path) -> Path:
    """Create a fake CLI that spawns a sleeping grandchild and hangs."""
    script = (
        "#!/usr/bin/env python3\n"
        "import subprocess, time\n"
        "from pathlib import Path\n"
        'child = subprocess.Popen(["sleep", "30"])\n'
        f"Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _s07_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.is_file():
        try:
            text = stat_file.read_text(encoding="utf-8", errors="replace")
            after_comm = text.rsplit(")", 1)[1].lstrip()
            if after_comm and after_comm[0] in {"Z", "X"}:
                return False
        except OSError:
            return False
    return True


def _s07_kill_if_alive(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def _s07_write_disk_cgmlst(sample_dir: Path, sample_id: str, scheme: str) -> None:
    typing_dir = sample_dir / "typing"
    typing_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "gmlst-typing-v1",
        "data": [
            {
                "sample_id": sample_id,
                "scheme": scheme,
                "st": "-",
                "allele_calls": {
                    "L1": {"call_type": "exact", "allele_id": 1},
                    "L2": {"call_type": "exact", "allele_id": 2},
                },
            }
        ],
    }
    (typing_dir / "cgmlst.json").write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------------------
# W12-S07-1: trace_exchange.py corrupt GOM, custom/disk RED QC, symlinks, non-finite
# ---------------------------------------------------------------------------


def test_w12_s07_1_corrupt_gom_row_does_not_poison_valid_cgmlst(tmp_path: Path) -> None:
    db = tmp_path / "gom.sqlite"
    ensure_gom_schema(db)
    conn = sqlite3.connect(db)
    conn.execute(
        """
        INSERT INTO genome_objects (
            object_id, object_type, version, schema_version,
            created_at, created_by, payload_json, organism, strain_id
        ) VALUES (?, 'analysis', 1, '1', '2026-01-01', 'test', ?, 'SEN', 'S_GOOD')
        """,
        (
            "cg:S_GOOD",
            json.dumps(
                {
                    "analysis_type": "cgmlst_profile",
                    "scheme": "senterica_2",
                    "alleles": {"L1": 1, "L2": 2},
                    "n_total": 2,
                    "n_called": 2,
                }
            ),
        ),
    )
    conn.execute(
        """
        INSERT INTO genome_objects (
            object_id, object_type, version, schema_version,
            created_at, created_by, payload_json, organism, strain_id
        ) VALUES (?, 'analysis', 1, '1', '2026-01-02', 'test', ?, 'SEN', 'S_CORRUPT')
        """,
        ("amr:S_CORRUPT", "{truncated invalid json"),
    )
    conn.commit()
    conn.close()

    loaded = te._load_gom_cgmlst_profiles(tmp_path)
    assert "S_GOOD" in loaded
    assert loaded["S_GOOD"]["scheme"] == "senterica_2"


def test_w12_s07_1_custom_and_disk_red_qc_blocked_in_export_and_compare(
    tmp_path: Path,
) -> None:
    # 1) Custom-threshold RED checkm2.json (completeness=92 passes default 90, but marked red)
    sid_custom = "S_CUSTOM_RED"
    sdir_custom = tmp_path / "results" / sid_custom
    _s07_write_disk_cgmlst(sdir_custom, sid_custom, "senterica_2")
    (sdir_custom / "qc").mkdir(parents=True, exist_ok=True)
    (sdir_custom / "qc" / "checkm2.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "source": "checkm2_qc",
                "completeness": 92.0,
                "contamination": 1.0,
                "qc_status": "red",
                "blocks_downstream": True,
                "genome_qc": {
                    "status": "red",
                    "label": "质控未通过",
                    "blocks_downstream": True,
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="CheckM2 genome QC \\(red\\)"):
        te.export_trace_bundle(tmp_path, sid_custom, include_skf=False)

    # 2) Valid green isolate + default-red disk isolate (no gom.sqlite index)
    sid_green = "S_GREEN"
    sdir_green = tmp_path / "results" / sid_green
    _s07_write_disk_cgmlst(sdir_green, sid_green, "senterica_2")
    (sdir_green / "qc").mkdir(parents=True, exist_ok=True)
    (sdir_green / "qc" / "checkm2.json").write_text(
        json.dumps({"status": "ok", "completeness": 98.5, "contamination": 0.5}),
        encoding="utf-8",
    )

    sid_disk_red = "S_DISK_RED"
    sdir_red = tmp_path / "results" / sid_disk_red
    _s07_write_disk_cgmlst(sdir_red, sid_disk_red, "senterica_2")
    (sdir_red / "qc").mkdir(parents=True, exist_ok=True)
    (sdir_red / "qc" / "checkm2.json").write_text(
        json.dumps({"status": "ok", "completeness": 40.0, "contamination": 35.0}),
        encoding="utf-8",
    )

    local_ids = [p.sample_id for p in te._iter_local_cgmlst_profiles(tmp_path, "senterica_2")]
    assert local_ids == [sid_green]


def test_w12_s07_1_resolve_exported_bundle_rejects_symlinks_and_handles_nonfinite(
    tmp_path: Path,
) -> None:
    exp = te.exports_dir(tmp_path)
    exp.mkdir(parents=True)
    real_bundle = exp / "z_S1_trc_1111222233334444.bacmap-trace.zip"
    write_trace_bundle(
        real_bundle,
        TraceBundleManifest(bundle_id="trc_1111222233334444", sample_id="S1"),
        cgmlst_payload={"scheme": "senterica_2", "alleles": {"L1": 1}},
    )
    # Symlink sorting BEFORE real_bundle must be skipped, not returned or blocking real_bundle
    sym = exp / "a_alias_trc_1111222233334444.bacmap-trace.zip"
    sym.symlink_to(real_bundle)

    with pytest.raises(FileNotFoundError):
        te.resolve_exported_bundle(tmp_path, sym.name)
    assert te.resolve_exported_bundle(tmp_path, "trc_1111222233334444") == real_bundle.resolve()

    # Non-finite floats and corrupt kmer_size must not crash with OverflowError/ValueError
    assert te._safe_nonneg_int(float("inf")) is None
    assert te._safe_nonneg_int(float("-inf")) is None
    assert te._safe_nonneg_int(float("nan")) is None
    prof = te._payload_to_cgmlst_profile(
        {"scheme": "senterica_2", "alleles": {"L1": float("inf"), "L2": 5}, "n_total": 2},
        "S_INF",
    )
    assert prof is not None
    assert prof.alleles == {"L1": None, "L2": 5}
    assert prof.n_called == 1

    sdir = tmp_path / "results" / "S_BAD_KMER"
    (sdir / "snv").mkdir(parents=True)
    (sdir / "snv" / "ska_status.json").write_text(
        json.dumps({"status": "ok", "kmer_size": "bad"}), encoding="utf-8"
    )
    ctx: dict[str, Any] = {
        "species_code": "",
        "species_name": "",
        "profile_key": "",
        "kmer_size": 0,
        "gate_status": "",
        "checkm2": None,
        "skf_path": None,
    }
    te._fill_ctx_from_ska_status(ctx, sdir, "S_BAD_KMER")
    assert ctx["kmer_size"] == 0


# ---------------------------------------------------------------------------
# W12-S07-2: Process-group timeout cleanup & stale/corrupt artifact prevention
# ---------------------------------------------------------------------------


def test_w12_s07_2_process_group_kills_grandchildren_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gspec_mod = _s07_load_script("run_gspec_typing")
    dec_mod = _s07_load_script("run_dec_typing")
    ska_mod = _s07_load_script("run_ska2_build")
    vendor_mod = _s07_load_script("vendor_cgmlst_schemes")

    contigs = tmp_path / "c.fa"
    contigs.write_text(">c\nACGT\n", encoding="utf-8")

    def _assert_killed(pid_file: Path, label: str) -> None:
        assert pid_file.is_file(), f"{label}: grandchild pid file missing"
        gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
        alive = _s07_pid_alive(gc_pid)
        _s07_kill_if_alive(gc_pid)
        assert not alive, f"{label}: grandchild pid={gc_pid} leaked alive after timeout"

    # 1) run_gspec_typing
    p1 = tmp_path / "gc1.pid"
    tool1 = _s07_make_spawner_tool(tmp_path / "gspec1", p1)
    r1 = gspec_mod._screen_and_type(
        str(tool1), contigs, "lmo_sero", tmp_path, timeout=1, kind="gene"
    )
    assert r1["status"] == "failed" and "timeout" in r1["error"]
    _assert_killed(p1, "run_gspec_typing")

    # 2) run_dec_typing
    p2 = tmp_path / "gc2.pid"
    bin2 = tmp_path / "bin2"
    bin2.mkdir()
    _s07_make_spawner_tool(bin2 / "gspec", p2)
    monkeypatch.setenv("PATH", f"{bin2}:{os.environ.get('PATH', '')}")
    rc2 = dec_mod.run(
        contigs, tmp_path / "dec.json", tmp_path / "dec_work", db="eco_dec", timeout=1
    )
    assert rc2 == 1
    _assert_killed(p2, "run_dec_typing")

    # 3) snv_surveillance
    p3 = tmp_path / "gc3.pid"
    tool3 = _s07_make_spawner_tool(tmp_path / "ska3", p3)
    s1 = tmp_path / "s1.skf"
    s2 = tmp_path / "s2.skf"
    s1.write_bytes(b"SKF1")
    s2.write_bytes(b"SKF2")
    r3 = snv_surveillance.compare_skf_with_cohort_detailed(s1, [s2], ska_bin=str(tool3), timeout=1)
    assert not r3.ok and "timed out" in r3.error
    _assert_killed(p3, "snv_surveillance")

    # 4) snp_pipeline
    p4 = tmp_path / "gc4.pid"
    tool4 = _s07_make_spawner_tool(tmp_path / "bcftools4", p4)
    with pytest.raises(RuntimeError, match="timed out"):
        snp_pipeline._run_bcftools_step(
            "mpileup", ["mpileup"], bcftools=str(tool4), env=dict(os.environ), timeout=1
        )
    _assert_killed(p4, "snp_pipeline")

    # 5) run_ska2_build
    p5 = tmp_path / "gc5.pid"
    tool5 = _s07_make_spawner_tool(tmp_path / "ska5", p5)
    sp_json = tmp_path / "sp.json"
    sp_json.write_text(
        json.dumps({"species": "Salmonella enterica", "confidence": "high"}),
        encoding="utf-8",
    )
    cm_json = tmp_path / "cm.json"
    cm_json.write_text(
        json.dumps({"status": "ok", "completeness": 98.0, "contamination": 0.5}),
        encoding="utf-8",
    )
    monkeypatch.setattr(ska_mod, "find_ska_binary", lambda: str(tool5))
    rc5 = ska_mod.run(
        sample="S1",
        contigs=contigs,
        species_json=sp_json,
        checkm2_json=cm_json,
        out_status=tmp_path / "ska_st.json",
        out_skf=tmp_path / "S1.skf",
        timeout=1,
    )
    assert rc5 == 0
    assert json.loads((tmp_path / "ska_st.json").read_text(encoding="utf-8"))["status"] == "failed"
    _assert_killed(p5, "run_ska2_build")

    # 6) vendor_cgmlst_schemes
    p6 = tmp_path / "gc6.pid"
    tool6 = _s07_make_spawner_tool(tmp_path / "gmlst6", p6)
    with pytest.raises(RuntimeError, match="timed out"):
        vendor_mod._download_scheme(str(tool6), "senterica_2", tmp_path / "senterica_2", timeout=1)
    _assert_killed(p6, "vendor_cgmlst_schemes")

    # 7) trace_exchange._compare_colliding_peer
    p7 = tmp_path / "gc7.pid"
    tool7 = _s07_make_spawner_tool(tmp_path / "ska7", p7)
    q_skf = tmp_path / "q7.skf"
    peer_skf = tmp_path / "results" / "S7" / "snv" / "S7.skf"
    peer_asm = tmp_path / "results" / "S7" / "assembly" / "S7.fasta"
    peer_skf.parent.mkdir(parents=True)
    peer_asm.parent.mkdir(parents=True)
    q_skf.write_bytes(b"QUERY")
    peer_skf.write_bytes(b"PEER-DIFF")
    peer_asm.write_text(">c\nACGT\n", encoding="utf-8")
    manifest = TraceBundleManifest(bundle_id="trc_1111222233334444", sample_id="S7")
    r7 = te._compare_colliding_peer(
        tmp_path, q_skf, {}, peer_skf, manifest,
        ska_bin=str(tool7), threads=1, default_kmer=31, notes=[], timeout=1,
    )
    assert r7 is None
    _assert_killed(p7, "trace_exchange._compare_colliding_peer")


def test_w12_s07_2_snp_pipeline_cleans_vcf_and_stale_csi_on_index_failure(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_bcf = bin_dir / "bcftools"
    fake_bcf.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\nfrom pathlib import Path\n"
        "sub = sys.argv[1]\n"
        "if sub in ('mpileup', 'call', 'reheader', 'view'):\n"
        "    out = sys.argv[sys.argv.index('-o') + 1]\n"
        "    Path(out).write_bytes(b'PARTIAL-VCF')\n"
        "    sys.exit(0)\n"
        "if sub == 'index':\n"
        "    sys.stderr.write('index failed\\n')\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_bcf.chmod(fake_bcf.stat().st_mode | stat.S_IXUSR)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    vcfgz = out_dir / "joint.vcf.gz"
    stale_csi = Path(f"{vcfgz}.csi")
    stale_csi.write_bytes(b"STALE-INDEX")

    with pytest.raises(RuntimeError, match="index failed"):
        snp_pipeline.run_joint_variant_calling(
            ref="ref.fa",
            samples=["S1", "S2"],
            bams=["s1.bam", "s2.bam"],
            out_dir=out_dir,
            vcfgz=vcfgz,
            pixi_bin=str(bin_dir),
        )
    assert not vcfgz.exists()
    assert not stale_csi.exists()
    assert list(out_dir.glob("joint.*.bcf")) == []


def test_w12_s07_2_gspec_sanitizes_cluster_pct_and_populates_gene_error(
    tmp_path: Path,
) -> None:
    gspec_mod = _s07_load_script("run_gspec_typing")
    doc = {
        "schema": "gspec.cluster/1",
        "files": [
            {
                "best": {"locus": "OL1", "type": "O1", "phenotype": "O1"},
                "phenotypes": {
                    "o_group": {
                        "phenotype": "O1",
                        "confidence": "high",
                        "winner_locus": "OL1",
                        "winner_coverage_pct": float("nan"),
                        "winner_identity_pct": float("inf"),
                    }
                },
                "loci": [],
            }
        ],
    }
    res = gspec_mod._cluster_result(doc)
    dumped = json.dumps(res, allow_nan=False)
    assert "NaN" not in dumped and "Infinity" not in dumped
    assert res["phenotypes"]["o_group"]["winner_coverage_pct"] == 0.0
    assert res["phenotypes"]["o_group"]["winner_identity_pct"] == 0.0

    fake_gspec = tmp_path / "gspec"
    fake_gspec.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(2)\n", encoding="utf-8")
    fake_gspec.chmod(fake_gspec.stat().st_mode | stat.S_IXUSR)
    contigs = tmp_path / "c.fa"
    contigs.write_text(">c\nACGT\n", encoding="utf-8")
    gene_fail = gspec_mod._screen_and_type(
        str(fake_gspec), contigs, "lmo_sero", tmp_path, timeout=5, kind="gene"
    )
    assert gene_fail["status"] == "failed"
    assert gene_fail["returncode"] == 2
    assert "exited with 2" in gene_fail["error"]


# ---------------------------------------------------------------------------
# W12-S07-3: generate_snp_matrix.py min-qual, malformed GT & streaming memory
# ---------------------------------------------------------------------------


def test_w12_s07_3_snp_matrix_rejects_nonfinite_qual_bad_gt_and_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _s07_load_script("generate_snp_matrix")

    # 1) Non-finite min_qual rejected
    vcf = tmp_path / "small.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"
        "chr1\t10\t.\tA\tG\t60\tPASS\t.\tGT\t1/1\t0/0\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="finite"):
        mod.read_vcf(str(vcf), min_qual=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        mod.stream_vcf_matrix(str(vcf), min_qual=float("inf"))

    monkeypatch.setattr(
        sys,
        "argv",
        ["generate_snp_matrix.py", str(vcf), str(tmp_path / "o.fa"), "--min-qual", "nan"],
    )
    assert mod.main() == 2

    # 2) Malformed/out-of-range alleles in any position become N
    assert mod.genotype_to_allele("1/foo", "A", ["G"]) == "N"
    assert mod.genotype_to_allele("1/99", "A", ["G"]) == "N"
    assert mod.genotype_to_allele("1/-1", "A", ["G"]) == "N"
    assert mod.genotype_to_allele("0/1", "A", ["G"]) == "G"
    assert mod.genotype_to_allele("0/0", "A", ["G"]) == "A"

    # 3) Streaming builder stays well below old 143x memory blowup (50 x 10k -> <5 MB)
    n_samples = 50
    n_sites = 10_000
    big_vcf = tmp_path / "big.vcf"
    header_samples = "\t".join(f"S{i}" for i in range(n_samples))
    gt_row = "\t".join(
        f"{'1/1' if i % 5 == 0 else '0/0'}:45:0,45:99:255,135,0"
        for i in range(n_samples)
    )
    with big_vcf.open("w", encoding="utf-8") as fh:
        fh.write("##fileformat=VCFv4.2\n")
        fh.write(f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{header_samples}\n")
        for pos in range(1, n_sites + 1):
            fh.write(
                f"chr1\t{pos}\t.\tA\tG\t99.0\tPASS\tDP=2000;AF=0.2;MQ=60\tGT:DP:AD:GQ:PL\t{gt_row}\n"
            )

    tracemalloc.start()
    samples, seqs, n_qual, n_kept = mod.stream_vcf_matrix(str(big_vcf), 30.0)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert len(samples) == n_samples
    assert n_qual == n_sites and n_kept == n_sites
    assert seqs[0] == bytearray(b"G" * n_sites)
    assert seqs[1] == bytearray(b"A" * n_sites)
    assert peak < 5_000_000, f"Expected <5 MB peak memory for streaming, got {peak / 1e6:.2f} MB"


# ---------------------------------------------------------------------------
# W12-S07-4: preflight stale marker/BOM/symlink, taxonomy validation, collect_summary, gmlst scheme
# ---------------------------------------------------------------------------


def test_w12_s07_4_preflight_removes_stale_marker_on_unk_handles_bom_and_rel_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = (_S07_SCRIPTS_DIR / "preflight_databases.py").read_text(encoding="utf-8")
    assert "from __future__" not in src

    # 1) Stale .database_preflight.json removed + failed sidecar written on UNK species
    home = tmp_path / "home"
    workdir = tmp_path / "work"
    (home / "workflows" / "bacmap" / "config").mkdir(parents=True)
    workdir.mkdir(parents=True)
    samples_tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    # UTF-8 BOM samples.tsv with UNK species!
    samples_tsv.write_bytes(b"\xef\xbb\xbfsample\tspecies\nS1\tUNK\n")
    stale_ok = workdir / ".database_preflight.json"
    stale_ok.write_text('{"ok": true, "stale": true}', encoding="utf-8")

    smk = SimpleNamespace(
        params=SimpleNamespace(
            home=str(home),
            workdir=str(workdir),
            samples="S1",
            samples_file=str(samples_tsv),
        ),
        config={},
        output=[str(stale_ok)],
    )
    preflight_path = str(_S07_SCRIPTS_DIR / "preflight_databases.py")
    with pytest.raises(SystemExit) as excinfo:
        exec(compile(src, preflight_path, "exec"), {"snakemake": smk})  # noqa: S102
    assert excinfo.value.code == 1
    assert not stale_ok.exists()
    sidecar = workdir / ".database_preflight.failed.json"
    assert sidecar.is_file()
    assert json.loads(sidecar.read_text(encoding="utf-8"))["unknown_samples"] == ["S1"]

    # 2) _staged_home resolves relative samples_file so symlink is never broken
    ns: dict[str, Any] = {}
    exec(  # noqa: S102
        compile(src.replace("\nmain()", "\n"), preflight_path, "exec"),
        ns,
    )
    rel_root = tmp_path / "rel_case"
    (rel_root / "h" / "workflows" / "bacmap" / "config").mkdir(parents=True)
    (rel_root / "w").mkdir(parents=True)
    (rel_root / "custom.tsv").write_text("sample\tspecies\nS1\tSEN\n", encoding="utf-8")
    monkeypatch.chdir(rel_root)
    staged = ns["_staged_home"](Path("h"), Path("custom.tsv"), Path("w"))
    assert staged is not None
    staged_tsv = staged / "workflows" / "bacmap" / "config" / "samples.tsv"
    assert staged_tsv.is_symlink() and staged_tsv.is_file()


def test_w12_s07_4_taxonomy_validation_drops_stale_and_rejects_empty_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _s07_load_script("run_taxonomy_validation")
    out = tmp_path / "validation.json"
    out.write_text('{"status": "ok"}', encoding="utf-8")
    assert mod.run(tmp_path / "missing.fa", out, threads=1, timeout=10) == 2
    assert not out.exists()

    contigs = tmp_path / "c.fa"
    contigs.write_text(">c\nACGT\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_gside = bin_dir / "gside"
    fake_gside.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\nfrom pathlib import Path\n"
        "od = Path(sys.argv[sys.argv.index('--output-dir') + 1])\n"
        "(od / 'validation.json').write_text('', encoding='utf-8')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_gside.chmod(fake_gside.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("BACMAP_TAXONOMY_BIN", str(bin_dir))
    monkeypatch.setenv("CHECKM2DB", str(tmp_path))
    monkeypatch.setenv("GTDBTK_DATA_PATH", str(tmp_path))
    rc = mod.run(contigs, out, threads=1, timeout=10)
    assert rc == 1
    assert not out.exists()


def test_w12_s07_4_collect_summary_tax_val_green_and_corrupt_utf8(tmp_path: Path) -> None:
    src = (_S07_SCRIPTS_DIR / "collect_summary.py").read_text(encoding="utf-8")
    assert "from __future__" not in src

    missing = tmp_path / "missing"
    sp = tmp_path / "sp.json"
    sp.write_text(json.dumps({"species": "Salmonella enterica"}), encoding="utf-8")
    gspec_empty = tmp_path / "gspec.json"
    gspec_empty.write_text(json.dumps({"status": "empty", "databases": {}}), encoding="utf-8")
    tax_val = tmp_path / "validation.json"
    tax_doc = {
        "status": "failed",
        "reason": "gtdbtk failed",
        "checkm2": {"completeness": 99.2, "contamination": 0.4},
    }
    tax_val.write_text(json.dumps(tax_doc), encoding="utf-8")
    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x01")
    bad_ann = tmp_path / "ann.json"
    bad_ann.write_text(json.dumps({"summary": "not_a_dict"}), encoding="utf-8")

    out = tmp_path / "summary.json"
    smk = SimpleNamespace(
        wildcards=SimpleNamespace(sample="S1"),
        input=SimpleNamespace(
            qc_json=str(bad_utf8),
            assembly_stats=str(missing),
            quast=str(missing),
            species_id=str(sp),
            taxonomy_validation=str(tax_val),
            gspec_typing=str(gspec_empty),
            annotation=str(bad_ann),
        ),
        output=SimpleNamespace(summary=str(out)),
        config={},
    )
    collect_path = str(_S07_SCRIPTS_DIR / "collect_summary.py")
    exec(compile(src, collect_path, "exec"), {"snakemake": smk})  # noqa: S102
    summary = json.loads(out.read_text(encoding="utf-8"))
    expected = extract_genome_qc_from_summary({"steps": {"taxonomy_validation": tax_doc}})
    assert expected is not None and expected.status == "green"
    assert summary["genome_qc"]["status"] == "green"


def test_w12_s07_4_gmlst_batch_rejects_scheme_traversal_and_empty_inputs(
    tmp_path: Path,
) -> None:
    mod = _s07_load_script("run_gmlst_typing")
    called = False

    def fail_if_called(*_a: Any, **_kw: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("gmlst must not run on invalid scheme or empty batch")

    mod._run = fail_if_called
    out = tmp_path / "sub" / "out.json"
    rc = mod.run_cgmlst_batch(
        ["c1.fa"],
        out,
        scheme="../../escaped_scheme",
        samples=["S1"],
        threads=1,
        max_workers=1,
        candidate_cap=0,
    )
    assert rc == 1 and not called
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["data"][0]["status"] == "FAILED"
    assert "invalid cgmlst scheme" in payload["data"][0]["error"]

    rc_empty = mod.run_cgmlst_batch(
        [],
        tmp_path / "sub" / "empty.json",
        scheme="senterica_2",
        samples=[],
        threads=1,
        max_workers=1,
        candidate_cap=0,
    )
    assert rc_empty == 1 and not called


# ---------------------------------------------------------------------------
# W12-S07-5: cgmlst_profiles, generate_cgmlst_summary, fetch/verify refs, run_recombination
# ---------------------------------------------------------------------------


def test_w12_s07_5_cgmlst_profiles_single_parse_scheme_and_id_guards(tmp_path: Path) -> None:
    def _write_cg(path: Path, sid: str, scheme: str, allele: int) -> None:
        path.write_text(
            json.dumps(
                {
                    "schema_version": "gmlst-typing-v1",
                    "data": [
                        {
                            "sample_id": sid,
                            "scheme": scheme,
                            "st": "1",
                            "allele_calls": {"L1": {"call_type": "exact", "allele_id": allele}},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    p1 = tmp_path / "s1.json"
    p2 = tmp_path / "s2.json"
    p_noscheme = tmp_path / "s3.json"
    _write_cg(p1, "S1", "senterica_2", 1)
    _write_cg(p2, "", "senterica_2", 2)  # blank JSON sample_id falls back to entry sample_id
    _write_cg(p_noscheme, "S3", "", 3)

    # Mixed named + missing scheme rejected
    with pytest.raises(ValueError, match="missing scheme"):
        cgmlst_profiles.build_cgmlst_profiles([("S1", p1), ("S3", p_noscheme)])

    # Duplicate sample IDs rejected
    with pytest.raises(ValueError, match="duplicate sample_id"):
        cgmlst_profiles.build_cgmlst_profiles([("S1", p1), ("S1_dup", p1)])

    # Single json.loads per JSON file + fallback entry sample_id populated
    real_loads = json.loads
    call_count = 0

    def counting_loads(*a: Any, **kw: Any) -> Any:
        nonlocal call_count
        call_count += 1
        return real_loads(*a, **kw)

    with mock.patch("json.loads", side_effect=counting_loads):
        tsv, meta = cgmlst_profiles.build_cgmlst_profiles([("S1", p1), ("S2", p2)])
    assert call_count == 2, f"Expected 1 json.loads per file (2 total), got {call_count}"
    assert meta["profile_samples"] == ["S1", "S2"]
    assert tsv.splitlines()[2].startswith("S2\tsenterica_2\t1\t2")


def test_w12_s07_5_cgmlst_summary_streaming_id0_and_finite_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _s07_load_script("generate_cgmlst_summary")

    tree = tmp_path / "t.nwk"
    tree.write_text("(0:1,A:1,B:1);", encoding="utf-8")
    matrix = tmp_path / "m.json"
    matrix.write_text(
        json.dumps(
            {
                "nodes": [
                    {"id": 0},
                    {"id": 1, "members": ["A"]},
                    {"id": 2, "members": ["B"]},
                ],
                "matrix": [
                    [0, 1, 2],
                    [1, 0, float("nan")],
                    [2, float("nan"), 0],
                ],
            }
        ),
        encoding="utf-8",
    )
    profiles = tmp_path / "p.tsv"
    profiles.write_text(
        "File\tScheme\tST\tL1\n0\ts1\t-\t1\nA\ts1\t-\t1\nB\ts1\t-\t2\n",
        encoding="utf-8",
    )
    out = tmp_path / "out.json"
    monkeypatch.setattr(
        sys, "argv", ["generate_cgmlst_summary.py", str(tree), str(matrix), str(profiles), str(out)]
    )
    assert mod.main() == 0
    raw = out.read_text(encoding="utf-8")
    assert "NaN" not in raw and "Infinity" not in raw
    parsed = json.loads(raw)
    assert parsed["samples"] == ["0", "A", "B"]
    assert "A|B" not in parsed["allele_distances"]
    assert parsed["allele_distances"]["0|A"] == 1

    # Streaming missing_rate uses minimal memory on 200 x 3000 TSV (<5 MB vs old 41 MB)
    big_tsv = tmp_path / "big_profiles.tsv"
    header = "\t".join(["File", "Scheme", "ST", *(f"LOC_{i}" for i in range(3000))])
    row_cells = "\t".join(str(i) if i % 10 else "-" for i in range(3000))
    with big_tsv.open("w", encoding="utf-8") as fh:
        fh.write(header + "\n")
        for s in range(200):
            fh.write(f"S{s}\tsenterica_2\t-\t{row_cells}\n")
    tracemalloc.start()
    rate, n_loci = mod._profile_stats_from_file(big_tsv)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert rate == 0.1 and n_loci == 3000
    assert peak < 5_000_000, f"Expected <5 MB peak memory, got {peak / 1e6:.2f} MB"


def test_w12_s07_5_fetch_verify_refs_and_recombination_workdir_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetch_mod = _s07_load_script("fetch_reference_genomes")
    verify_mod = _s07_load_script("verify_reference_accessions")
    recomb_mod = _s07_load_script("run_recombination")

    # 1) fetch_reference_genomes rejects empty accessions & 0-byte existing files under --strict
    out_dir = tmp_path / "genomes"
    refs_dir = tmp_path / "refs"
    out_dir.mkdir()
    (out_dir / "zero.fa").write_text("", encoding="utf-8")
    manifest = tmp_path / "refs.yaml"
    manifest.write_text(
        "genomes:\n"
        "  empty_acc:\n"
        "    out: empty.fa\n"
        "    version: '1'\n"
        "    accessions: []\n"
        "  zero_existing:\n"
        "    out: zero.fa\n"
        "    version: '1'\n"
        "    accessions: ['NC_000001.1']\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        fetch_mod,
        "_fetch_fasta",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("offline")),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch_reference_genomes.py",
            "--manifest", str(manifest),
            "--out-dir", str(out_dir),
            "--refs-dir", str(refs_dir),
            "--strict",
        ],
    )
    assert fetch_mod.main() == 1
    assert not (out_dir / "empty.fa").exists()
    assert not (refs_dir / "manifest.json").exists()

    # 2) verify_reference_accessions URL-encodes email/accession safely
    captured_urls: list[str] = []

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

        def read(self, _n: int = -1) -> bytes:
            return json.dumps(
                {"result": {"uids": ["1"], "1": {"title": "Salmonella enterica"}}}
            ).encode("utf-8")

    monkeypatch.setattr(
        verify_mod.urllib.request,
        "urlopen",
        lambda req, timeout=30: (captured_urls.append(req.full_url) or _FakeResp()),
    )
    title = verify_mod._title("NC_003197.2", "alice+lab&evil=1@example.com", 10)
    assert title == "Salmonella enterica"
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(captured_urls[0]).query)
    assert "evil" not in qs
    assert qs["email"] == ["alice+lab&evil=1@example.com"]

    # 3) run_recombination refuses to wipe workdir containing alignment
    workdir = tmp_path / "snp_group"
    workdir.mkdir()
    alignment = workdir / "core_snps.fasta"
    alignment.write_text(">S1\nACGT\n>S2\nACGA\n", encoding="utf-8")
    out_recomb = tmp_path / "recombination.json"
    fake_gub = tmp_path / "run_gubbins.py"
    fake_gub.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")
    fake_gub.chmod(0o755)
    monkeypatch.setattr(recomb_mod.shutil, "which", lambda _name: str(fake_gub))
    rc_recomb = recomb_mod.run(alignment, out_recomb, workdir, threads=1, seed=42, timeout=10)
    assert rc_recomb == 1
    assert alignment.is_file(), "alignment inside workdir must NOT be deleted!"
    assert json.loads(out_recomb.read_text(encoding="utf-8"))["status"] == "failed"
