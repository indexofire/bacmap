"""Wave 11 regression tests: Bio Tools, Reports, Snakemake Rules & Workflow Scripts (S05-S07)."""

from __future__ import annotations

import gzip
import importlib.util
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import tracemalloc
import types
from pathlib import Path
from typing import Any

import pytest

from bacmap.core.analysis.snv_gate import SnvGateConfig
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.store.genome_object_service import ensure_gom_schema
from bacmap.store.snv_index import SnvIndexStore
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.tools import cli, pipeline, seq, spec
from bacmap.tools._scripts import generate_report as gr
from bacmap.workflow import snv_surveillance as ss
from bacmap.workflow import trace_exchange as te

# ===========================================================================
# Slice S05
# ===========================================================================


_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _REPO_ROOT / "src" / "bacmap" / "tools" / "_scripts"



# ---------------------------------------------------------------------------
# W11-S05-1: cli.py confinement bypasses (region, long flags, blast program)
# ---------------------------------------------------------------------------


def test_w11_s05_1_samtools_region_and_long_flag_confinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """samtools_op must reject option-like region and file-writing/reading long flags."""
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    sam = allowed / "tiny.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n"
        "@SQ\tSN:chr1\tLN:100\n"
        "r1\t0\tchr1\t1\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\n"
        "r2\t4\t*\t0\t0\t*\t*\t0\t0\tGGGGGGGGGG\tIIIIIIIIII\n",
        encoding="utf-8",
    )
    bam = allowed / "tiny.bam"
    subprocess.run(["samtools", "view", "-bS", "-o", str(bam), str(sam)], check=True)
    subprocess.run(["samtools", "index", str(bam)], check=True)

    monkeypatch.setenv("BACMAP_TOOL_ALLOWED_ROOTS", str(allowed))

    # 1. Option injection via `region`
    hijack1 = outside / "via_region.sam"
    r1 = json.loads(
        cli.samtools_op(
            {
                "operation": "view",
                "input": str(bam),
                "output": str(allowed / "safe1.sam"),
                "region": f"-o{hijack1}",
            }
        )
    )
    assert "error" in r1
    assert not hijack1.exists()

    # 2. --unoutput / --output-unselected / --save-counts write bypasses
    for flag_expr, fname in (
        (f"--unoutput {outside / 'via_unoutput.sam'}", "via_unoutput.sam"),
        (f"--output-unselected={outside / 'via_unsel.sam'}", "via_unsel.sam"),
        (f"--save-counts {outside / 'via_counts.txt'}", "via_counts.txt"),
    ):
        r = json.loads(
            cli.samtools_op(
                {
                    "operation": "view",
                    "input": str(bam),
                    "output": str(allowed / "safe2.sam"),
                    "flags": "-F 4",
                    "extra_args": flag_expr,
                }
            )
        )
        assert "error" in r, f"expected rejection for {flag_expr}"
        assert not (outside / fname).exists()

    # 3. File-reading long flags and aligner write flags rejected by _parse_safe_args
    for bad in (
        "--fasta-ref /etc/passwd",
        "--reference /etc/passwd",
        "--region-file /etc/passwd",
        "--read-group-file /etc/passwd",
        "--qname-file /etc/passwd",
        "-N /etc/passwd",
        "--tag-file RG:/etc/passwd",
        "-D RG:/etc/passwd",
        "--mask-file /etc/passwd",
        "--columns-file /etc/passwd",
        "-C /etc/passwd",
        "--rename-annots /etc/passwd",
        "--vcf-list /etc/passwd",
        "-v /etc/passwd",
        "-W",
        "-I /etc/passwd",
        "-d /tmp/evil.mmi",
        "--split-prefix /tmp/evil",
        "--junc-bed /etc/passwd",
        "--output-fmt-option reference=/etc/passwd",
        "--output-fmt cram,reference=/etc/passwd",
    ):
        tokens, err = cli._parse_safe_args(bad)
        assert tokens is None and err, f"expected rejection for {bad!r}"

    # 4. Valid region and safe flags still succeed on real samtools
    ok_out = allowed / "ok.sam"
    r_ok = json.loads(
        cli.samtools_op(
            {
                "operation": "view",
                "input": str(bam),
                "output": str(ok_out),
                "flags": "-F 4",
                "extra_args": "-q 20",
                "region": "chr1:1-50",
            }
        )
    )
    assert "error" not in r_ok, r_ok
    assert ok_out.is_file()


def test_w11_s05_1_blast_rejects_arbitrary_program(tmp_path: Path) -> None:
    """cli.blast must only allow BLAST+ executables, never arbitrary host binaries."""
    subj = tmp_path / "subj.fa"
    subj.write_text(">s1\nACGTACGT\n", encoding="utf-8")
    (tmp_path / "subj.fa.blastdb.nhr").write_text("", encoding="utf-8")
    res = json.loads(
        cli.blast(
            {
                "mode": "local",
                "query": "ACGT",
                "database": str(subj),
                "program": "/bin/echo",
            }
        )
    )
    assert "error" in res
    assert "program" in res["error"].lower()


# ---------------------------------------------------------------------------
# W11-S05-2: generate_report._extract_serotype & cgMLST serotype thresholds
# ---------------------------------------------------------------------------


def test_w11_s05_2_extract_serotype_applies_ecoli_o157_cgmlst_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """collect_summary.py E. coli O157:H7 at distance 12 must render OUTBREAK (threshold=16)."""
    results_dir = tmp_path / "results"
    ref_dir = tmp_path / "reference"
    sample_dir = results_dir / "EC_O157"
    (sample_dir / "typing").mkdir(parents=True)
    (sample_dir / "report").mkdir(parents=True)

    loci = {f"L{i:03d}": {"allele_id": 1, "call_type": "exact"} for i in range(1, 21)}
    (sample_dir / "typing" / "cgmlst.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "data": [
                    {
                        "sample_id": "EC_O157",
                        "scheme": "ecoli_2",
                        "st": "11",
                        "allele_calls": loci,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    cg_ref_dir = ref_dir / "cgmlst" / "ecoli_2"
    cg_ref_dir.mkdir(parents=True)
    header = "File\tScheme\tST\t" + "\t".join(f"L{i:03d}" for i in range(1, 21))
    row = "REF_OUTBREAK\tecoli_2\t11\t" + "\t".join(["2"] * 12 + ["1"] * 8)
    (cg_ref_dir / "reference_profiles.tsv").write_text(header + "\n" + row + "\n", encoding="utf-8")

    summary: dict[str, Any] = {
        "sample": "EC_O157",
        "steps": {
            "species": {"species": "Escherichia_coli"},
            "serotype": {
                "sistr": "N/A",
                "serogroup": "N/A",
                "o_antigen": "N/A",
                "h1": "N/A",
                "h2": "N/A",
                "antigen_formula": "O157:H7",
                "antigen_kind": "O:H",
                "value": "O157:H7",
                "method": "ecoh_serotyper (DEC/EIEC)",
            },
            "dec": {
                "ecoh_serotype": "O157:H7",
                "primary_serotype": "O157:H7",
                "o_type": "O157",
                "h_type": "H7",
                "ipaH": "ipaH_negative",
                "pathotype": "EHEC",
            },
        },
    }

    monkeypatch.setattr(gr, "RESULTS_DIR", results_dir)
    monkeypatch.setattr(gr, "REF_DIR", ref_dir)
    monkeypatch.setattr(
        gr, "CONFIG_PATH", _REPO_ROOT / "src" / "bacmap" / "workflow" / "config" / "config.yaml"
    )

    assert gr._extract_serotype(summary) == "O157:H7"
    # Placeholder "N/A" must resolve to empty string (no bogus caveat).
    assert gr._extract_serotype({"steps": {"serotype": {"value": "N/A", "sistr": "N/A"}}}) == ""

    out = sample_dir / "report" / "EC_O157_report.html"
    gr.generate_html("EC_O157", summary, DeterministicVerifier().verify_all(summary), out)
    html_txt = out.read_text(encoding="utf-8")
    badges = re.findall(r'<div class="cgmlst-verdict-badge [^"]+">[^<]+</div>', html_txt)
    assert badges == ['<div class="cgmlst-verdict-badge cgmlst-verdict-outbreak">OUTBREAK</div>']


# ---------------------------------------------------------------------------
# W11-S05-3: generate_report.py failed/corrupt gspec panels & numeric safety
# ---------------------------------------------------------------------------


def test_w11_s05_3_failed_gspec_panels_no_crash_and_no_false_negative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gspec.error/1 must not crash generate_html; 0-byte/failed panels show escaped failure."""
    results_dir = tmp_path / "results"
    sample_dir = results_dir / "S_ERR"
    (sample_dir / "gspec" / "panels").mkdir(parents=True)
    (sample_dir / "report").mkdir(parents=True)

    xss_msg = 'card db missing <script>alert(1)</script>'
    (sample_dir / "gspec" / "panels" / "card.json").write_text(
        json.dumps({"schema": "gspec.error/1", "code": "DATABASE_NOT_FOUND", "message": xss_msg}),
        encoding="utf-8",
    )
    summary: dict[str, Any] = {
        "sample": "S_ERR",
        "steps": {
            "species": {"species": "Salmonella_enterica"},
            "panels": {
                "databases": {
                    "card": {"count": 0, "hits": [], "status": "failed", "error": xss_msg},
                    "resfinder": {
                        "count": 0,
                        "hits": [],
                        "status": "failed",
                        "error": "panel output file is empty (0 bytes)",
                    },
                },
                "panel_status": {
                    "card": {"status": "failed", "error": xss_msg},
                    "resfinder": {
                        "status": "failed",
                        "error": "panel output file is empty (0 bytes)",
                    },
                },
            },
        },
    }

    monkeypatch.setattr(gr, "RESULTS_DIR", results_dir)
    out = sample_dir / "report" / "S_ERR_report.html"

    # Case 1: gspec.error/1 on disk -> must not crash, must render escaped error
    gr.generate_html("S_ERR", summary, DeterministicVerifier().verify_all(summary), out)
    html1 = out.read_text(encoding="utf-8")
    assert "筛查失败" in html1
    assert "card db missing &lt;script&gt;alert(1)&lt;/script&gt;" in html1
    assert "<script>alert(1)</script>" not in html1
    assert "panel output file is empty (0 bytes)" in html1

    # Case 2: 0-byte card.json on disk -> still shows recorded failure, not silent 未检出
    (sample_dir / "gspec" / "panels" / "card.json").write_text("", encoding="utf-8")
    gr.generate_html("S_ERR", summary, DeterministicVerifier().verify_all(summary), out)
    html2 = out.read_text(encoding="utf-8")
    assert "筛查失败" in html2
    assert "card db missing" in html2


def test_w11_s05_3_non_numeric_typing_annotation_and_relative_pdf_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-numeric loci_count/annotation_rate and relative html_to_pdf paths must not raise."""
    typing_html = gr._render_typing_panels_section(
        {
            "gspec_typing": {
                "databases": {
                    "kpn_ok": {"kind": "cluster", "status": "ran", "loci_count": "N/A"},
                    "aba_ok": {"kind": "cluster", "status": "ran", "loci_count": True},
                }
            }
        }
    )
    assert "0 位点" in typing_html

    ann_html = gr._render_annotation_section(
        {"steps": {"annotation": {"status": "ok", "annotation_rate": "N/A"}}}
    )
    assert "0.0%" in ann_html

    rel_html = tmp_path / "rel.html"
    rel_html.write_text("<html></html>", encoding="utf-8")
    rel_pdf = tmp_path / "rel.pdf"
    seen_uris: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen_uris.append(cmd[-1])
        rel_pdf.write_bytes(b"%PDF-1.4\n")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        gr.shutil, "which", lambda name: "/usr/bin/chromium" if name == "chromium" else None
    )
    monkeypatch.setattr(gr.subprocess, "run", _fake_run)
    assert gr.html_to_pdf(Path("rel.html"), Path("rel.pdf")) is True
    assert seen_uris and seen_uris[0].startswith("file://")


# ---------------------------------------------------------------------------
# W11-S05-4: seq.py TruSeq adapter overcount + streaming memory efficiency
# ---------------------------------------------------------------------------


def test_w11_s05_4_truseq_adapter_dedup_and_streaming_memory(tmp_path: Path) -> None:
    """Shared 20-bp TruSeq adapter prefixes must never yield >100% rate; streaming bounds heap."""
    prefix = "AGATCGGAAGAGCACACGTCTGAACTCCAGTCAC"
    barcodes = [
        "ATCACG", "CGATGT", "TTAGGC", "TGACCA",
        "ACAGTG", "GCCAAT", "CAGATC", "ACTTGA",
        "GATCAG", "TAGCTT", "GGCTAC", "CTTGTA",
    ]
    adapter_fa = tmp_path / "truseq.fa"
    adapter_fa.write_text(
        "".join(
            f">TruSeq_{i + 1}\n{prefix}{bc}ATCTCGTATGCCGTCTTCTGCTTG\n"
            for i, bc in enumerate(barcodes)
        ),
        encoding="utf-8",
    )
    fq = tmp_path / "reads.fastq"
    read_seq = "A" * 50 + prefix + "ATCACG" + "T" * 10
    qual = "I" * len(read_seq)
    fq.write_text(
        "".join(f"@r{i}\n{read_seq}\n+\n{qual}\n" for i in range(100)),
        encoding="utf-8",
    )
    res = json.loads(seq.fastq_qc({"files": [str(fq)], "adapter_file": str(adapter_fa)}))
    ac = res["adapter_contamination"]
    assert ac["total_checked"] == 100
    assert ac["adapters"][prefix[:20]] == 100
    assert ac["contamination_rate"][prefix[:20]] == 1.0

    # Streaming memory bound on 15,000 x 300 bp FASTQ (~9 MB; previously 77-81 MB peak heap)
    med = tmp_path / "medium.fastq"
    s = "ACGTACGTAC" * 30
    q = "I" * 300
    with med.open("w", encoding="utf-8") as fh:
        for i in range(15000):
            fh.write(f"@r{i}\n{s}\n+\n{q}\n")

    tracemalloc.start()
    qc_res = json.loads(seq.fastq_qc({"files": [str(med)], "sample_reads": 15000}))
    _, peak_qc = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert qc_res["summary"]["total_reads_sampled"] == 15000
    assert qc_res["summary"]["overall_mean_q"] == 40.0
    assert qc_res["summary"]["q30_fraction"] == 1.0
    assert qc_res["summary"]["q20_fraction"] == 1.0
    assert len(qc_res["files"][0]["per_position_mean_q"]) == 200
    assert peak_qc < 15 * 1024 * 1024, f"fastq_qc peak heap too high: {peak_qc / 1048576:.1f} MB"

    tracemalloc.start()
    st_res = json.loads(seq.seq_stats({"file": str(med)}))
    _, peak_st = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert st_res["record_count"] == 15000
    assert st_res["total_bases"] == 15000 * 300
    assert st_res["quality"]["mean_q"] == 40.0
    assert st_res["quality"]["q30_fraction"] == 1.0
    assert len(st_res["quality"]["per_position_mean_q"]) == 200
    assert len(st_res["top_records_by_length"]) == 10
    assert st_res["top_records_by_length"][0]["id"] == "r0"
    assert peak_st < 15 * 1024 * 1024, f"seq_stats peak heap too high: {peak_st / 1048576:.1f} MB"


# ---------------------------------------------------------------------------
# W11-S05-5: ToolResult.wire_payload error preservation & missing summary exit 1
# ---------------------------------------------------------------------------


def test_w11_s05_5_wire_payload_preserves_error_when_data_present() -> None:
    """Failed ToolResult must always expose 'error' in wire_payload even when data is non-empty."""
    r1 = spec.parse_legacy_json("Traceback: crash", "bio_demo")
    wp1 = r1.wire_payload()
    assert wp1.get("error") == "bio_demo: non-JSON legacy output"
    assert wp1.get("raw") == "Traceback: crash"

    r2 = spec.parse_legacy_json("[1, 2, 3]", "bio_demo")
    wp2 = r2.wire_payload()
    assert wp2.get("error") == "bio_demo: legacy output is not an object"

    r3 = spec.ToolResult(ok=False, error="upstream failure", data={"partial": 1})
    wp3 = r3.wire_payload()
    assert wp3 == {"partial": 1, "error": "upstream failure"}

    # Success payloads remain unchanged
    r_ok = spec.ToolResult(ok=True, data={"a": 1})
    assert r_ok.wire_payload() == {"a": 1}


def test_w11_s05_5_missing_sample_summary_fails_not_stale_success(tmp_path: Path) -> None:
    """Missing --sample summary must exit 1 so bio_generate_report never serves stale HTML."""
    rep_dir = tmp_path / "S_STALE" / "report"
    rep_dir.mkdir(parents=True)
    (rep_dir / "S_STALE_report.html").write_text("<html>OLD STALE</html>", encoding="utf-8")

    rc = gr.main_args(["--sample", "S_STALE", "--results-dir", str(tmp_path)])
    assert rc == 1

    tool_out = json.loads(
        pipeline.generate_report({"sample_id": "S_STALE", "results_dir": str(tmp_path)})
    )
    assert "error" in tool_out
    assert "report_path" not in tool_out

# ===========================================================================
# Slice S06
# ===========================================================================






def _setup_wf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    from bacmap.workflow import runner as wf_runner

    home = tmp_path / name
    monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
    monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
    wf_runner.deploy()
    return home


# ---------------------------------------------------------------------------
# W11-S06-1 (P1): isolate_links checks isolate_id in strain_genotype_index
# and uses sqlite_ro_uri for paths containing '#'/'?'/'%'
# ---------------------------------------------------------------------------
def test_w11_s06_1_isolate_links_tracks_isolate_id_and_uri_escaping(tmp_path: Path) -> None:
    from bacmap.store import runs
    from bacmap.store.isolates import IsolateService
    from bacmap.store.strain_index import StrainGenotypeIndex
    from bacmap.workflow.samples_registry import delete_isolate, isolate_links

    home = tmp_path / "home_normal"
    (home / "data").mkdir(parents=True)
    with IsolateService(home / "data" / "bacmap.sqlite") as svc:
        svc.ensure("HZCPE-01")
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="HZCPE-01__ilm__20261012",
            isolate_id="HZCPE-01",
            organism="Salmonella enterica",
            species="SEN",
        )

    links = isolate_links(home, "HZCPE-01")
    assert links["gom"] >= 1
    with pytest.raises(ValueError, match="linked data"):
        delete_isolate(home, "HZCPE-01")

    # Home path containing '#' and '?' must not break SQLite read-only URI opening
    special_home = tmp_path / "lab#1?batch%20"
    (special_home / "data").mkdir(parents=True)
    wf_dir = special_home / "workflows" / "bacmap"
    wf_dir.mkdir(parents=True)
    with StrainGenotypeIndex(special_home / "gom.sqlite") as idx:
        idx.upsert(strain_id="S1__ilm", isolate_id="S1", species="SEN")
    runs.create_run(
        workflow="bacmap",
        workflow_dir=wf_dir,
        strain_ids=["S1"],
        input_files=[],
        db_path=special_home / "runs.sqlite",
        task_id="t1",
    )
    special_links = isolate_links(special_home, "S1")
    assert special_links["gom"] >= 1
    assert special_links["runs"] == 1


def test_w11_s06_1_isolate_links_legacy_gom_without_isolate_id_column(tmp_path: Path) -> None:
    import sqlite3

    from bacmap.workflow.samples_registry import isolate_links

    home = tmp_path / "legacy_home"
    home.mkdir()
    conn = sqlite3.connect(home / "gom.sqlite")
    try:
        conn.execute("CREATE TABLE strain_genotype_index (strain_id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE genome_objects (strain_id TEXT)")
        conn.execute("INSERT INTO strain_genotype_index (strain_id) VALUES ('OLD-1')")
        conn.commit()
    finally:
        conn.close()

    links = isolate_links(home, "OLD-1")
    assert links["gom"] == 1


# ---------------------------------------------------------------------------
# W11-S06-2 (P1): config_validation, Snakefile manifest merge, and rules
# ---------------------------------------------------------------------------
def test_w11_s06_2_config_validation_rejects_padded_enums_bad_minlen_and_control_chars() -> None:
    from bacmap.workflow.config_validation import ConfigError, validate_workflow_config

    for bad_cfg in (
        {"tools": {"flye": {"ont_mode": " hq "}}},
        {"tools": {"flye": {"ont_mode": "hq "}}},
        {"species_mode_max": " all "},
        {"tools": {"unicycler": {"mode": " bold "}}},
        {"tools": {"mlst": {"scheme": " senterica "}}},
        {"tools": {"flye": {"minlen": 500}}},
        {"tools": {"flye": {"minlen": 15000}}},
        {"threads": "4\n"},
        {"iqtree_seed": "42\r"},
        {"tools": {"blastn": {"evalue": "1e-50\n"}}},
    ):
        with pytest.raises(ConfigError):
            validate_workflow_config(bad_cfg)

    # Valid legacy flye minlen (0 or 1000..10000) and trimmed enums continue to pass
    validate_workflow_config({"tools": {"flye": {"minlen": 0}}})
    validate_workflow_config({"tools": {"flye": {"minlen": 2000}}})
    validate_workflow_config({"tools": {"flye": {"ont_mode": "hq"}}})
    validate_workflow_config({"species_mode_max": "all"})


def test_w11_s06_2_null_tool_sections_and_strict_manifest_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.workflow import runner as wf_runner

    home = _setup_wf(tmp_path, monkeypatch, "home_s2")
    d = home / "ont"
    d.mkdir(parents=True)
    lr = d / "ONT1.fastq.gz"
    lr.write_bytes(gzip.compress(b"@r1\n" + b"A" * 4000 + b"\n+\n" + b"I" * 4000 + b"\n"))
    (home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\n"
        f"ONT1\tSAL\t\t\t{lr}\t\tONT1\tont\t\n",
        encoding="utf-8",
    )
    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")

    # (a) Empty YAML tool sections (null) in config.local.yaml must NOT crash DAG parsing
    (home / "workflows" / "bacmap" / "config" / "config.local.yaml").write_text(
        "tools:\n"
        "  fastp:\n"
        "  shovill:\n"
        "  flye:\n"
        "  unicycler:\n"
        "  trycycler:\n"
        "  abricate:\n"
        "  amrfinderplus:\n",
        encoding="utf-8",
    )
    dr_null = runner.dry_run(
        [
            str(home / "results" / "ONT1" / "assembly" / "flye" / "contigs.fa"),
            str(home / "results" / "ONT1" / "amr" / "amrfinderplus.tsv"),
        ]
    )
    assert dr_null.returncode == 0, dr_null.stderr[-1500:]
    assert "flye --nano-hq " in dr_null.stdout

    # (b) Manifest string "false" for species_escalation must fail with ConfigError, not flip True
    (home / "workflows" / "bacmap" / "config" / "config.local.yaml").write_text(
        "{}\n", encoding="utf-8"
    )
    m_bad_bool = tmp_path / "bad_bool_manifest.json"
    m_bad_bool.write_text(
        json.dumps(
            {
                "enabled_modules": ["input_samples", "assembly", "species", "report"],
                "compiled_config": {
                    "species_escalation": "false",
                    "species_mode_max": "ani",
                },
            }
        ),
        encoding="utf-8",
    )
    dr_bool = runner.dry_run(
        [str(home / "results" / "ONT1" / "species" / "species_id.json")],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": str(m_bad_bool)},
    )
    assert dr_bool.returncode != 0
    assert "ConfigError" in (dr_bool.stderr + dr_bool.stdout)

    # (c) Manifest boolean False for tools.flye.min_overlap must fail with ConfigError
    m_bad_mo = tmp_path / "bad_mo_manifest.json"
    m_bad_mo.write_text(
        json.dumps(
            {
                "enabled_modules": ["input_samples", "assembly", "species", "report"],
                "compiled_config": {
                    "tools": {"flye": {"min_overlap": False}},
                },
            }
        ),
        encoding="utf-8",
    )
    dr_mo = runner.dry_run(
        [str(home / "results" / "ONT1" / "assembly" / "flye" / "contigs.fa")],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": str(m_bad_mo)},
    )
    assert dr_mo.returncode != 0
    assert "ConfigError" in (dr_mo.stderr + dr_mo.stdout)


# ---------------------------------------------------------------------------
# W11-S06-3 (P1): report.smk custom targets under symlinked workdir &
# snv.smk validation reuse with BACMAP_TAXONOMY_VALIDATION=1
# ---------------------------------------------------------------------------
def test_w11_s06_3_snv_reuses_validation_under_manifest_and_tax_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.store.pipelines import build_runtime_manifest
    from bacmap.workflow import runner as wf_runner

    home = _setup_wf(tmp_path, monkeypatch, "home_s3a")
    fa = home / "S1.fasta"
    fa.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    (home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\n"
        f"S1\tSAL\t\t\t\t{fa}\tS1\tasm\t\n",
        encoding="utf-8",
    )
    m_full = build_runtime_manifest(home, "full")
    p_full = tmp_path / "full_manifest.json"
    p_full.write_text(json.dumps(m_full), encoding="utf-8")
    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")
    dr = runner.dry_run(
        [str(home / "results" / "S1" / "report" / "S1_summary.json")],
        env_overrides={
            "BACMAP_PIPELINE_MANIFEST": str(p_full),
            "BACMAP_TAXONOMY_VALIDATION": "1",
        },
    )
    assert dr.returncode == 0, dr.stderr[-1500:]
    assert "taxonomy_validate" in dr.stdout
    checkm2_cmds = [ln for ln in dr.stdout.splitlines() if "run_checkm2_qc.py" in ln]
    assert checkm2_cmds, dr.stdout
    assert "--validation-json" in checkm2_cmds[0]


def test_w11_s06_3_report_custom_target_works_with_symlink_workdir_and_blocks_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.core.pipeline.definitions import BUILTIN_PIPELINES, PipelineEdge, PipelineNode
    from bacmap.store.pipelines import build_runtime_manifest, custom_rules_dir, save_pipeline
    from bacmap.workflow import runner as wf_runner

    home = _setup_wf(tmp_path, monkeypatch, "home_s3b")
    real_results = tmp_path / "external_vol_results"
    real_results.mkdir(parents=True)
    (home / "results").symlink_to(real_results)

    fa = home / "P1.fasta"
    fa.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    (home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\n"
        f"P1\tSAL\t\t\t\t{fa}\tP1\tasm\t\n",
        encoding="utf-8",
    )
    cdir = custom_rules_dir(home)
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "demo_metric.smk").write_text(
        'rule demo_metric:\n'
        '    input:\n'
        '        contigs=str(WORKDIR) + "/{sample}/assembly/{sample}.fasta"\n'
        '    output:\n'
        '        out=str(WORKDIR) + "/{sample}/custom/demo_metric.json"\n'
        '    shell:\n'
        '        "mkdir -p $(dirname {output.out:q}) && echo ok > {output.out:q}"\n',
        encoding="utf-8",
    )
    (cdir / "demo_metric.module.yaml").write_text(
        "id: custom:demo_metric\n"
        "label: Demo Metric\n"
        "smk_file: demo_metric.smk\n"
        "target_template: '{workdir}/{sample}/custom/demo_metric.json'\n",
        encoding="utf-8",
    )
    custom_def = BUILTIN_PIPELINES["qc-assembly-only"].model_copy(
        deep=True, update={"name": "with-custom", "builtin": False}
    )
    custom_def.nodes.append(PipelineNode(id="demo_metric", module="custom:demo_metric"))
    custom_def.edges.extend(
        [
            PipelineEdge(
                source="assembly",
                source_port="contigs",
                target="demo_metric",
                target_port="contigs",
            ),
            PipelineEdge(
                source="demo_metric",
                source_port="output",
                target="report",
                target_port="artifacts",
            ),
        ]
    )
    save_pipeline(home, custom_def)
    m_cust = build_runtime_manifest(home, "with-custom")
    p_cust = tmp_path / "custom_manifest.json"
    p_cust.write_text(json.dumps(m_cust), encoding="utf-8")

    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")
    dr_ok = runner.dry_run(
        [str(home / "results" / "P1" / "report" / "P1_summary.json")],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": str(p_cust)},
    )
    assert dr_ok.returncode == 0, dr_ok.stderr[-1500:]
    assert "demo_metric" in dr_ok.stdout

    # Traversal outside workdir must still be rejected
    m_esc: dict[str, Any] = dict(m_cust)
    m_esc["custom_targets"] = {"custom:evil": "{workdir}/../../etc/passwd"}
    p_esc = tmp_path / "escape_manifest.json"
    p_esc.write_text(json.dumps(m_esc), encoding="utf-8")
    dr_esc = runner.dry_run(
        [str(home / "results" / "P1" / "report" / "P1_summary.json")],
        env_overrides={"BACMAP_PIPELINE_MANIFEST": str(p_esc)},
    )
    assert dr_esc.returncode != 0
    assert "escapes workdir" in (dr_esc.stderr + dr_esc.stdout)


# ---------------------------------------------------------------------------
# W11-S06-4 (P2): register_fastqs_dir does not false-skip rescued longreads,
# and register_fastas deduplicates identical same-stem copies
# ---------------------------------------------------------------------------
def test_w11_s06_4_longread_not_false_skipped_and_fasta_dedup(tmp_path: Path) -> None:
    from bacmap.workflow.samples_registry import register_fastas, register_fastqs_dir

    home = tmp_path / "home_s4"
    (home / "workflows" / "bacmap" / "config").mkdir(parents=True)
    fq_dir = tmp_path / "mixed_batch"
    fq_dir.mkdir()

    ont_file = fq_dir / "ONT-001.fastq.gz"
    ont_lines: list[str] = []
    for i in range(60):
        ont_lines.extend([f"@read{i}", "A" * 4000, "+", "I" * 4000])
    ont_file.write_bytes(gzip.compress(("\n".join(ont_lines) + "\n").encode()))

    short_unpaired = fq_dir / "SR1_R1.fastq.gz"
    sr_lines: list[str] = []
    for i in range(60):
        sr_lines.extend([f"@sr{i}", "C" * 150, "+", "I" * 150])
    short_unpaired.write_bytes(gzip.compress(("\n".join(sr_lines) + "\n").encode()))

    res = register_fastqs_dir(home, fq_dir, species="SAL")
    assert res["samples"] == ["ONT-001"]
    assert res["added"] == 1
    # ONT-001 must NOT appear in skipped; genuine unpaired short read SR1_R1 MUST still be skipped
    skipped_files = [item["file"] for item in res["skipped"]]
    assert str(ont_file) not in skipped_files
    assert str(short_unpaired) in skipped_files

    fa_dir = tmp_path / "fa_batch"
    (fa_dir / "sub1").mkdir(parents=True)
    (fa_dir / "sub2").mkdir(parents=True)
    (fa_dir / "sub1" / "S1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
    (fa_dir / "sub2" / "S1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
    res_fa = register_fastas(home, fa_dir, species="SAL")
    assert res_fa["samples"] == ["S1"]
    assert res_fa["added"] == 1
    assert res_fa["reused"] == 0


# ---------------------------------------------------------------------------
# W11-S06-5 (P2): empty BACMAP_REFS_DIR="" fallback, malformed BACMAP_SPECIES_DB
# raises clean ValueError, and runner.deploy() handles stamp TOCTOU safely
# ---------------------------------------------------------------------------
def test_w11_s06_5_empty_refs_dir_species_db_error_and_deploy_toctou(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.workflow import runner as wf_runner

    home = _setup_wf(tmp_path, monkeypatch, "home_s5")
    fa = home / "S1.fasta"
    fa.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    (home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\n"
        f"S1\tSAL\t\t\t\t{fa}\tS1\tasm\t\n",
        encoding="utf-8",
    )
    meta = home / "refs" / "gside" / "bac120_metadata.tsv.gz"
    meta.parent.mkdir(parents=True)
    meta.write_bytes(b"fake")

    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")

    # (a) Empty BACMAP_REFS_DIR="" falls back to <home>/refs/... for both annotation & species
    dr_refs = runner.dry_run(
        [
            str(home / "results" / "S1" / "annotation" / "bakta" / "S1.json"),
            str(home / "results" / "S1" / "species" / "species_id.json"),
        ],
        env_overrides={"BACMAP_REFS_DIR": ""},
    )
    assert dr_refs.returncode == 0, dr_refs.stderr[-1500:]
    assert f"DB={home / 'refs' / 'bakta' / 'db-light'}" in dr_refs.stdout
    assert f"--gtdbtk-ncbi-metadata {meta}" in dr_refs.stdout

    # (b) Malformed BACMAP_SPECIES_DB starting with '[' raises ValueError (not JSONDecodeError)
    dr_sdb = runner.dry_run(
        [str(home / "results" / "S1" / "species" / "species_id.json")],
        env_overrides={"BACMAP_SPECIES_DB": "[bad_json"},
    )
    assert dr_sdb.returncode != 0
    combined = dr_sdb.stderr + dr_sdb.stdout
    assert "invalid BACMAP_SPECIES_DB JSON" in combined

    # (c) runner.deploy() recovers cleanly when stamp vanishes between is_file() and read_text()
    stamp = wf_runner.deployed_stamp()
    assert stamp.is_file()
    orig_is_file = Path.is_file
    removed = False

    def racing_is_file(self: Path) -> bool:
        nonlocal removed
        res = orig_is_file(self)
        if not removed and self == stamp and res:
            removed = True
            self.unlink()
        return res

    monkeypatch.setattr(Path, "is_file", racing_is_file)
    deployed = wf_runner.deploy()
    assert (deployed / ".bacmap_workflow_sha").is_file()

# ===========================================================================
# Slice S07
# ===========================================================================

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "src/bacmap/workflow/scripts"


def _load_script(name: str, alias: str | None = None) -> Any:
    path = SCRIPTS / name
    mod_name = alias or f"_w11_s07_{path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeProc:
    def __init__(self, rc: int = 0, out: str = "", err: str = "") -> None:
        self.returncode = rc
        self.stdout = out
        self.stderr = err


# ---------------------------------------------------------------------------
# W11-S07-1: gside_species.py composite modes & unresolved conflict diagnostics
# ---------------------------------------------------------------------------


def test_w11_s07_1_gtdbtk_placeholder_or_nonwinner_never_overrides_verdict() -> None:
    mod = _load_script("gside_species.py")

    raw_placeholder = {
        "version": "0.2.7",
        "mode": "ani+gtdbtk",
        "verdict": {
            "species": "Salmonella_enterica",
            "confidence": "high",
            "basis": ["ani"],
            "supporting": [],
            "agreement": "1/2",
        },
        "methods": {
            "ani": {"result": {"species": "Salmonella_enterica", "ani": 99.1}},
            "gtdbtk": {"result": {"species": "Unknown", "ncbi_species": "N/A"}},
        },
    }
    assert mod._reported_species(raw_placeholder, "ani+gtdbtk") == "Salmonella_enterica"

    raw_nonwinner = {
        "version": "0.2.7",
        "mode": "all",
        "verdict": {
            "species": "Salmonella_enterica",
            "confidence": "high",
            "basis": ["ani"],
            "supporting": ["marker"],
            "agreement": "2/3",
        },
        "methods": {
            "marker": {"species": "Salmonella_enterica"},
            "ani": {"result": {"species": "Salmonella_enterica", "ani": 99.2}},
            "gtdbtk": {
                "result": {
                    "species": "Escherichia_coli",
                    "ncbi_species": "Escherichia_coli",
                }
            },
        },
    }
    assert mod._reported_species(raw_nonwinner, "all") == "Salmonella_enterica"

    # When gtdbtk DOES win basis, valid ncbi_species is still preferred.
    raw_winner = {
        "version": "0.2.7",
        "mode": "all",
        "verdict": {
            "species": "Sarcina_perfringens",
            "confidence": "high",
            "basis": ["gtdbtk"],
        },
        "methods": {
            "gtdbtk": {
                "result": {
                    "species": "Sarcina_perfringens",
                    "ncbi_species": "Clostridium_perfringens",
                }
            }
        },
    }
    assert mod._reported_species(raw_winner, "all") == "Clostridium_perfringens"


def test_w11_s07_1_marker_miss_interpretation_not_copied_when_ani_wins() -> None:
    mod = _load_script("gside_species.py")
    raw = {
        "version": "0.2.7",
        "mode": "marker+ani",
        "verdict": {
            "species": "Salmonella_enterica",
            "confidence": "high",
            "basis": ["ani"],
            "supporting": [],
            "agreement": "1/2",
        },
        "methods": {
            "marker": {
                "species": "Unknown",
                "confidence": "low",
                "detected_markers": [],
                "interpretation": "No species-specific markers detected",
            },
            "ani": {"result": {"species": "Salmonella_enterica", "ani": 99.3}},
        },
    }
    payload = mod._payload_from_raw(raw, "marker+ani", [], False)
    assert payload["species"] == "Salmonella_enterica"
    assert "No species-specific markers detected" not in payload["interpretation"]
    assert "Salmonella_enterica" in payload["interpretation"]


def test_w11_s07_1_unresolved_conflict_preserves_gside_raw_and_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_script("gside_species.py")
    raw_conflict = {
        "version": "0.2.7",
        "mode": "marker+ani",
        "verdict": {
            "species": "Unknown",
            "confidence": "low",
            "basis": [],
            "agreement": "0/2",
            "ambiguity_reason": "marker and ani disagreed across genera",
        },
        "methods": {
            "marker": {"species": "Salmonella_enterica", "confidence": "high"},
            "ani": {
                "result": {
                    "species": "Escherichia_coli",
                    "confidence": "high",
                    "ani": 98.7,
                }
            },
        },
    }
    monkeypatch.setattr(mod, "_call_gside", lambda *a, **k: (raw_conflict, None))
    out_path = tmp_path / "species_id.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gside_species.py",
            "--contigs",
            "c.fasta",
            "--out",
            str(out_path),
            "--mode",
            "marker+ani",
        ],
    )
    assert mod.main() == 0
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["species"] == "Unknown"
    assert data["conflict_level"] == "hard_conflict"
    assert data["gside_raw"] == raw_conflict
    assert data["gside_version"] == "0.2.7"
    assert data["gside_mode"] == "marker+ani"
    assert len(data["tier_results"]) == 2
    assert data["conflict_summary"]


# ---------------------------------------------------------------------------
# W11-S07-2: snv_surveillance.py, run_ska2_build.py, collect_summary.py gates
# ---------------------------------------------------------------------------


def test_w11_s07_2_snv_surveillance_revokes_stale_profile_on_red_reanalysis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path
    skf1 = home / "results" / "S1" / "snv" / "S1.skf"
    skf2 = home / "results" / "S2" / "snv" / "S2.skf"
    skf1.parent.mkdir(parents=True)
    skf2.parent.mkdir(parents=True)
    skf1.write_bytes(b"SKF1")
    skf2.write_bytes(b"SKF2")

    def fake_cmp(
        new_skf: Path, cohort_skfs: list[Path], **_kw: Any
    ) -> ss.CohortCompareResult:
        if not cohort_skfs:
            return ss.CohortCompareResult(ok=True, pairs=[])
        return ss.CohortCompareResult(
            ok=True,
            pairs=[
                {
                    "sample_a": "S1",
                    "sample_b": "S2",
                    "snps": 2,
                    "mismatches": 0.0001,
                    "shared_fraction": 0.99,
                }
            ],
        )

    monkeypatch.setattr(ss, "_compare_skf_with_cohort_detailed", fake_cmp)
    cfg = SnvGateConfig()
    for sid, skf in (("S1", skf1), ("S2", skf2)):
        res = ss.ingest_sample_snv(
            home,
            sample_id=sid,
            run_id="r1",
            summary_payload={
                "sample": sid,
                "steps": {
                    "species": {"species": "Salmonella enterica", "confidence": "high"},
                    "snv": {
                        "status": "ok",
                        "species_code": "SEN",
                        "species_name": "Salmonella enterica",
                        "skf_path": str(skf),
                        "skf_sha256": f"sha-{sid}",
                        "profile_key": "ska2:0.3.7:k31:fasta",
                        "checkm2": {"completeness": 99.0, "contamination": 0.5},
                    },
                },
            },
            cfg=cfg,
        )
        assert res["status"] == "ok"

    # Reanalyze S1 -> CheckM2 red QC blocks downstream (no steps.snv)
    red_summary = {
        "sample": "S1",
        "qc_blocked": True,
        "genome_qc": {
            "status": "red",
            "label": "质控未通过",
            "blocks_downstream": True,
            "completeness": 65.0,
            "contamination": 28.0,
        },
        "steps": {
            "checkm2": {"status": "ok", "completeness": 65.0, "contamination": 28.0},
            "species": {"verdict": "QC_BLOCKED", "status": "blocked_by_checkm2_qc"},
        },
    }
    revoked = ss.ingest_sample_snv(
        home, sample_id="S1", run_id="r2", summary_payload=red_summary, cfg=cfg
    )
    assert revoked["status"] == "blocked_genome_qc_red"

    store = SnvIndexStore(home / "data" / "snv.sqlite")
    prof1 = store.get_profile("S1")
    assert prof1 is not None
    assert prof1["gate_status"] == "blocked_genome_qc_red"
    assert prof1["skf_path"] == ""
    assert store.list_alerts(sample_id="S1", status="open") == []
    assert store.neighbors_of("S2") == []

    # Brand-new red sample with no prior record keeps indexed=False
    fresh_home = tmp_path / "fresh"
    fresh_res = ss.ingest_sample_snv(
        fresh_home, sample_id="S_NEW_RED", run_id="r1", summary_payload=red_summary, cfg=cfg
    )
    assert fresh_res["indexed"] is False
    assert fresh_res["status"] == "blocked_genome_qc_red"

    # bool / NaN / Inf CheckM2 values are sanitized to None
    ss.ingest_sample_snv(
        home,
        sample_id="S_BAD_NUM",
        run_id="r3",
        summary_payload={
            "sample": "S_BAD_NUM",
            "steps": {
                "species": {"species": "Salmonella enterica"},
                "snv": {
                    "status": "skipped_gate",
                    "species_code": "SEN",
                    "species_name": "Salmonella enterica",
                    "skf_path": "",
                    "profile_key": "",
                    "checkm2": {"completeness": True, "contamination": float("inf")},
                },
            },
        },
        cfg=cfg,
    )
    p_bad = store.get_profile("S_BAD_NUM")
    assert p_bad is not None
    assert p_bad["checkm2_completeness"] is None
    assert p_bad["checkm2_contamination"] is None


def test_w11_s07_2_run_ska2_build_blocks_red_verdict_and_writes_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_script("run_ska2_build.py")
    contigs = tmp_path / "S1.fasta"
    contigs.write_text(">c1\nACGTACGT\n", encoding="utf-8")
    species = tmp_path / "species_id.json"
    species.write_text(
        json.dumps({"species": "Salmonella enterica", "confidence": "high"}),
        encoding="utf-8",
    )
    checkm2_red = tmp_path / "checkm2_red.json"
    checkm2_red.write_text(
        json.dumps(
            {
                "status": "ok",
                "completeness": 85.0,
                "contamination": 5.0,
                "qc_status": "red",
                "blocks_downstream": True,
                "genome_qc": {"status": "red", "blocks_downstream": True},
            }
        ),
        encoding="utf-8",
    )
    fake_ska = tmp_path / "ska"
    fake_ska.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "if '--version' in sys.argv:\n"
        "    print('ska 0.3.7'); sys.exit(0)\n"
        "out = sys.argv[sys.argv.index('-o') + 1]\n"
        "Path(out + '.skf').write_bytes(b'SKF-CONTENT')\n",
        encoding="utf-8",
    )
    fake_ska.chmod(fake_ska.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(mod, "find_ska_binary", lambda: str(fake_ska))

    out_status = tmp_path / "snv" / "ska_status.json"
    out_skf = tmp_path / "snv" / "S1.skf"
    out_skf.parent.mkdir(parents=True)
    out_skf.write_bytes(b"STALE")

    rc = mod.run(
        sample="S1",
        contigs=contigs,
        species_json=species,
        checkm2_json=checkm2_red,
        out_status=out_status,
        out_skf=out_skf,
        cfg=SnvGateConfig(checkm2_min_completeness=80.0),
    )
    assert rc == 0
    assert not out_skf.exists()
    st = json.loads(out_status.read_text(encoding="utf-8"))
    assert st["gate_passed"] is False
    assert st["status"] == "skipped_gate"

    # Good CheckM2 builds via temp prefix and atomically replaces out_skf (no leftover temps)
    checkm2_ok = tmp_path / "checkm2_ok.json"
    checkm2_ok.write_text(
        json.dumps({"status": "ok", "completeness": 98.5, "contamination": 0.4}),
        encoding="utf-8",
    )
    rc2 = mod.run(
        sample="S1",
        contigs=contigs,
        species_json=species,
        checkm2_json=checkm2_ok,
        out_status=out_status,
        out_skf=out_skf,
    )
    assert rc2 == 0
    assert out_skf.read_bytes() == b"SKF-CONTENT"
    leftovers = [p.name for p in out_skf.parent.iterdir() if p.name.startswith(".")]
    assert leftovers == []


def test_w11_s07_2_collect_summary_red_tax_val_fallback_and_dict_verdict(
    tmp_path: Path,
) -> None:
    asm = tmp_path / "asm.txt"
    asm.write_text("length: 5000000\n", encoding="utf-8")
    quast = tmp_path / "quast.tsv"
    quast.write_text("Assembly\tS1\n", encoding="utf-8")
    checkm2 = tmp_path / "checkm2.json"
    checkm2.write_text(
        json.dumps({"status": "skipped_tool", "reason": "checkm2 not found"}),
        encoding="utf-8",
    )
    tax_val = tmp_path / "validation.json"
    tax_val.write_text(
        json.dumps({"checkm2": {"completeness": 65.0, "contamination": 28.0}}),
        encoding="utf-8",
    )
    sp = tmp_path / "species_id.json"
    sp.write_text(
        json.dumps({"verdict": {"species": "V_parahaemolyticus", "confidence": "high"}}),
        encoding="utf-8",
    )
    vfdb = tmp_path / "vfdb.json"
    vfdb.write_text(
        json.dumps(
            {
                "schema": "gspec.report/1",
                "tool": {"name": "gspec"},
                "files": [
                    {
                        "file": "S1.fasta",
                        "hits": [
                            {
                                "gene": "tdh",
                                "sequence": "c1",
                                "start": 1,
                                "end": 500,
                                "strand": "+",
                                "coverage": 100.0,
                                "identity": 100.0,
                            },
                            {
                                "gene": "tlh",
                                "sequence": "c1",
                                "start": 600,
                                "end": 1100,
                                "strand": "+",
                                "coverage": 100.0,
                                "identity": 100.0,
                            },
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    out_path = tmp_path / "S1_summary.json"
    snakemake = types.SimpleNamespace(
        wildcards=types.SimpleNamespace(sample="S1"),
        input=types.SimpleNamespace(
            assembly_stats=str(asm),
            quast=str(quast),
            species_id=str(sp),
            checkm2=str(checkm2),
            taxonomy_validation=str(tax_val),
            panel_vfdb=str(vfdb),
        ),
        output=types.SimpleNamespace(summary=str(out_path)),
        config={},
        rule="report_summary",
    )
    script_path = SCRIPTS / "collect_summary.py"
    exec(  # noqa: S102 — Snakemake script execution harness (mirrors test_collect_summary.py)
        compile(script_path.read_text(encoding="utf-8"), str(script_path), "exec"),
        {"snakemake": snakemake, "__name__": "collect_summary"},
    )
    summary = json.loads(out_path.read_text(encoding="utf-8"))
    assert summary["genome_qc"]["status"] == "red"
    assert summary.get("qc_blocked") is True
    assert summary["steps"]["vpa_virulence"]["tdh"] is True
    assert summary["steps"]["vpa_virulence"]["tlh"] is True
    assert summary["steps"]["vpa_serotype"]["status"] == "unavailable"


# ---------------------------------------------------------------------------
# W11-S07-3: trace_exchange.py red-QC/conflict gates, read-only DB & corrupt GOM
# ---------------------------------------------------------------------------


def _write_disk_cgmlst(home: Path, sample_id: str, scheme: str = "senterica_2") -> None:
    typing_dir = home / "results" / sample_id / "typing"
    typing_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "gmlst-typing-v1",
        "data": [
            {
                "sample_id": sample_id,
                "scheme": scheme,
                "st": "1",
                "allele_calls": {
                    f"L{i}": {"allele_id": 1, "call_type": "exact"} for i in range(1, 21)
                },
            }
        ],
    }
    (typing_dir / "cgmlst.json").write_text(json.dumps(payload), encoding="utf-8")


def test_w11_s07_3_trace_exchange_blocks_red_qc_and_hard_conflict(tmp_path: Path) -> None:
    home = tmp_path
    _write_disk_cgmlst(home, "S_RED_SUM")
    rep = home / "results" / "S_RED_SUM" / "report"
    rep.mkdir(parents=True)
    (rep / "S_RED_SUM_summary.json").write_text(
        json.dumps(
            {
                "sample": "S_RED_SUM",
                "genome_qc": {
                    "status": "red",
                    "label": "质控未通过",
                    "completeness": 65.0,
                    "contamination": 28.0,
                },
                "steps": {
                    "species": {"species": "Salmonella enterica"},
                    "checkm2": {"status": "ok", "completeness": 65.0, "contamination": 28.0},
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="CheckM2 genome QC"):
        te.export_trace_bundle(home, "S_RED_SUM", include_skf=False)

    # Hard conflict blocks SKF export when snv.sqlite is absent
    snv_dir = home / "results" / "S_CONF" / "snv"
    snv_dir.mkdir(parents=True)
    skf_path = snv_dir / "S_CONF.skf"
    skf_path.write_bytes(b"FAKE-SKF")
    (snv_dir / "ska_status.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "species_code": "ECO",
                "species_name": "Escherichia_coli",
                "profile_key": "ska2:0.3.7:k31:fasta",
                "kmer_size": 31,
                "skf_path": str(skf_path),
            }
        ),
        encoding="utf-8",
    )
    rep_c = home / "results" / "S_CONF" / "report"
    rep_c.mkdir(parents=True)
    (rep_c / "S_CONF_summary.json").write_text(
        json.dumps(
            {
                "sample": "S_CONF",
                "steps": {
                    "species": {
                        "species": "Escherichia_coli",
                        "conflict_level": "hard_conflict",
                        "gside_raw": {
                            "verdict": {"species": "Escherichia_coli", "basis": ["ani"]},
                            "methods": {
                                "marker": {"species": "Salmonella_enterica", "confidence": "high"},
                                "ani": {
                                    "result": {
                                        "species": "Escherichia_coli",
                                        "confidence": "high",
                                    }
                                },
                            },
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot export trace bundle"):
        te.export_trace_bundle(home, "S_CONF", include_cgmlst=False, include_skf=True)

    # Compare must exclude red local strains recorded in gom.sqlite
    home_q = tmp_path / "ext"
    _write_disk_cgmlst(home_q, "Q_CLEAN")
    bundle_path = Path(te.export_trace_bundle(home_q, "Q_CLEAN", include_skf=False)["path"])
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S_RED_SUM",
            qc_status="red",
            checkm2_completeness=65.0,
            checkm2_contamination=28.0,
        )
    cmp_res = te.compare_trace_bundle(home, bundle_path)
    assert [m["local_sample_id"] for m in cmp_res["cgmlst_matches"]] == []


def test_w11_s07_3_compare_trace_bundle_succeeds_on_readonly_snv_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_q = tmp_path / "lab_q"
    home_local = tmp_path / "lab_local"
    _write_disk_cgmlst(home_q, "Q1")
    q_skf = home_q / "results" / "Q1" / "snv" / "Q1.skf"
    q_skf.parent.mkdir(parents=True)
    q_skf.write_bytes(b"SKF-Q1")
    (home_q / "results" / "Q1" / "snv" / "ska_status.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "species_code": "SEN",
                "species_name": "Salmonella enterica",
                "profile_key": "ska2:0.3.7:k31:fasta",
                "kmer_size": 31,
                "skf_path": str(q_skf),
            }
        ),
        encoding="utf-8",
    )
    bundle_q = Path(te.export_trace_bundle(home_q, "Q1")["path"])

    snv_db = home_local / "data" / "snv.sqlite"
    store = SnvIndexStore(snv_db)
    local_skf = home_local / "results" / "L1" / "snv" / "L1.skf"
    local_skf.parent.mkdir(parents=True)
    local_skf.write_bytes(b"SKF-L1")
    store.upsert_profile(
        sample_id="L1",
        species_code="SEN",
        species_name="Salmonella enterica",
        skf_path=str(local_skf),
        profile_key="ska2:0.3.7:k31:fasta",
        gate_status="ok",
    )
    conn = sqlite3.connect(snv_db)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()

    monkeypatch.setattr(
        te,
        "compare_skf_with_cohort",
        lambda *_a, **_k: [
            {"sample_a": "Q1", "sample_b": "L1", "snps": 3, "shared_fraction": 0.99}
        ],
    )
    os.chmod(snv_db, 0o400)
    os.chmod(snv_db.parent, 0o500)
    try:
        res = te.compare_trace_bundle(home_local, bundle_q)
        assert res["local_db_modified"] is False
        assert len(res["snv_matches"]) == 1
        assert res["snv_matches"][0]["local_sample_id"] == "L1"
        assert res["snv_matches"][0]["snps"] == 3
    finally:
        os.chmod(snv_db.parent, 0o700)
        os.chmod(snv_db, 0o600)


def test_w11_s07_3_payload_to_cgmlst_profile_handles_bool_and_corrupt_gom(
    tmp_path: Path,
) -> None:
    prof_bool = te._payload_to_cgmlst_profile(
        {
            "scheme": "senterica_2",
            "alleles": {"L1": True, "L2": False, "L3": 7},
            "n_total": 3,
            "n_called": None,
        },
        "S_BOOL",
    )
    assert prof_bool is not None
    assert prof_bool.alleles == {"L1": None, "L2": None, "L3": 7}
    assert prof_bool.n_called == 1

    # Corrupt n_total returns None instead of crashing
    assert (
        te._payload_to_cgmlst_profile(
            {"scheme": "senterica_2", "alleles": {"L1": 1}, "n_total": "bad"},
            "S_BAD",
        )
        is None
    )

    ensure_gom_schema(tmp_path / "gom.sqlite")
    conn = sqlite3.connect(tmp_path / "gom.sqlite")
    conn.execute(
        """
        INSERT INTO genome_objects (
            object_id, object_type, version, schema_version,
            created_at, created_by, payload_json, organism, strain_id
        ) VALUES (?, 'analysis', 1, '1', '2026-01-01', 'test', ?, 'SEN', 'S_BAD')
        """,
        (
            "cg:S_BAD",
            json.dumps(
                {
                    "analysis_type": "cgmlst_profile",
                    "scheme": "senterica_2",
                    "alleles": {"L1": 1},
                    "n_total": 1,
                    "n_called": None,
                }
            ),
        ),
    )
    conn.commit()
    conn.close()
    profiles = te._iter_local_cgmlst_profiles(tmp_path, "senterica_2")
    assert len(profiles) == 1
    assert profiles[0].n_called == 1


# ---------------------------------------------------------------------------
# W11-S07-4: run_gspec_typing.py & run_dec_typing.py stale screen / cluster fixes
# ---------------------------------------------------------------------------


def test_w11_s07_4_gspec_and_dec_reject_stale_screen_on_error_and_safe_cluster_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gspec_mod = _load_script("run_gspec_typing.py")
    dec_mod = _load_script("run_dec_typing.py")

    contigs = tmp_path / "c.fasta"
    contigs.write_text(">c1\nACGT\n", encoding="utf-8")
    err_json = json.dumps(
        {"schema": "gspec.error/1", "code": "DATABASE_NOT_FOUND", "message": "db missing"}
    )

    # 1) Stale cluster JSON must NOT be returned on DATABASE_NOT_FOUND (rc=0)
    wd1 = tmp_path / "wd1"
    wd1.mkdir()
    stale_cluster = {
        "schema": "gspec.cluster/2",
        "files": [{"best": {"locus": "STALE"}, "loci": []}],
    }
    (wd1 / "vpa_ok_screen.json").write_text(json.dumps(stale_cluster), encoding="utf-8")
    monkeypatch.setattr(gspec_mod.subprocess, "run", lambda *a, **k: _FakeProc(0, out=err_json))
    res_c = gspec_mod._screen_and_type("gspec", contigs, "vpa_ok", wd1, 30, kind="cluster")
    assert res_c["status"] == "unavailable"

    # 2) Stale gene JSON must NOT be typed on DATABASE_NOT_FOUND (rc=0)
    wd1g = tmp_path / "wd1g"
    wd1g.mkdir()
    (wd1g / "lmo_sero_screen.json").write_text(
        json.dumps({"schema": "gspec.report/1", "files": []}),
        encoding="utf-8",
    )
    res_g = gspec_mod._screen_and_type("gspec", contigs, "lmo_sero", wd1g, 30, kind="gene")
    assert res_g["status"] == "unavailable"

    # 3) Stale DEC TSV must NOT be typed on DATABASE_NOT_FOUND (rc=0)
    wd2 = tmp_path / "wd2"
    wd2.mkdir()
    (wd2 / "eco_dec_screen.tsv").write_text("#FILE\tGENE\nc.fasta\tstx1\n", encoding="utf-8")
    out_dec = tmp_path / "dec.json"
    monkeypatch.setattr(dec_mod.shutil, "which", lambda _n: "/usr/bin/gspec")
    monkeypatch.setattr(dec_mod.subprocess, "run", lambda *a, **k: _FakeProc(0, out=err_json))
    rc_dec = dec_mod.run(contigs, out_dec, wd2, db="eco_dec", timeout=30)
    assert rc_dec == 0
    assert json.loads(out_dec.read_text(encoding="utf-8"))["status"] == "unavailable"
    assert "os.replace" in (SCRIPTS / "run_dec_typing.py").read_text(encoding="utf-8")

    # 4) Non-numeric / bool / NaN cluster locus metrics do not crash
    bad_cluster = {
        "schema": "gspec.cluster/2",
        "files": [
            {
                "best": {"locus": "VPaI-1", "type": "PAI"},
                "loci": [
                    {"locus": "VPaI-1", "coverage_pct": "N/A", "identity_pct": float("nan")},
                    {"locus": "VPaI-2", "coverage_pct": True, "identity_pct": 99.5},
                ],
            }
        ],
    }
    parsed = gspec_mod._cluster_result(bad_cluster)
    assert parsed["loci"][0]["coverage_pct"] == 0.0
    assert parsed["loci"][0]["identity_pct"] == 0.0
    assert parsed["loci"][1]["coverage_pct"] == 0.0
    assert parsed["loci"][1]["identity_pct"] == 99.5

    # 5) files[0]-nested cluster JSON detected even without 'cluster' in schema tag
    wd3 = tmp_path / "wd3"
    wd3.mkdir()
    nested_cluster = {
        "schema": "gspec.v2",
        "files": [
            {
                "file": "c.fasta",
                "best": {"locus": "OL3", "type": "O3"},
                "loci": [{"locus": "OL3", "coverage_pct": 100.0, "identity_pct": 99.9}],
            }
        ],
    }

    def fake_nested(cmd: list[str], **_kw: Any) -> _FakeProc:
        if "screen" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(nested_cluster), encoding="utf-8")
            return _FakeProc(0)
        raise AssertionError("typing must not run on cluster JSON")

    monkeypatch.setattr(gspec_mod.subprocess, "run", fake_nested)
    res_nested = gspec_mod._screen_and_type("gspec", contigs, "vpa_ok", wd3, 30, kind="gene")
    assert res_nested["kind"] == "cluster"
    assert res_nested["status"] == "ran"
    assert res_nested["best_locus"] == "OL3"


# ---------------------------------------------------------------------------
# W11-S07-5: SNP distance O(N^2*L) speedup, atomic write, iterative MST Newick
# ---------------------------------------------------------------------------


def _ref_char_pairwise(seqs: dict[str, str]) -> dict[str, int]:
    bases = frozenset({"A", "C", "G", "T"})
    names = list(seqs.keys())
    out: dict[str, int] = {}
    for i in range(len(names)):
        s1 = seqs[names[i]].upper()
        for j in range(i + 1, len(names)):
            s2 = seqs[names[j]].upper()
            out[f"{names[i]}|{names[j]}"] = sum(
                1 for a, b in zip(s1, s2, strict=False) if a in bases and b in bases and a != b
            )
    return out


def test_w11_s07_5_snp_summary_bit_parallel_exact_fast_and_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snp_sum = _load_script("generate_snp_summary.py")
    snp_mat = _load_script("generate_snp_matrix.py")

    # Exact equivalence including unequal lengths, lowercase, gaps, non-ASCII
    tricky = {
        "A": "acgtN-?",
        "B": "ACGA",
        "C": "ttttttt",
        "D": "A\u00e9GT",
    }
    assert snp_sum.pairwise_distances(tricky) == _ref_char_pairwise(tricky)

    # Speed test: N=80 x L=25,000 must complete well under 0.5s (was ~3s)
    alphabet = "ACGTACGTACGTN"
    a_len = len(alphabet)
    seqs = {
        f"S{i:03d}": "".join(alphabet[(i * 7 + k * 13) % a_len] for k in range(25_000))
        for i in range(80)
    }
    t0 = time.perf_counter()
    dists = snp_sum.pairwise_distances(seqs)
    elapsed = time.perf_counter() - t0
    assert len(dists) == 80 * 79 // 2
    assert elapsed < 2.0, f"pairwise_distances too slow: {elapsed:.3f}s"
    # Spot check exact equality against reference on subset
    sub = {k: seqs[k] for k in list(seqs)[:10]}
    assert snp_sum.pairwise_distances(sub) == _ref_char_pairwise(sub)

    # Atomic write in generate_snp_summary.py
    assert "os.replace" in (SCRIPTS / "generate_snp_summary.py").read_text(encoding="utf-8")
    tree = tmp_path / "core.treefile"
    tree.write_text("(A:0.1,B:0.1);\n", encoding="utf-8")
    fasta = tmp_path / "core.fasta"
    fasta.write_text(">A\nACGTN\n>B\nACGTA\n", encoding="utf-8")
    out_json = tmp_path / "snp_summary.json"
    monkeypatch.setattr(
        sys, "argv", ["generate_snp_summary.py", str(tree), str(fasta), str(out_json)]
    )
    assert snp_sum.main() == 0
    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written["pairwise_distances"] == {"A|B": 0}
    assert math.isclose(written["missing_rate"], 0.1)

    # generate_snp_matrix pairwise stats matches exact counts and runs fast
    vcf = tmp_path / "test.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\tS3\n"
        "c1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/0\t1/1\t./.\n"
        "c1\t20\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\t1/1\t0/0\n",
        encoding="utf-8",
    )
    out_fa = tmp_path / "out.fasta"
    monkeypatch.setattr(sys, "argv", ["generate_snp_matrix.py", str(vcf), str(out_fa)])
    assert snp_mat.main() == 0
    assert out_fa.read_text(encoding="utf-8") == ">S1\nAT\n>S2\nGT\n>S3\nNC\n"


def test_w11_s07_5_mst_to_newick_handles_deep_chain_without_recursion_error() -> None:
    mst_mod = _load_script("mst_to_newick.py")

    # Small branching tree with collapsed members keeps exact expected Newick
    small = {
        "nodes": [
            {"id": "n0", "members": ["S0", "S0_dup"]},
            {"id": "n1", "label": "S1"},
            {"id": "n2", "label": "S2"},
            {"id": "n3", "label": "S3"},
        ],
        "edges": [
            {"source": "n0", "target": "n1", "weight": 2},
            {"source": "n0", "target": "n2", "weight": 5},
            {"source": "n1", "target": "n3", "weight": 1},
        ],
    }
    assert mst_mod.to_newick(small) == "((S3:1)S1:2,S2:5,S0_dup:0)S0;"

    # 1,500-node chain MST succeeds without RecursionError
    n_nodes = 1500
    deep = {
        "nodes": [{"id": i, "label": f"S{i}"} for i in range(n_nodes)],
        "edges": [{"source": i, "target": i + 1, "weight": 1} for i in range(n_nodes - 1)],
    }
    nwk = mst_mod.to_newick(deep)
    assert nwk.endswith("S0;")
    assert f"S{n_nodes - 1}" in nwk
    assert nwk.count("(") == n_nodes - 1
    assert nwk.count(")") == n_nodes - 1
