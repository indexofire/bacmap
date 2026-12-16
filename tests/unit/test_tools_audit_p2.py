"""Regression tests for remaining P1/P2 findings in tools/registry audit."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bacmap import tools
from bacmap.store import runs
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    ObjectType,
)
from bacmap.tools import cli as tools_cli
from bacmap.tools import pipeline as tools_pipeline
from bacmap.tools import services as tools_services
from bacmap.tools import tool_catalog


def _parse(raw: str) -> dict:
    return json.loads(raw)


# ---------------------------------------------------------------------------
# P1: bio_compare_runs must not call missing summaries IDENTICAL
# ---------------------------------------------------------------------------


def _workflow_dir(tmp_path: Path) -> Path:
    wf = tmp_path / "wf"
    (wf / "config").mkdir(parents=True)
    (wf / "config" / "config.yaml").write_text("threads: 8\niqtree_seed: 42\n")
    return wf


def test_compare_runs_missing_summaries_not_identical(tmp_path: Path, monkeypatch):
    db = tmp_path / "runs.sqlite"
    wf = _workflow_dir(tmp_path)
    monkeypatch.setattr(runs, "probe_tool_versions", lambda tools: {"snakemake": "9"})
    a = runs.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["SAM-1"],
        db_path=db,
        task_id="t",
    )
    b = runs.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=["SAM-1"],
        db_path=db,
        task_id="t",
    )
    monkeypatch.setattr(tools_services, "_RUNS_DB", db)
    monkeypatch.setattr(tools_services, "_GOM_DB", tmp_path / "missing-gom.sqlite")

    out = _parse(
        tools_services.compare_runs(
            {"sample_id": "SAM-1", "run_a": a.run_id, "run_b": b.run_id}
        )
    )
    assert out["verdict"] == "RESULTS_MISSING"
    assert out["summary_a_found"] is False
    assert out["summary_b_found"] is False


# ---------------------------------------------------------------------------
# P1: failed script re-runs must surface errors despite stale artifacts
# ---------------------------------------------------------------------------


def test_analyze_pathogen_failed_rerun_does_not_return_stale_summary(
    tmp_path: Path, monkeypatch
):
    results = tmp_path / "results"
    report = results / "S1" / "report"
    report.mkdir(parents=True)
    (report / "S1_summary.json").write_text('{"steps": {"species": {"verdict": "OLD"}}}')
    monkeypatch.setattr(tools_pipeline, "_RESULTS_DIR", results)
    monkeypatch.setattr(
        tools_pipeline,
        "_run_project_script",
        lambda *a, **k: json.dumps({"error": "boom", "stderr": "trace"}),
    )
    out = _parse(tools_pipeline.analyze_pathogen({"sample_id": "S1"}))
    assert out["error"] == "Pipeline failed"
    assert "boom" in out["detail"]
    assert "steps" not in out


def test_generate_report_failed_rerun_does_not_return_stale_report(
    tmp_path: Path, monkeypatch
):
    results = tmp_path / "results"
    report = results / "S1" / "report"
    report.mkdir(parents=True)
    (report / "S1_report.html").write_text("<html>old</html>")
    monkeypatch.setattr(tools_pipeline, "_RESULTS_DIR", results)
    monkeypatch.setattr(
        tools_pipeline,
        "_run_project_script",
        lambda *a, **k: json.dumps({"error": "boom", "stderr": "trace"}),
    )
    out = _parse(tools_pipeline.generate_report({"sample_id": "S1"}))
    assert out["error"] == "Report generation failed"
    assert "boom" in out["detail"]
    assert "report_path" not in out


# ---------------------------------------------------------------------------
# P1: motif_search rejects regex metacharacters / unknown alphabet
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("motif", ["A+", "(A+)+", "AC[GT]", "A.C", "A1"])
def test_motif_search_rejects_non_iupac_characters(motif: str):
    out = _parse(
        tools.seq_ops(
            {"operation": "motif_search", "sequence": "ACGTACGT", "motif": motif}
        )
    )
    assert "error" in out
    assert "Invalid IUPAC" in out["error"]


# ---------------------------------------------------------------------------
# P1: bio_tool_selection_options path/input hardening
# ---------------------------------------------------------------------------


def test_tool_selection_options_rejects_out_of_root_path(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(tool_catalog._config, "BACMAP_HOME", tmp_path / "home")
    secret = tmp_path / "outside" / "tool_selection.yaml"
    secret.parent.mkdir(parents=True)
    secret.write_text("schema: bacmap.tool_selection/1\nmeta:\n  note: secret\n")
    raw = tool_catalog.tool_selection_options({"selection_path": str(secret)})
    out = _parse(raw)
    assert "error" in out
    assert "restricted" in out["error"]


def test_tool_selection_options_drops_home_and_parses_bool_strictly(monkeypatch):
    captured: dict = {}

    def fake_options_payload(**kwargs):
        captured.update(kwargs)
        return {"schema": "bacmap.tool_selection_options/1"}

    monkeypatch.setattr(tool_catalog, "options_payload", fake_options_payload)
    raw = tool_catalog.tool_selection_options(
        {
            "tool": "gmlst",
            "species": "VPA",
            "home": "/tmp/untrusted-home",
            "include_remote_schemes": "false",
        }
    )
    out = _parse(raw)
    assert out["schema"] == "bacmap.tool_selection_options/1"
    assert captured["include_remote_schemes"] is False
    assert captured["tool"] == "gmlst"
    assert "home" not in captured


def test_tool_selection_options_rejects_non_bool_flag():
    out = _parse(
        tool_catalog.tool_selection_options({"include_remote_schemes": "not-a-bool"})
    )
    assert "error" in out


# ---------------------------------------------------------------------------
# P2: local BLAST DB suffix, resolved binaries, temp query cleanup
# ---------------------------------------------------------------------------


def test_blast_local_nucl_uses_existing_db_and_resolved_binary(
    tmp_path: Path, monkeypatch
):
    subj = tmp_path / "subj.fa"
    subj.write_text(">s\nACGT\n")
    (tmp_path / "subj.fa.blastdb.nhr").write_text("")
    calls: list[list[str]] = []
    monkeypatch.setattr(tools_cli, "_which_or_error", lambda cmd: f"/opt/bin/{cmd}")

    def fake_run(cmd, timeout=3600):
        calls.append(cmd)
        if Path(str(cmd[0])).name == "makeblastdb":
            raise AssertionError("existing nucleotide DB must not be rebuilt")
        return {"returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(tools_cli, "_run_cmd", fake_run)
    out = _parse(
        tools.blast(
            {
                "query": "ACGT",
                "mode": "local",
                "database": str(subj),
                "program": "blastn",
            }
        )
    )
    assert "error" not in out
    assert len(calls) == 1
    assert calls[0][0] == "/opt/bin/blastn"


def test_blast_local_prot_uses_existing_db_suffix(tmp_path: Path, monkeypatch):
    subj = tmp_path / "subj.fa"
    subj.write_text(">s\nMKT\n")
    (tmp_path / "subj.fa.blastdb.psq").write_text("")
    calls: list[list[str]] = []
    monkeypatch.setattr(tools_cli, "_which_or_error", lambda cmd: f"/opt/bin/{cmd}")

    def fake_run(cmd, timeout=3600):
        calls.append(cmd)
        if Path(str(cmd[0])).name == "makeblastdb":
            raise AssertionError("existing protein DB must not be rebuilt")
        return {"returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(tools_cli, "_run_cmd", fake_run)
    out = _parse(
        tools.blast(
            {
                "query": "MKT",
                "mode": "local",
                "database": str(subj),
                "program": "blastp",
            }
        )
    )
    assert "error" not in out
    assert calls[0][0] == "/opt/bin/blastp"


def test_blast_local_makeblastdb_uses_resolved_path_and_cleans_temp_query(
    tmp_path: Path, monkeypatch
):
    subj = tmp_path / "subj.fa"
    subj.write_text(">s\nACGT\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(tools_cli, "_which_or_error", lambda cmd: f"/opt/bin/{cmd}")

    def fake_run(cmd, timeout=3600):
        calls.append(cmd)
        if Path(str(cmd[0])).name == "makeblastdb":
            return {"returncode": 0, "stdout": "", "stderr": ""}
        return {"returncode": 1, "stdout": "", "stderr": "blastn error"}

    monkeypatch.setattr(tools_cli, "_run_cmd", fake_run)
    out = _parse(
        tools.blast(
            {
                "query": "ACGT",
                "mode": "local",
                "database": str(subj),
                "program": "blastn",
            }
        )
    )
    assert "blastn failed" in out["error"]
    assert calls[0][0] == "/opt/bin/makeblastdb"
    query_path = calls[1][calls[1].index("-query") + 1]
    assert not Path(query_path).exists()


# ---------------------------------------------------------------------------
# P2: fastq_qc resolves adapter/report paths and checks all files
# ---------------------------------------------------------------------------


_FASTQ = (
    "@r1\nACGTACGTACGT\n+\nIIIIIIIIIIII\n"
    "@r2\nACGTACGTACGT\n+\nIIIIIIIIIIII\n"
)
_ADAPTER = ">adapter1\nACGTACGTACGT\n"


def test_fastq_qc_resolves_tilde_paths_for_adapters_and_report(
    tmp_path: Path, monkeypatch
):
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    (fake_home / "r.fastq").write_text(_FASTQ)
    (fake_home / "adapters.fa").write_text(_ADAPTER)
    monkeypatch.setenv("HOME", str(fake_home))
    out = _parse(
        tools.fastq_qc(
            {
                "files": ["~/r.fastq"],
                "adapter_file": "~/adapters.fa",
                "report_file": "~/report.md",
            }
        )
    )
    assert "error" not in out
    assert out["adapter_contamination"]["total_checked"] == 2
    assert (fake_home / "report.md").is_file()


def test_fastq_qc_adapter_check_covers_all_resolved_files(tmp_path: Path):
    valid = tmp_path / "r.fastq"
    valid.write_text(_FASTQ)
    adapters = tmp_path / "adapters.fa"
    adapters.write_text(_ADAPTER)
    missing = tmp_path / "missing.fastq"
    out = _parse(
        tools.fastq_qc(
            {
                "files": [str(missing), str(valid)],
                "adapter_file": str(adapters),
            }
        )
    )
    assert "error" not in out
    assert "adapter_error" not in out
    assert out["adapter_contamination"]["total_checked"] == 2


# ---------------------------------------------------------------------------
# P2: review_flags uses SQL limit/filter (no N+1 list_events scan)
# ---------------------------------------------------------------------------


def test_review_flags_limit_newest_first_without_per_object_scans(
    tmp_path: Path, monkeypatch
):
    db = tmp_path / "gom.sqlite"
    with GenomeObjectService(db) as gos:
        gos.create(
            GenomeObject(
                object_id="obj-1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                created_by="test",
                payload={"analysis_type": "sample_analysis"},
                pipeline_version="p",
                tool_versions={"workflow": "test"},
                strain_id="S1",
            )
        )
    with sqlite3.connect(db) as conn:
        for i in range(5):
            conn.execute(
                "INSERT INTO events "
                "(event_id, object_id, event_type, event_payload, timestamp) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    f"e{i}",
                    "obj-1",
                    "nli_reflected",
                    json.dumps({"sample_id": "S1", "seq": i}),
                    f"2026-01-0{i + 1}T00:00:00",
                ),
            )
        conn.execute(
            "INSERT INTO events "
            "(event_id, object_id, event_type, event_payload, timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            ("e-other", "obj-1", "uploaded", "{}", "2026-02-01T00:00:00"),
        )
    monkeypatch.setattr(tools_services, "_GOM_DB", db)
    monkeypatch.setattr(
        GenomeObjectService,
        "list_by_type",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must use SQL filter")),
    )
    monkeypatch.setattr(
        GenomeObjectService,
        "list_events",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no N+1 list_events")),
    )

    out = _parse(tools_services.review_flags({"limit": 2}))
    assert out["total"] == 5
    assert [e["seq"] for e in out["events"]] == [4, 3]


# ---------------------------------------------------------------------------
# P2: targeted GOM tool lookups avoid full list_by_type Python filtering
# ---------------------------------------------------------------------------


def test_snp_tree_and_cgmlst_lookup_use_sql_filters(tmp_path: Path, monkeypatch):
    db = tmp_path / "gom.sqlite"
    with GenomeObjectService(db) as gos:
        gos.create(
            GenomeObject(
                object_id="snp-1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                created_by="test",
                payload={
                    "analysis_type": "snp_phylogeny",
                    "tree_newick": "(A,B);",
                    "n_snp_sites": 12,
                    "samples": ["A", "B"],
                },
                pipeline_version="p",
                tool_versions={"workflow": "test"},
                strain_id="cohort:x-snp",
            )
        )
        gos.create(
            GenomeObject(
                object_id="cg-1",
                object_type=ObjectType.ANALYSIS,
                version=1,
                schema_version="1.0.0",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                created_by="test",
                payload={
                    "analysis_type": "cgmlst_profile",
                    "sample_id": "SAM-1",
                    "scheme": "senterica_2",
                    "n_loci": 2,
                    "n_total": 2,
                    "st_raw": "-",
                    "alleles": {"L1": 1, "L2": 2},
                    "n_called": 2,
                    "missing_loci": [],
                    "novel_loci": [],
                    "ambiguous_loci": [],
                },
                pipeline_version="p",
                tool_versions={"workflow": "test"},
                strain_id="SAM-1",
            )
        )
    monkeypatch.setattr(tools_services, "_GOM_DB", db)
    monkeypatch.setattr(
        GenomeObjectService,
        "list_by_type",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must use SQL filter")),
    )

    snp = _parse(tools_services.snp_tree({}))
    assert snp["source"] == "gom"
    assert snp["n_snp_sites"] == 12
    profile = tools_services._load_cgmlst_profile_payload("SAM-1")
    assert profile is not None
    assert profile["_from_gom"] is True
    assert profile["scheme"] == "senterica_2"


# ---------------------------------------------------------------------------
# P2: unreachable write tools removed; stray decorator/docstring fixed
# ---------------------------------------------------------------------------


def test_dead_write_tools_removed_from_registry():
    from bacmap.tools import registry

    names = {spec.name for spec in registry.list_specs()}
    assert "bio_add_metadata" not in names
    assert "bio_add_lab_result" not in names
    assert "bio_add_metadata" not in registry._META
    assert "bio_add_lab_result" not in registry._META


def test_diagnose_failure_single_wrapper_and_pipeline_docstring():
    doc = tools_pipeline.__doc__ or ""
    assert "bio_validate_taxonomy" not in doc
    assert "bio_annotate" not in doc
    wrapped = getattr(tools_pipeline.diagnose_failure, "__wrapped__", None)
    assert wrapped is not None
    assert not hasattr(wrapped, "__wrapped__")
