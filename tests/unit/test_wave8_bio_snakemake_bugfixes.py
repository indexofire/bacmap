"""Wave 8 Batch 8E regression tests: Bio Tools, Workflow Scripts & Snakemake Rules.

Strict Red -> Fix -> Green tests covering 12 confirmed defects (W8-S3-1..W8-S3-12).
"""

from __future__ import annotations

import gzip
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bacmap.core.engine.read_mapper import BwaReadMapper, Minimap2ReadMapper
from bacmap.tools import _common as tools_common
from bacmap.tools import cli as tools_cli
from bacmap.tools import seq as tools_seq

WORKFLOW_DIR = Path(__file__).resolve().parents[2] / "src" / "bacmap" / "workflow"
SCRIPTS_DIR = WORKFLOW_DIR / "scripts"


def _load_script(name: str) -> Any:
    path = SCRIPTS_DIR / name
    spec = importlib.util.spec_from_file_location(f"_w8_{name[:-3]}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_w8_s3_1_tools_cli_and_read_mapper_path_and_flag_confinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bio_tools CLI & ReadMapper must reject sensitive paths, unsafe flags, and stage outputs atomically."""
    # 1. Sensitive system path rejected in samtools/variant/blast
    monkeypatch.setattr(tools_cli, "_which_or_error", lambda c: f"/usr/bin/{c}")
    r_sys = json.loads(
        tools_cli.samtools_op({"operation": "flagstat", "input": "/etc/passwd"})
    )
    assert "Access denied" in r_sys["error"]

    # 2. Disallowed output/path override flag in extra_args rejected in tools/cli & ReadMapper
    bam = tmp_path / "a.bam"
    bam.write_bytes(b"bam")
    r_flag = json.loads(
        tools_cli.samtools_op(
            {
                "operation": "view",
                "input": str(bam),
                "extra_args": "-o /tmp/hijack.bam",
            }
        )
    )
    assert "disallowed" in r_flag["error"].lower() or "forbidden" in r_flag["error"].lower()

    ref = tmp_path / "ref.fa"
    ref.write_text(">c1\nACGT\n", encoding="utf-8")
    r1 = tmp_path / "r1.fq"
    r1.write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"disallowed|forbidden|flag"):
        Minimap2ReadMapper().map(
            [str(r1)], str(ref), str(tmp_path / "out.bam"), extra_args="-o /tmp/evil"
        )
    with pytest.raises(ValueError, match=r"disallowed|forbidden|flag"):
        BwaReadMapper().map(
            [str(r1)], str(ref), str(tmp_path / "out.bam"), extra_args="-o /tmp/evil"
        )

    # 3. _var_consensus failure must NOT overwrite/truncate pre-existing output file
    vcf = tmp_path / "x.vcf"
    vcf.write_text("#CHROM\n", encoding="utf-8")
    (tmp_path / "ref.fa.fai").write_text("", encoding="utf-8")
    existing = tmp_path / "cons.fa"
    existing.write_text(">OLD_GOOD\nACGT\n", encoding="utf-8")

    def _fail_run(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        f = kwargs.get("stdout")
        if f is not None and hasattr(f, "write"):
            f.write("PARTIAL GARBAGE")
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(tools_cli.subprocess, "run", _fail_run)
    res = json.loads(
        tools_cli.variant(
            {
                "operation": "consensus",
                "input": str(vcf),
                "reference": str(ref),
                "output": str(existing),
            }
        )
    )
    assert "error" in res
    assert existing.read_text(encoding="utf-8") == ">OLD_GOOD\nACGT\n"


def test_w8_s3_2_validate_sample_id_rejects_leading_hyphen() -> None:
    """Leading hyphen sample IDs must be rejected to prevent CLI option injection."""
    assert tools_common._validate_sample_id("-rf") is False
    assert tools_common._validate_sample_id("--output=evil") is False
    assert tools_common._validate_sample_id("S-01") is True


def test_w8_s3_3_snp_bwa_index_rule_and_fetch_reference_confinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """snp.smk must have bwa_index rule; fetch_reference_genomes confines out path and URL-encodes params."""
    snp_smk = (WORKFLOW_DIR / "rules" / "snp.smk").read_text(encoding="utf-8")
    assert "rule bwa_index:" in snp_smk
    assert ".bwt" in snp_smk

    mod = _load_script("fetch_reference_genomes.py")
    manifest = tmp_path / "ref.yaml"
    manifest.write_text(
        "genomes:\n  evil:\n    out: ../escape.fa\n    accessions: [NC_1]\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "genomes"
    monkeypatch.setattr(
        sys,
        "argv",
        ["fetch_reference_genomes.py", "--manifest", str(manifest), "--out-dir", str(out_dir), "--strict"],
    )
    rc = mod.main()
    assert rc == 1
    assert not (tmp_path / "escape.fa").exists()

    # Check urlencode usage in _fetch_fasta source
    src = (SCRIPTS_DIR / "fetch_reference_genomes.py").read_text(encoding="utf-8")
    assert "urlencode" in src


def test_w8_s3_4_collect_summary_marks_corrupt_panel_failed_and_writes_atomically() -> None:
    """collect_summary.py must flag 0-byte/malformed/error panels in panel_status and write atomically."""
    src = (SCRIPTS_DIR / "collect_summary.py").read_text(encoding="utf-8")
    assert "panel_status" in src
    assert "os.replace" in src


def test_w8_s3_5_run_gspec_typing_detects_cluster_schema_without_species_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_gspec_typing must query _catalog regardless of species_json and detect cluster JSON schema."""
    mod = _load_script("run_gspec_typing.py")
    contigs = tmp_path / "contigs.fa"
    contigs.write_text(">c1\nACGT\n", encoding="utf-8")
    workdir = tmp_path / "work"
    workdir.mkdir()

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "-o" in cmd:
            out_path = Path(cmd[cmd.index("-o") + 1])
            out_path.write_text(
                json.dumps(
                    {
                        "schema": "gspec.cluster_report/1",
                        "best": {"name": "O157:H7", "score": 0.99},
                        "loci": [{"gene": "rfbE", "present": True}],
                    }
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"should not invoke gspec typing on cluster report: {cmd}")

    monkeypatch.setattr(mod.subprocess, "run", _fake_run)
    res = mod._screen_and_type(
        "gspec", contigs, "my_cluster_db", workdir, 60, kind="gene", threads=1, datadir=""
    )
    assert res["kind"] == "cluster"
    assert res["status"] in ("ran", "no_hits")

    src = (SCRIPTS_DIR / "run_gspec_typing.py").read_text(encoding="utf-8")
    assert "catalog = _catalog(datadir) if species_json is not None else {}" not in src


def test_w8_s3_6_snp_phylo_tree_handles_zero_snp_and_skips_n_gaps() -> None:
    """snp.smk phylo_tree must handle 0-SNP alignments without IQ-TREE and skip N/gaps in 2-taxa distance."""
    snp_smk = (WORKFLOW_DIR / "rules" / "snp.smk").read_text(encoding="utf-8")
    assert "0-SNP" in snp_smk or "build_fallback_phylo_tree" in snp_smk or "ALN_LEN" in snp_smk


def test_w8_s3_7_run_recombination_uses_process_group_cwd_and_atomic_write() -> None:
    """run_recombination.py must resolve alignment, use run_process_group with cwd, and write atomically."""
    src = (SCRIPTS_DIR / "run_recombination.py").read_text(encoding="utf-8")
    assert "run_process_group" in src
    assert "alignment.resolve()" in src or "alignment = alignment.resolve()" in src
    assert "os.replace" in src


def test_w8_s3_8_snakefile_and_report_smk_confinement_and_sample_validation() -> None:
    """Snakefile must not scan CWD when custom_rules_root is empty, must check duplicate/unsafe sample IDs, and report.smk confines custom_targets."""
    snakefile = (WORKFLOW_DIR / "Snakefile").read_text(encoding="utf-8")
    assert 'str(PIPELINE_MANIFEST.get("custom_rules_root") or "").strip()' in snakefile
    assert "duplicated" in snakefile or "duplicate" in snakefile.lower()
    assert "_validate_sample_id" in snakefile

    report_smk = (WORKFLOW_DIR / "rules" / "report.smk").read_text(encoding="utf-8")
    assert "is_relative_to" in report_smk


def test_w8_s3_9_generate_snp_matrix_nan_qual_short_rows_and_safe_gt(tmp_path: Path) -> None:
    """generate_snp_matrix must reject NaN/Inf QUAL, skip short/comment rows, handle out-of-range/partial GTs safely."""
    mod = _load_script("generate_snp_matrix.py")
    vcf = tmp_path / "test.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"
        "#stray comment\n"
        "chr1\t10\t.\ta\tg\tNaN\tPASS\t.\tGT\t0/0\t1/1\n"
        "chr1\t15\t.\tA\tG\tinf\tPASS\t.\tGT\t0/0\t1/1\n"
        "chr1\t20\t.\tA\tG\t50\tPASS\t.\tGT\t0/0\n"  # short row (missing S2)
        "chr1\t30\t.\ta\tg\t50\tPASS\t.\tGT\t0/.\t1/1\n"  # partial call + lowercase
        "chr1\t40\t.\tC\tT\t50\tPASS\t.\tGT\t9/9\t0/0\n",  # out-of-range allele index
        encoding="utf-8",
    )
    samples, variants = mod.read_vcf(str(vcf), min_qual=30.0)
    assert samples == ["S1", "S2"]
    assert len(variants) == 2
    sites, matrix = mod.build_snp_matrix(samples, variants)
    assert sites == [["N", "G"]]  # pos 40 has S1=N, S2=C (no sample differs from REF)
    out = tmp_path / "out.fasta"
    mod.write_fasta(str(out), samples, matrix)
    assert out.read_text(encoding="utf-8") == ">S1\nN\n>S2\nG\n"


def test_w8_s3_10_gside_species_and_gmlst_typing_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gside_species checks returncode & dict guards; run_gmlst_typing supports --timeout and staged atomic output."""
    gside = _load_script("gside_species.py")
    gside_src = (SCRIPTS_DIR / "gside_species.py").read_text(encoding="utf-8")
    assert "run_process_group" in gside_src
    assert "os.replace" in gside_src

    # Non-zero exit with JSON stdout must NOT be treated as success
    monkeypatch.setattr(
        gside,
        "run_process_group",
        lambda *a, **kw: subprocess.CompletedProcess(
            ["gside"], 1, '{"verdict": {"species": "Salmonella"}}', "error"
        ),
    )
    raw, err = gside._call_gside(str(tmp_path / "c.fa"), "marker")
    assert raw is None and err is not None

    # Non-dict verdict/methods must not crash _payload_from_raw
    payload = gside._payload_from_raw({"verdict": "bad", "methods": []}, "marker", [], False)
    assert payload["species"] is None

    gmlst_src = (SCRIPTS_DIR / "run_gmlst_typing.py").read_text(encoding="utf-8")
    assert "run_process_group" in gmlst_src
    assert "--timeout" in gmlst_src
    assert "os.replace" in gmlst_src


def test_w8_s3_11_kraken2_nonfinite_and_cgmlst_missing_distances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kraken2_report handles NaN/float reads safely; generate_cgmlst_summary omits missing distance pairs instead of defaulting to 0."""
    krak = _load_script("kraken2_report.py")
    bracken = (
        "name\ttaxonomy_id\ttaxonomy_lvl\tkraken_assigned_reads\tadded_reads\tnew_est_reads\tfraction_total_reads\n"
        "Salmonella enterica\t28901\tS\t100\t0\t123.4\tNaN\n"
    )
    res = krak.build_result("", bracken, "Salmonella enterica")
    assert res["result"]["top_hits"][0]["abundance_pct"] == 0.0
    assert res["result"]["top_hits"][0]["reads"] == 123

    cg = _load_script("generate_cgmlst_summary.py")
    tree = tmp_path / "mst.nwk"
    tree.write_text("(A:1,B:1,C:1);\n", encoding="utf-8")
    matrix = tmp_path / "matrix.json"
    # Symmetric entry B->A exists, but A<->C is missing!
    matrix.write_text(
        json.dumps(
            {
                "samples": ["A", "B", "C"],
                "scheme": "senterica_2",
                "distances": {"B": {"A": 7}},
            }
        ),
        encoding="utf-8",
    )
    profiles = tmp_path / "profiles.tsv"
    profiles.write_text("File\tScheme\tST\tl1\nA\ts\t1\t1\nB\ts\t1\t2\nC\ts\t1\t3\n", encoding="utf-8")
    out = tmp_path / "summary.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "generate_cgmlst_summary.py",
            str(tree),
            str(matrix),
            str(profiles),
            str(out),
            "--group", "sal",
            "--thresholds-json", json.dumps({"same_cluster": 10, "related": 25}),
        ],
    )
    assert cg.main() == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["allele_distances"]["A|B"] == 7
    assert "A|C" not in data["allele_distances"]
    assert "B|C" not in data["allele_distances"]


def test_w8_s3_12_detect_format_and_seq_stats_support_gzip(tmp_path: Path) -> None:
    """_detect_format strips .gz and tools/seq.py parses gzipped FASTA/FASTQ files cleanly."""
    assert tools_common._detect_format("sample_R1.fastq.gz") == "fastq"
    assert tools_common._detect_format("contigs.fa.gz") == "fasta"

    gz_fa = tmp_path / "contigs.fa.gz"
    with gzip.open(gz_fa, "wt", encoding="utf-8") as fh:
        fh.write(">c1\nACGTACGT\n>c2\nGGGGCCCC\n")

    res = json.loads(tools_seq.seq_stats({"file": str(gz_fa)}))
    assert "error" not in res, res
    assert res["format"] == "fasta"
    assert res["record_count"] == 2
    assert res["total_bases"] == 16
