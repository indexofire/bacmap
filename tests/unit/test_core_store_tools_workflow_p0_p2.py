"""Regression tests for Core, Store, Tools, and Workflow P0/P1/P2 fixes."""

from __future__ import annotations

import ast
import json
import logging
import sqlite3
import stat
import subprocess
import sys
import threading
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bacmap import config as bacmap_config
from bacmap.core.engine import read_mapper
from bacmap.core.engine.backends.kma import KmaBackend
from bacmap.core.pipeline import resources as core_resources
from bacmap.core.verify.deterministic_verifier import CheckResult, VerificationResult
from bacmap.core.verify.nli_reflector import (
    latest_review_flag,
    record_reflection_event,
    reflect,
)
from bacmap.core.verify.nli_types import StrainFacts
from bacmap.store import baseline as baseline_store
from bacmap.store import results_layout
from bacmap.store import runs as runs_store
from bacmap.store.genome_object_service import GenomeObject, GenomeObjectService, ObjectType
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.tools import _common as tools_common
from bacmap.tools import cli as tools_cli
from bacmap.tools import models as tool_models
from bacmap.tools import pipeline as tools_pipeline
from bacmap.tools import seq as tools_seq
from bacmap.tools import tool_catalog
from bacmap.workflow import progress as wf_progress
from bacmap.workflow import runner as wf_runner
from bacmap.workflow import samples_registry as sr
from bacmap.workflow import snp_pipeline

SRC = Path(__file__).resolve().parents[2] / "src" / "bacmap"


# ---------------------------------------------------------------------------
# P0-1: bio_variant(operation="consensus") real subprocess.run (no capture_output+stdout crash)
# ---------------------------------------------------------------------------


def test_variant_consensus_real_subprocess_does_not_crash(tmp_path: Path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_bcftools = bin_dir / "bcftools"
    fake_bcftools.write_text("#!/bin/sh\necho '>chr1'\necho 'ACGT'\n", encoding="utf-8")
    fake_bcftools.chmod(fake_bcftools.stat().st_mode | stat.S_IXUSR)

    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")
    (tmp_path / "ref.fa.fai").write_text("chr1\t4\t6\t4\t5\n", encoding="utf-8")
    vcf = tmp_path / "in.vcf"
    vcf.write_text("#CHROM\n", encoding="utf-8")
    out = tmp_path / "cons.fa"

    env = dict(tools_common._PIXI_ENV)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    monkeypatch.setattr(tools_cli, "_PIXI_ENV", env)
    monkeypatch.setattr(tools_cli, "_which_or_error", lambda name: str(fake_bcftools))

    raw = tools_cli.variant(
        {
            "operation": "consensus",
            "input": str(vcf),
            "reference": str(ref),
            "output": str(out),
        }
    )
    payload = json.loads(raw)
    assert "error" not in payload, payload
    assert payload["operation"] == "consensus"
    assert out.read_text(encoding="utf-8").strip() == ">chr1\nACGT"


# ---------------------------------------------------------------------------
# P0-2: 8 KB tail truncation in _run_cmd, bio_blast, bio_variant(query)
# ---------------------------------------------------------------------------


def test_run_cmd_max_stdout_none_returns_full_output() -> None:
    cmd = [sys.executable, "-c", "print('A' * 12000)"]
    truncated = tools_common._run_cmd(cmd)
    assert len(truncated["stdout"]) == 8000
    full = tools_common._run_cmd(cmd, max_stdout=None)
    assert len(full["stdout"]) >= 12000


def test_blast_local_does_not_truncate_large_output(tmp_path: Path, monkeypatch) -> None:
    subj = tmp_path / "subj.fa"
    subj.write_text(">s1\nACGT\n", encoding="utf-8")
    (tmp_path / "subj.fa.blastdb.nhr").write_text("", encoding="utf-8")
    out_file = tmp_path / "blast.tsv"

    # Build >12 KB of tabular BLAST rows (~200 rows)
    rows = [
        f"q{i:04d}\tsubj_{i:04d}_padding_for_size\t99.5\t100\t0\t0\t1\t100\t1\t100\t1e-50\t200.0"
        for i in range(200)
    ]
    big_tsv = "\n".join(rows) + "\n"
    assert len(big_tsv) > 12000

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tsv_source = tmp_path / "canned.tsv"
    tsv_source.write_text(big_tsv, encoding="utf-8")
    fake_blastn = bin_dir / "blastn"
    fake_blastn.write_text(f"#!/bin/sh\ncat '{tsv_source}'\n", encoding="utf-8")
    fake_blastn.chmod(fake_blastn.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(tools_cli, "_which_or_error", lambda name: str(fake_blastn))
    payload = json.loads(
        tools_cli.blast(
            {
                "mode": "local",
                "query": "ACGTACGT",
                "database": str(subj),
                "program": "blastn",
                "output_file": str(out_file),
            }
        )
    )
    assert payload["hit_count"] == 200
    assert payload["hits"][0]["query"] == "q0000"
    assert len(out_file.read_text(encoding="utf-8").splitlines()) == 200


def test_variant_query_does_not_truncate_large_output(tmp_path: Path, monkeypatch) -> None:
    vcf = tmp_path / "in.vcf"
    vcf.write_text("#CHROM\n", encoding="utf-8")
    lines = [f"chr1\t{i}\tA\tT\t99.0\t{'X' * 40}" for i in range(250)]
    big_out = "\n".join(lines) + "\n"
    assert len(big_out) > 12000

    source = tmp_path / "query_out.txt"
    source.write_text(big_out, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_bcftools = bin_dir / "bcftools"
    fake_bcftools.write_text(f"#!/bin/sh\ncat '{source}'\n", encoding="utf-8")
    fake_bcftools.chmod(fake_bcftools.stat().st_mode | stat.S_IXUSR)

    env = dict(tools_common._PIXI_ENV)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    monkeypatch.setattr(tools_common, "_PIXI_ENV", env)
    monkeypatch.setattr(tools_cli, "_which_or_error", lambda name: str(fake_bcftools))

    payload = json.loads(tools_cli.variant({"operation": "query", "input": str(vcf)}))
    assert payload["record_count"] == 250
    assert payload["results"][0].startswith("chr1\t0\t")


# ---------------------------------------------------------------------------
# P1-3: FASTA registration UNK / unresolved verdict escalates to Tier-2 (ani)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "marker_verdict",
    ["UNK", "not_salmonella", "unidentified", "unclassified", "pending_gside", "N/A"],
)
def test_detect_species_call_escalates_on_unresolved_verdict(
    tmp_path: Path, monkeypatch, marker_verdict: str
) -> None:
    class _Proc:
        def __init__(self, species: str) -> None:
            self.returncode = 0
            self.stdout = json.dumps({"methods": {"x": {"species": species}}})

    def fake_run(cmd, *args, **kwargs):
        if cmd[-1] == "marker":
            return _Proc(marker_verdict)
        return _Proc("Clostridioides_difficile")

    monkeypatch.setattr(sr.subprocess, "run", fake_run)
    call = sr.detect_species_call(tmp_path / "x.fna")
    assert call.code == "CDI"
    assert call.method == "ani"
    assert [a["mode"] for a in call.attempts] == ["marker", "ani"]


# ---------------------------------------------------------------------------
# P1-4: ADR-04 input models (reference, window, ToolSelectionOptionsInput)
# ---------------------------------------------------------------------------


def test_adr04_input_models_accept_mpileup_reference_and_gc_skew_window() -> None:
    sam = tool_models.BioSamtoolsInput.model_validate(
        {"operation": "mpileup", "input": "a.bam", "output": "a.mpileup", "reference": "ref.fa"}
    )
    assert sam.reference == "ref.fa"

    seq = tool_models.BioSeqOpsInput.model_validate(
        {"operation": "gc_skew", "sequence": "GGGGCCCC", "window": 4}
    )
    assert seq.window == 4
    with pytest.raises(Exception):
        tool_models.BioSeqOpsInput.model_validate(
            {"operation": "gc_skew", "sequence": "GGGGCCCC", "window": 0}
        )

    assert issubclass(
        tool_catalog.ToolSelectionOptionsInput, tool_models.BioToolSelectionOptionsInput
    )
    with pytest.raises(Exception):
        tool_catalog.ToolSelectionOptionsInput.model_validate({"tool": "invalid_tool"})


# ---------------------------------------------------------------------------
# P1-5: HTML report stored XSS escaping
# ---------------------------------------------------------------------------


def test_html_report_escapes_xss_in_cgmlst_and_verifier(tmp_path: Path) -> None:
    import importlib.util

    script = SRC / "tools" / "_scripts" / "generate_report.py"
    spec = importlib.util.spec_from_file_location("test_gen_report_xss", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    xss = '<script>alert("xss")</script>'
    nearest_stub = types.SimpleNamespace(
        nearest=[types.SimpleNamespace(sample_id=xss, distance=3)]
    )
    table_html = mod._cgmlst_nearest_table(nearest_stub)
    assert "<script>" not in table_html
    assert "&lt;script&gt;" in table_html

    caveat_html = mod._cgmlst_caveats_html([f"bad {xss}"])
    assert "<script>" not in caveat_html
    assert "&lt;script&gt;" in caveat_html

    summary = {
        "sample": "S1",
        "steps": {
            "species": {"verdict": "Salmonella"},
            "mlst": {"st": "19", "scheme": "salmonella", "alleles": {}},
            "serotype": {"value": "Typhimurium"},
            "amr": {},
            "plasmid": {},
            "dec": {},
        },
    }
    verification = VerificationResult(
        passed=False,
        failed_count=1,
        checks=[CheckResult(name=xss, passed=False, message=f"detail {xss}")],
        needs_human_review=True,
    )
    out = tmp_path / "report.html"
    mod.generate_html("S1", summary, verification, out)
    rendered = out.read_text(encoding="utf-8")
    assert '<script>alert("xss")</script>' not in rendered
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in rendered


# ---------------------------------------------------------------------------
# P1-6: Salmonella sen_sero does NOT pollute steps.dec.shigella_serotype
# ---------------------------------------------------------------------------


def test_collect_summary_sen_sero_does_not_pollute_dec(tmp_path: Path) -> None:
    script = SRC / "workflow" / "scripts" / "collect_summary.py"
    species_path = tmp_path / "species.json"
    species_path.write_text(json.dumps({"species": "Salmonella_enterica"}), encoding="utf-8")
    mlst_path = tmp_path / "mlst.json"
    mlst_path.write_text(
        json.dumps({"schema_version": "gmlst-typing-v1", "data": [{"st": 19, "scheme": "senterica"}]}),
        encoding="utf-8",
    )
    asm_path = tmp_path / "asm.tsv"
    asm_path.write_text("file\tformat\ttype\tnum_seqs\tsum_len\na.fa\tFASTA\tDNA\t10\t4800000\n")
    quast_path = tmp_path / "quast.tsv"
    quast_path.write_text("", encoding="utf-8")
    gspec_path = tmp_path / "typing.json"
    gspec_path.write_text(
        json.dumps(
            {
                "status": "ran",
                "databases": {
                    "sen_sero": {
                        "status": "ran",
                        "schemes": {"serotype": "Typhimurium"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    out_summary = tmp_path / "summary.json"

    fake_snakemake = types.SimpleNamespace(
        wildcards=types.SimpleNamespace(sample="SAL1"),
        input=types.SimpleNamespace(
            species_id=str(species_path),
            mlst=str(mlst_path),
            assembly_stats=str(asm_path),
            quast=str(quast_path),
            gspec_typing=str(gspec_path),
            amrfinderplus=str(tmp_path / "missing_amr.tsv"),
        ),
        output=types.SimpleNamespace(summary=str(out_summary)),
    )
    globs: dict[str, Any] = {"snakemake": fake_snakemake}
    exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), globs)  # noqa: S102

    summary = json.loads(out_summary.read_text(encoding="utf-8"))
    assert summary["steps"]["serotype"]["value"] == "Typhimurium"
    assert summary["steps"]["serotype"]["method"] == "gspec sen_sero"
    assert summary["steps"]["dec"]["status"] == "not_applicable"
    assert "shigella_serotype" not in summary["steps"]["dec"]
    assert "primary_serotype" not in summary["steps"]["dec"]


# ---------------------------------------------------------------------------
# P1-7: v1.10.72 panel & virulence schema drift (get_result, strain_index, progress)
# ---------------------------------------------------------------------------


def test_v11072_panel_and_virulence_schema_across_pipeline_store_progress(
    tmp_path: Path, monkeypatch
) -> None:
    results_dir = tmp_path / "results"
    rep_dir = results_dir / "S72" / "report"
    rep_dir.mkdir(parents=True)
    summary_doc = {
        "sample": "S72",
        "steps": {
            "species": {"species": "Salmonella_enterica"},
            "mlst": {"st": "19", "scheme": "senterica", "alleles": {}},
            "serotype": {"value": "Enteritidis", "method": "gspec sen_sero"},
            "amr": {
                "abricate_card": [{"GENE": "blaTEM-1"}],
                "databases": {
                    "card": [{"GENE": "blaTEM-1"}],
                    "resfinder": [{"GENE": "tet(A)"}],
                },
            },
            "virulence": {
                "databases": {
                    "vfdb": [{"GENE": "invA", "%COVERAGE": 100.0, "%IDENTITY": 99.5}],
                    "victors": [{"GENE": "spvB", "%COVERAGE": 98.0, "%IDENTITY": 99.0}],
                }
            },
            "plasmid": {
                "plasmidfinder": [],
                "databases": {"plasmidfinder": [{"GENE": "IncFII"}]},
            },
            "dec": {"status": "not_applicable"},
        },
    }
    summary_file = rep_dir / "S72_summary.json"
    summary_file.write_text(json.dumps(summary_doc), encoding="utf-8")

    # 1. tools/pipeline.py::get_result
    monkeypatch.setattr(tools_pipeline, "_RESULTS_DIR", results_dir)
    res = json.loads(tools_pipeline.get_result({"sample_id": "S72"}))
    assert res["amr_genes_count"] == 2  # blaTEM-1 + tet(A) deduplicated
    assert res["virulence_genes_count"] == 2  # invA + spvB
    assert res["plasmid_count"] == 1  # IncFII

    # 2. workflow/progress.py::parse_summary
    prog = wf_progress.parse_summary(summary_file)
    assert prog["serotype"] == "Enteritidis"
    assert prog["amr_count"] == 2

    # 3. store/strain_index.py::rebuild_from_gom
    gom_db = tmp_path / "gom.sqlite"
    with GenomeObjectService(gom_db) as gos:
        gos.create(
            GenomeObject(
                object_id="analysis:S72:1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="test",
                payload={"analysis_type": "sample_analysis", "summary": summary_doc},
                pipeline_version="1.0.0",
                tool_versions={"gspec": "0.10"},
                organism="Salmonella_enterica",
                strain_id="S72",
            )
        )
    with StrainGenotypeIndex(gom_db) as idx:
        gom_conn = sqlite3.connect(gom_db)
        gom_conn.row_factory = sqlite3.Row
        try:
            assert idx.rebuild_from_gom(gom_conn) == 1
        finally:
            gom_conn.close()
        sample = idx.get_sample("S72")
        assert sample is not None
        assert set(sample["card_genes"]) == {"blaTEM-1", "tet(A)"}
        assert set(sample["vfdb_genes"]) == {"invA", "spvB"}
        assert sample["n_vfdb"] == 2
        assert sample["plasmids"] == ["IncFII"]


# ---------------------------------------------------------------------------
# P1-8: SQLite read-lock avoidance, concurrent atomic publish, idempotent finalize_run
# ---------------------------------------------------------------------------


def test_strain_index_read_path_does_not_take_write_lock_when_synced(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data_db = home / "data" / "bacmap.sqlite"
    with SpecimenService(data_db) as sp, IsolateService(data_db) as iso:
        sp.ensure("SP1", owner_user_id="alice")
        iso.ensure("ISO1", specimen_id="SP1")
    gom_db = home / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(
            strain_id="S1",
            specimen_id="SP1",
            isolate_id="ISO1",
            owner_user_id="alice",
        )
        # Hold an independent write transaction on gom.sqlite: if get_sample /
        # sync_owners_from_data_db tried BEGIN IMMEDIATE, it would block/fail.
        blocker = sqlite3.connect(str(gom_db), timeout=0.2, isolation_level=None)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            idx._conn.execute("PRAGMA busy_timeout = 100")
            assert idx.sync_owners_from_data_db() == 0
            row = idx.get_sample("S1")
            assert row is not None and row["owner_user_id"] == "alice"
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()


def test_baseline_publish_atomic_concurrent_versions(tmp_path: Path) -> None:
    db = tmp_path / "baseline.sqlite"

    def _manifest(tag: str) -> dict[str, Any]:
        return {
            "schema": "baseline_candidate/2",
            "scope": {"pathogen": tag},
            "strains": [
                {
                    "strain_id": f"S-{tag}",
                    "features": {
                        "species": "Salmonella",
                        "isolation_date": "2026-01-01",
                        "province": "ZJ",
                        "sample_source": "food",
                    },
                    "checks": {"analysis_ok": True, "qc_ok": True, "metadata_ok": True},
                    "qc": {"ok": True, "status": "passed", "source": "assembly_only"},
                    "result_ref": {
                        "kind": "legacy_summary",
                        "summary_path": "results/S/report/S_summary.json",
                        "summary_sha256": "a" * 64,
                    },
                }
            ],
            "excluded": [],
        }

    versions: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        try:
            v = baseline_store.publish(db, _manifest(str(i)), "admin", "sig")
            with lock:
                versions.append(v)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert sorted(versions) == [1, 2, 3, 4]
    releases = baseline_store.list_releases(db)
    assert [r["parent_version"] for r in releases] == [None, 1, 2, 3]


def test_finalize_run_idempotent_preserves_sealed_hash(tmp_path: Path, monkeypatch) -> None:
    wf = tmp_path / "wf"
    (wf / "config").mkdir(parents=True)
    (wf / "config" / "config.yaml").write_text("iqtree_seed: 42\n", encoding="utf-8")
    monkeypatch.setattr(runs_store, "probe_tool_versions", lambda tools: {"snakemake": "9"})

    db = tmp_path / "runs.sqlite"
    runs_root = tmp_path / "runs"
    run = runs_store.create_run(
        workflow="bacmap", workflow_dir=wf, strain_ids=["S1"], db_path=db, refs_dir=tmp_path / "refs"
    )
    first = runs_store.finalize_run(run.run_id, db, runs_root)
    assert first is not None and first.manifest_sha256
    second = runs_store.finalize_run(run.run_id, db, runs_root)
    assert second is not None
    assert second.manifest_sha256 == first.manifest_sha256
    assert second.finished_at == first.finished_at
    assert runs_store.verify_run_manifest(run.run_id, db, runs_root) is True


# ---------------------------------------------------------------------------
# P1-9: Atomic writes (_save_table, results_layout, runner.deploy)
# ---------------------------------------------------------------------------


def test_atomic_writes_and_redeploy_staging(tmp_path: Path, monkeypatch) -> None:
    # _save_table leaves no temp files
    tsv = tmp_path / "samples.tsv"
    sr._save_table(tsv, ["sample", "species"], [["S1", "SAL"]])
    assert [p.name for p in tmp_path.iterdir()] == ["samples.tsv"]

    # results_layout _gzip_file / _gunzip_file / _link leave no temp files
    art = tmp_path / "work" / "big.txt"
    art.parent.mkdir()
    art.write_text("hello" * 100, encoding="utf-8")
    assert results_layout._gzip_file(art) > 0
    assert [p.name for p in art.parent.iterdir()] == ["big.txt.gz"]
    assert results_layout._gunzip_file(art.parent / "big.txt.gz") is True
    assert [p.name for p in art.parent.iterdir()] == ["big.txt"]

    target_dir = tmp_path / "target"
    target_dir.mkdir()
    link = tmp_path / "alias"
    results_layout._link(link, target_dir)
    assert link.is_symlink()
    assert not any(p.name.endswith(".link-tmp") for p in tmp_path.iterdir())

    # runner.deploy preserves user files without fixed *.keep artifacts
    wf_home = tmp_path / "home"
    monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", wf_home / "workflows")
    monkeypatch.setattr(wf_runner, "BACMAP_HOME", wf_home)
    deployed = wf_runner.deploy()
    (deployed / "config" / "samples.tsv").write_text("sample\tspecies\nS1\tSAL\n", encoding="utf-8")
    (deployed / "config" / "config.local.yaml").write_text("custom: 1\n", encoding="utf-8")
    wf_runner.deploy(force=True)
    assert "S1\tSAL" in (deployed / "config" / "samples.tsv").read_text(encoding="utf-8")
    assert "custom: 1" in (deployed / "config" / "config.local.yaml").read_text(encoding="utf-8")
    assert not any(p.name.endswith(".keep") for p in deployed.parent.iterdir())


# ---------------------------------------------------------------------------
# P1-10: Path confinement on bio_gene_scan & bio_seq_stats
# ---------------------------------------------------------------------------


def test_path_confinement_on_gene_scan_and_seq_stats(tmp_path: Path, monkeypatch) -> None:
    # Sensitive system paths rejected
    r_etc = json.loads(tools_seq.seq_stats({"file": "/etc/passwd"}))
    assert "Access denied" in r_etc["error"]
    r_etc_gs = json.loads(tools_pipeline.gene_scan({"contigs_path": "/etc/passwd"}))
    assert "Access denied" in r_etc_gs["error"]

    # Directory rejected (not a regular file)
    r_dir = json.loads(tools_pipeline.gene_scan({"contigs_path": str(tmp_path)}))
    assert "Contigs not found" in r_dir["error"]

    # Allowed roots confinement + symlink escape rejected
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    secret = outside / "secret.fa"
    secret.write_text(">s\nACGT\n", encoding="utf-8")
    escape = allowed / "escape.fa"
    escape.symlink_to(secret)
    ok_file = allowed / "ok.fa"
    ok_file.write_text(">c1\nACGT\n", encoding="utf-8")

    monkeypatch.setenv("BACMAP_ALLOWED_ROOTS", str(allowed))
    r_escape = json.loads(tools_seq.seq_stats({"file": str(escape)}))
    assert "Access denied" in r_escape["error"]
    r_ok = json.loads(tools_seq.seq_stats({"file": str(ok_file)}))
    assert r_ok["record_count"] == 1

    # Invalid database flag rejected in gene_scan
    r_bad_db = json.loads(
        tools_pipeline.gene_scan({"contigs_path": str(ok_file), "database": "--datadir"})
    )
    assert "invalid database name" in r_bad_db["error"]


# ---------------------------------------------------------------------------
# P1-11: ADR-02 no upward imports from core/pipeline/resources.py or core/verify/nli_reflector.py
# ---------------------------------------------------------------------------


def test_core_modules_have_no_upward_imports() -> None:
    def imported_modules(path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module)
        return mods

    res_imports = imported_modules(SRC / "core" / "pipeline" / "resources.py")
    assert not any(m.startswith("bacmap.tools") for m in res_imports), res_imports

    nli_imports = imported_modules(SRC / "core" / "verify" / "nli_reflector.py")
    assert not any(m.startswith("bacmap.store") for m in nli_imports), nli_imports


def test_nli_reflection_roundtrip_without_store_import(tmp_path: Path) -> None:
    gom_db = tmp_path / "gom.sqlite"
    with GenomeObjectService(gom_db) as gos:
        gos.create(
            GenomeObject(
                object_id="analysis:S1:v1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime.now(UTC),
                created_by="test",
                payload={"analysis_type": "sample_analysis"},
                pipeline_version="1.0.0",
                tool_versions={"gside": "0.2"},
                organism="Salmonella",
                strain_id="S1",
            )
        )
    facts = StrainFacts(
        sample_id="S1",
        species="Salmonella",
        mlst_st="19",
        serotype="",
        amr_genes=(),
        virulence_genes=(),
        plasmids=(),
    )
    res = reflect("该菌株为 E. coli ST999", facts)
    assert record_reflection_event(gom_db, "S1", res, "该菌株为 E. coli ST999") is True
    flag = latest_review_flag(gom_db, "S1")
    assert flag is not None
    assert flag["sample_id"] == "S1"
    assert flag["needs_human_review"] is True


def test_preflight_resources_accepts_catalog_loader_and_isolate_links_closes(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\tspecimen\n"
        "CJE1\tCJE\t\t\t\t/tmp/cje.fna\tCJE1\tunknown\t\t\n",
        encoding="utf-8",
    )
    called = []

    def _loader():
        called.append(True)
        return {}

    core_resources.preflight_resources(
        home,
        ["CJE1"],
        annotation=False,
        config={},
        env={"GSPEC_DATADIR": str(home / "gspec"), "GMLST_CACHE_DIR": str(home / "gmlst")},
        gmlst_catalog_loader=_loader,
    )
    assert called == [True]

    # isolate_links cleanly queries gom.sqlite and runs.sqlite and closes connections
    with GenomeObjectService(home / "gom.sqlite"):
        pass
    counts = sr.isolate_links(home, "CJE1")
    assert counts["libraries"] == 1
    assert counts["gom"] == 0


# ---------------------------------------------------------------------------
# P2-12: Subprocess & resource hygiene
# ---------------------------------------------------------------------------


def test_mpileup_call_kills_upstream_on_non_timeout_error(tmp_path: Path, monkeypatch) -> None:
    import io

    bam = tmp_path / "a.bam"
    bam.write_bytes(b"x")
    (tmp_path / "a.bam.bai").write_bytes(b"")
    ref = tmp_path / "r.fa"
    ref.write_text(">r\nACGT\n", encoding="utf-8")
    (tmp_path / "r.fa.fai").write_text("", encoding="utf-8")
    # Point output at a directory so open(out_path, "wb") raises IsADirectoryError
    out_dir = tmp_path / "outdir"
    out_dir.mkdir()

    class _P1:
        def __init__(self) -> None:
            self.killed = False
            self.waited = False
            self.stdout = io.BytesIO(b"")

        def kill(self) -> None:
            self.killed = True

        def wait(self) -> int:
            self.waited = True
            return -9

    p1 = _P1()
    monkeypatch.setattr(tools_cli, "_which_or_error", lambda c: "/usr/bin/" + c)
    monkeypatch.setattr(tools_cli.subprocess, "Popen", lambda *a, **k: p1)

    res = json.loads(
        tools_cli.variant(
            {
                "operation": "mpileup_call",
                "input": str(bam),
                "reference": str(ref),
                "output": str(out_dir),
            }
        )
    )
    assert "error" in res
    assert p1.killed is True
    assert p1.waited is True


def test_read_mapper_closes_stdout_before_wait(tmp_path: Path, monkeypatch) -> None:
    events: list[str] = []

    class _Stdout:
        def close(self) -> None:
            events.append("close")

    class _AP:
        def __init__(self) -> None:
            self.stdout = _Stdout()

        def __enter__(self) -> _AP:
            return self

        def __exit__(self, *a: Any) -> bool:
            return False

        def kill(self) -> None:
            events.append("kill")

        def wait(self, timeout: int | None = None) -> int:
            events.append("wait")
            return 0

    monkeypatch.setattr(read_mapper, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(read_mapper.subprocess, "Popen", lambda *a, **k: _AP())
    monkeypatch.setattr(
        read_mapper.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", ""),
    )

    read_mapper._run_align_and_sort(["bwa", "mem"], str(tmp_path / "o.bam"), 2, "bwa")
    assert events.index("close") < events.index("wait")


def test_kma_backend_cleans_up_auto_temp_dir(tmp_path: Path) -> None:
    created_dirs: list[Path] = []
    backend = KmaBackend.__new__(KmaBackend)
    backend.threads = 1
    backend._bin = "/fake/kma"

    def fake_run(cmd, **kwargs):
        out_prefix = Path(cmd[cmd.index("-o") + 1])
        created_dirs.append(out_prefix.parent)
        assert out_prefix.parent.is_dir()
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    with (
        patch("bacmap.core.engine.backends.kma.subprocess.run", side_effect=fake_run),
        pytest.raises(RuntimeError, match="KMA failed"),
    ):
        backend.find(tmp_path / "r1.fq", tmp_path / "idx", output_dir=None)

    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()


def test_snp_pipeline_bcftools_step_timeout() -> None:
    with (
        patch(
            "bacmap.workflow.snp_pipeline.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["bcftools"], timeout=5),
        ),
        pytest.raises(RuntimeError, match="timed out"),
    ):
        snp_pipeline._run_bcftools_step(
            "mpileup", ["mpileup"], bcftools="bcftools", env={}, timeout=5
        )


def test_run_analysis_kills_process_group_on_timeout(tmp_path: Path, monkeypatch) -> None:
    import importlib.util

    scripts_dir = SRC / "tools" / "_scripts"
    monkeypatch.syspath_prepend(str(scripts_dir))
    spec = importlib.util.spec_from_file_location(
        "test_run_analysis_pg", scripts_dir / "run_analysis.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    killed: list[tuple[int, int]] = []
    seen_session: list[bool] = []

    class _FakeProc:
        pid = 424242

        def wait(self, timeout=None):
            if timeout == 1:
                raise subprocess.TimeoutExpired(cmd=["snakemake"], timeout=1)
            return -9

        def poll(self):
            return -9

    def fake_popen(cmd, **kwargs):
        seen_session.append(bool(kwargs.get("start_new_session")))
        return _FakeProc()

    monkeypatch.setattr(mod, "WORKFLOW_DIR", tmp_path)
    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(mod.os, "killpg", lambda pid, sig: killed.append((pid, int(sig))))

    ok = mod.run_snakemake(["target"], cores=1, timeout=1)
    assert ok is False
    assert seen_session == [True]
    assert any(pid == 424242 for pid, _ in killed)


# ---------------------------------------------------------------------------
# P2-13: baseline.build_candidate skips corrupt summary JSON as malformed_summary
# ---------------------------------------------------------------------------


def test_build_candidate_skips_corrupt_summary_json(tmp_path: Path) -> None:
    home = tmp_path / "home"
    bad_dir = home / "results" / "BAD1" / "report"
    bad_dir.mkdir(parents=True)
    (bad_dir / "BAD1_summary.json").write_text("{corrupt json", encoding="utf-8")

    cand = baseline_store.build_candidate(home)
    assert any(
        e["strain_id"] == "BAD1" and e["reason"] == "malformed_summary"
        for e in cand["excluded"]
    )


# ---------------------------------------------------------------------------
# P2-14: _find_orfs codon alignment + protein translation & _seq_kmer_count edge cases
# ---------------------------------------------------------------------------


def test_find_orfs_codon_aligned_and_translated() -> None:
    # ATG AAA AAA TAA at offset 6 (frame 0 only!): 4 codons, protein = "MKK"
    seq = "GGATCC" + "ATGAAAAAATAA" + "GAATTC"
    orfs = tools_seq._find_orfs(seq, min_codons=4)
    plus_orfs = [o for o in orfs if o["strand"] == "+"]
    assert len(plus_orfs) == 1
    orf = plus_orfs[0]
    assert orf["frame"] == 0
    assert orf["start"] == 6
    assert orf["end"] == 18
    assert orf["length_codons"] == 4
    assert orf["length"] == 12
    assert orf["dna"] == "ATGAAAAAATAA"
    assert orf["protein"] == "MKK"


def test_kmer_count_handles_short_sequence_and_exact_frequency(tmp_path: Path) -> None:
    short = json.loads(tools_seq.seq_ops({"operation": "kmer_count", "sequence": "AC", "k": 5}))
    assert short["unique_kmers"] == 0
    assert short["top"] == []

    res = json.loads(tools_seq.seq_ops({"operation": "kmer_count", "sequence": "AAAA", "k": 2}))
    # 3 windows of "AA" in "AAAA" -> frequency = 3 / 3 = 1.0 (not 3 / 4 = 0.75)
    assert res["top"][0]["count"] == 3
    assert res["top"][0]["frequency"] == 1.0


# ---------------------------------------------------------------------------
# P2-15: Chunked SQL IN (...) queries handle >1200 IDs without SQLite limit errors
# ---------------------------------------------------------------------------


def test_chunked_in_queries_handle_over_1200_ids(tmp_path: Path) -> None:
    gom_db = tmp_path / "gom.sqlite"
    with StrainGenotypeIndex(gom_db) as idx:
        idx.upsert(
            strain_id="S-0001",
            specimen_id="SP-0001",
            isolate_id="ISO-0001",
            organism="Salmonella",
            amr_genes=[{"gene": "blaCTX-M-15", "database": "card"}],
        )
        many_sp = [f"SP-{i:04d}" for i in range(1200)]
        sp_summary = idx.specimen_summary(many_sp)
        assert sp_summary["SP-0001"]["n_results"] == 1

        many_iso = [f"ISO-{i:04d}" for i in range(1200)]
        iso_summary = idx.isolate_summary(many_iso)
        assert iso_summary["ISO-0001"]["n_results"] == 1

        many_strains = [f"S-{i:04d}" for i in range(1200)]
        genes = idx._genes_by_strains(many_strains)
        assert genes["S-0001"] == ["blaCTX-M-15"]

    data_db = tmp_path / "data" / "bacmap.sqlite"
    with LabResultService(data_db) as labs:
        labs.add("ISO-0001", "ast", "CIP", "R")
        found = labs.search(strain_ids=[f"ISO-{i:04d}" for i in range(1200)], limit=10)
        assert len(found) == 1
        assert found[0].strain_id == "ISO-0001"


# ---------------------------------------------------------------------------
# P2-16: TOML parse failure logs warning instead of silent swallow
# ---------------------------------------------------------------------------


def test_config_load_logs_warning_on_toml_decode_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad = tmp_path / "config.toml"
    bad.write_text("invalid = [unclosed\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="bacmap.config"):
        loaded = bacmap_config.load_config(bad)
    assert loaded == {}
    assert any("Failed to parse TOML config" in rec.message for rec in caplog.records)
