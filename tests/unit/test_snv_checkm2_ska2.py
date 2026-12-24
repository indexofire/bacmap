"""CheckM2 + gside 双门控与 SKA2 增量 SNV 溯源预警回归测试。"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.core.analysis.snv_gate import (
    SnvGateConfig,
    compute_snp_addresses,
    evaluate_snv_gate,
    extract_checkm2_metrics,
    parse_ska_distance_tsv,
    species_alert_threshold,
)
from bacmap.core.summary_schema import SummaryView
from bacmap.interfaces.cli.db_inventory import schema_targets
from bacmap.interfaces.web.app import create_app
from bacmap.store.snv_index import SnvIndexStore
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.events import EventLog, EventType
from bacmap.tools.spec import DataClass
from bacmap.workflow.config_validation import validate_workflow_config
from bacmap.workflow.scripts import run_checkm2_qc, run_ska2_build
from bacmap.workflow.snv_surveillance import find_ska_binary, ingest_sample_snv

_COLLECT_SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "bacmap"
    / "workflow"
    / "scripts"
    / "collect_summary.py"
)


def _run_collect_summary(
    sample: str,
    out_json: Path,
    *,
    species_json: Path,
    checkm2_json: Path,
    snv_json: Path,
    missing: Path,
) -> dict[str, Any]:
    out_json.parent.mkdir(parents=True, exist_ok=True)
    gspec_empty = out_json.parent / f".{sample}.gspec_empty.json"
    gspec_empty.write_text(json.dumps({"status": "empty", "databases": {}}), encoding="utf-8")
    attrs = {
        "qc_json": str(missing),
        "assembly_stats": str(missing),
        "quast": str(missing),
        "mlst": str(missing),
        "sistr": str(missing),
        "contig_stats": str(missing),
        "vfdb": str(missing),
        "card": str(missing),
        "amrfinderplus": str(missing),
        "plasmidfinder": str(missing),
        "pathotype": str(missing),
        "gspec_typing": str(gspec_empty),
        "annotation": str(missing),
        "species_id": str(species_json),
        "checkm2": str(checkm2_json),
        "snv": str(snv_json),
    }
    snakemake = SimpleNamespace(
        wildcards=SimpleNamespace(sample=sample),
        input=SimpleNamespace(**attrs),
        output=SimpleNamespace(summary=str(out_json)),
    )
    src = _COLLECT_SCRIPT.read_text(encoding="utf-8")
    exec(  # noqa: S102 — 按 Snakemake script 契约执行真实脚本
        compile(src, str(_COLLECT_SCRIPT), "exec"),
        {"snakemake": snakemake, "__name__": "collect_summary"},
    )
    return json.loads(out_json.read_text(encoding="utf-8"))


def _make_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestSnvDualGate:
    def test_defaults_enforce_completeness_90_and_contamination_10(self) -> None:
        cfg = SnvGateConfig()
        assert cfg.checkm2_min_completeness == 90.0
        assert cfg.checkm2_max_contamination == 10.0
        assert cfg.kmer_size == 31

        # Exact boundary passes when gside species is resolved.
        ok = evaluate_snv_gate(
            {"species": "Salmonella enterica", "confidence": "high"},
            {"status": "ok", "completeness": 90.0, "contamination": 10.0},
            cfg,
        )
        assert ok.passed is True
        assert ok.status == "passed"
        assert ok.species_code == "SEN"
        assert ok.reasons == []

        # Below completeness threshold fails gate.
        low_comp = evaluate_snv_gate(
            {"species": "Salmonella enterica", "confidence": "high"},
            {"status": "ok", "completeness": 89.9, "contamination": 1.2},
            cfg,
        )
        assert low_comp.passed is False
        assert low_comp.status == "skipped_gate"
        assert any("checkm2_completeness_low" in r for r in low_comp.reasons)

        # Above contamination threshold (mixed/multi-clonal assembly) fails gate.
        high_cont = evaluate_snv_gate(
            {"species": "Salmonella enterica", "confidence": "high"},
            {"status": "ok", "completeness": 99.1, "contamination": 10.1},
            cfg,
        )
        assert high_cont.passed is False
        assert high_cont.status == "skipped_gate"
        assert any("checkm2_contamination_high" in r for r in high_cont.reasons)

    def test_custom_config_thresholds_and_gside_rejection(self) -> None:
        cfg = SnvGateConfig.from_workflow_config(
            {
                "snv": {
                    "checkm2_min_completeness": 95.0,
                    "checkm2_max_contamination": 2.0,
                    "alert_thresholds": {"SEN": 3},
                }
            }
        )
        assert species_alert_threshold("SEN", cfg) == 3
        assert species_alert_threshold("KPN", cfg) == 15

        # Fails stricter config even though 92% / 4% would pass default 90% / 10%.
        strict_fail = evaluate_snv_gate(
            {"species": "Escherichia coli", "confidence": "high"},
            {"status": "ok", "completeness": 92.0, "contamination": 4.0},
            cfg,
        )
        assert strict_fail.passed is False
        assert len(strict_fail.reasons) == 2

        # Unresolved gside species blocks SKA2 even when CheckM2 is perfect.
        gside_fail = evaluate_snv_gate(
            {"species": "Unknown", "confidence": "none"},
            {"status": "ok", "completeness": 99.8, "contamination": 0.1},
        )
        assert gside_fail.passed is False
        assert gside_fail.status == "skipped_gate"
        assert any("gside_unresolved" in r for r in gside_fail.reasons)

        # Ambiguous verdict in gside_raw also blocks SKA2.
        ambig = evaluate_snv_gate(
            {
                "species": "Escherichia coli",
                "gside_raw": {"verdict": {"status": "ambiguous"}},
            },
            {"status": "ok", "completeness": 99.0, "contamination": 0.5},
        )
        assert ambig.passed is False
        assert any("gside_verdict_rejected" in r for r in ambig.reasons)

    def test_extract_checkm2_handles_taxonomy_validation_and_summary_view(self) -> None:
        validation = {
            "checkm2": {
                "completeness": 97.4,
                "contamination": 1.8,
                "genome_size": 4800000,
            },
            "gtdbtk": {"species": "Salmonella enterica"},
        }
        metrics = extract_checkm2_metrics(validation, source="taxonomy_validation")
        assert metrics is not None
        assert metrics.source == "taxonomy_validation"
        assert metrics.completeness == 97.4
        assert metrics.contamination == 1.8

        view = SummaryView.from_payload(
            {
                "sample_id": "S1",
                "steps": {
                    "species": {"species": "Salmonella enterica"},
                    "checkm2": {"status": "ok", "completeness": 97.4, "contamination": 1.8},
                    "snv": {"status": "ok", "species_code": "SEN", "profile_key": "ska2:0.3.7:k31:fasta"},
                },
            }
        )
        assert view.checkm2 is not None and view.checkm2["completeness"] == 97.4
        assert view.snv is not None and view.snv["status"] == "ok"


class TestConfigValidationSnv:
    def test_valid_and_invalid_snv_config(self) -> None:
        validate_workflow_config(
            {
                "snv": {
                    "enabled": True,
                    "kmer_size": 31,
                    "threads": 4,
                    "checkm2_min_completeness": 90.0,
                    "checkm2_max_contamination": 10.0,
                    "min_shared_fraction": 0.8,
                    "alert_snp_threshold": 10,
                    "alert_thresholds": {"SEN": 5, "KPN": 15},
                }
            }
        )
        with pytest.raises(ValueError, match=r"snv\.kmer_size"):
            validate_workflow_config({"snv": {"kmer_size": 30}})
        with pytest.raises(ValueError, match=r"snv\.checkm2_max_contamination"):
            validate_workflow_config({"snv": {"checkm2_max_contamination": 120}})


class TestCheckM2AndSka2Scripts:
    def test_checkm2_qc_reuses_taxonomy_validation_without_running_checkm2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contigs = tmp_path / "S1.fasta"
        contigs.write_text(">c1\nACGTACGT\n", encoding="utf-8")
        validation = tmp_path / "validation.json"
        validation.write_text(
            json.dumps({"checkm2": {"completeness": 96.5, "contamination": 2.3}}),
            encoding="utf-8",
        )
        out = tmp_path / "checkm2.json"

        def fail_if_called(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("checkm2 subprocess must not run when validation.json is reused")

        monkeypatch.setattr(run_checkm2_qc.subprocess, "run", fail_if_called)
        rc = run_checkm2_qc.run(contigs, out, validation_json=validation)
        assert rc == 0
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["status"] == "ok"
        assert payload["source"] == "taxonomy_validation"
        assert payload["completeness"] == 96.5
        assert payload["contamination"] == 2.3

    def test_checkm2_qc_gracefully_skips_when_tool_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contigs = tmp_path / "S1.fasta"
        contigs.write_text(">c1\nACGTACGT\n", encoding="utf-8")
        out = tmp_path / "checkm2.json"
        monkeypatch.setattr(run_checkm2_qc, "_checkm2_binary", lambda _env: None)
        rc = run_checkm2_qc.run(contigs, out)
        assert rc == 0
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["status"] == "skipped_tool"

    def test_ska2_build_never_runs_ska_when_checkm2_or_gside_gate_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contigs = tmp_path / "S1.fasta"
        contigs.write_text(">c1\nACGTACGT\n", encoding="utf-8")
        species = tmp_path / "species_id.json"
        species.write_text(
            json.dumps({"species": "Salmonella enterica", "confidence": "high"}),
            encoding="utf-8",
        )
        checkm2 = tmp_path / "checkm2.json"
        checkm2.write_text(
            json.dumps({"status": "ok", "completeness": 98.0, "contamination": 14.5}),
            encoding="utf-8",
        )
        out_status = tmp_path / "snv" / "ska_status.json"
        out_skf = tmp_path / "snv" / "S1.skf"

        called = False

        def boom(*_a: Any, **_kw: Any) -> Any:
            nonlocal called
            called = True
            raise AssertionError("ska must not be invoked when CheckM2 gate fails")

        monkeypatch.setattr(run_ska2_build.subprocess, "run", boom)
        rc = run_ska2_build.run(
            sample="S1",
            contigs=contigs,
            species_json=species,
            checkm2_json=checkm2,
            out_status=out_status,
            out_skf=out_skf,
        )
        assert rc == 0
        assert called is False
        assert not out_skf.exists()
        status = json.loads(out_status.read_text(encoding="utf-8"))
        assert status["status"] == "skipped_gate"
        assert status["gate_passed"] is False
        assert any("checkm2_contamination_high" in r for r in status["reasons"])

    def test_ska2_build_runs_only_when_both_gates_pass_and_degrades_when_ska_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contigs = tmp_path / "S1.fasta"
        contigs.write_text(">c1\nACGTACGT\n", encoding="utf-8")
        species = tmp_path / "species_id.json"
        species.write_text(
            json.dumps({"species": "Salmonella enterica", "confidence": "high"}),
            encoding="utf-8",
        )
        checkm2 = tmp_path / "checkm2.json"
        checkm2.write_text(
            json.dumps({"status": "ok", "completeness": 96.0, "contamination": 3.5}),
            encoding="utf-8",
        )
        out_status = tmp_path / "snv" / "ska_status.json"
        out_skf = tmp_path / "snv" / "S1.skf"

        # 1) When ska binary is absent, gracefully records gate_passed=True + skipped_tool.
        monkeypatch.setattr(run_ska2_build, "find_ska_binary", lambda: None)
        assert (
            run_ska2_build.run(
                sample="S1",
                contigs=contigs,
                species_json=species,
                checkm2_json=checkm2,
                out_status=out_status,
                out_skf=out_skf,
            )
            == 0
        )
        skipped = json.loads(out_status.read_text(encoding="utf-8"))
        assert skipped["gate_passed"] is True
        assert skipped["status"] == "skipped_tool"
        assert not out_skf.exists()

        # 2) When ska binary is installed, builds .skf and writes profile_key + sha256.
        fake_ska = _make_executable(
            tmp_path / "ska",
            """#!/usr/bin/env python3
import sys
from pathlib import Path
if "--version" in sys.argv:
    print("ska 0.3.7")
    sys.exit(0)
if sys.argv[1] == "build":
    out = sys.argv[sys.argv.index("-o") + 1]
    Path(out + ".skf").write_bytes(b"SKF-DEMO-DATA")
    sys.exit(0)
sys.exit(1)
""",
        )
        monkeypatch.setattr(run_ska2_build, "find_ska_binary", lambda: str(fake_ska))
        assert (
            run_ska2_build.run(
                sample="S1",
                contigs=contigs,
                species_json=species,
                checkm2_json=checkm2,
                out_status=out_status,
                out_skf=out_skf,
            )
            == 0
        )
        ok = json.loads(out_status.read_text(encoding="utf-8"))
        assert ok["status"] == "ok"
        assert ok["gate_passed"] is True
        assert ok["profile_key"] == "ska2:0.3.7:k31:fasta"
        assert ok["skf_sha256"]
        assert out_skf.is_file()


class TestSnvIndexIncrementalSurveillanceAndApi:
    def test_parse_ska_distance_and_compute_snp_addresses(self) -> None:
        tsv = (
            "Sample1\tSample2\tDistance\tMismatches\n"
            "S1\tS2\t3\t0.02\n"
            "S1\tS3\t42\t0.05\n"
            "S2\tS3\t44\t0.05\n"
        )
        pairs = parse_ska_distance_tsv(tsv)
        assert len(pairs) == 3
        assert pairs[0]["snps"] == 3
        assert pairs[0]["shared_fraction"] == pytest.approx(0.98)

        addrs = compute_snp_addresses(pairs, ["S1", "S2", "S3"])
        # S1 & S2 differ by 3 SNPs → same cluster down to t5, diverge at t0.
        assert addrs["S1"].split(".")[:-1] == addrs["S2"].split(".")[:-1]
        assert addrs["S1"].split(".")[-1] != addrs["S2"].split(".")[-1]
        # S3 differs by 42 SNPs → same at t50, diverges at t25.
        assert addrs["S1"].split(".")[:3] == addrs["S3"].split(".")[:3]
        assert addrs["S1"].split(".")[3] != addrs["S3"].split(".")[3]

    def test_incremental_ingest_profile_isolation_alerts_and_web_api(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        skf_dir = tmp_path / "skfs"
        skf_dir.mkdir()
        s1_skf = skf_dir / "S1.skf"
        s2_skf = skf_dir / "S2.skf"
        s3_skf = skf_dir / "S3_old_profile.skf"
        s1_skf.write_bytes(b"SKF-S1")
        s2_skf.write_bytes(b"SKF-S2")
        s3_skf.write_bytes(b"SKF-S3")

        fake_ska = _make_executable(
            tmp_path / "ska",
            """#!/usr/bin/env python3
import sys
from pathlib import Path
cmd = sys.argv[1]
if cmd == "merge":
    out = sys.argv[sys.argv.index("-o") + 1]
    Path(out).write_bytes(b"MERGED")
    sys.exit(0)
if cmd == "distance":
    print("Sample1\\tSample2\\tDistance\\tMismatches")
    print("S2\\tS1\\t3\\t0.01")
    sys.exit(0)
sys.exit(1)
""",
        )

        # Pre-seed an incompatible profile_key (k21) to prove strict profile isolation.
        store = SnvIndexStore(home / "data" / "snv.sqlite")
        store.upsert_profile(
            sample_id="S3_OLD",
            species_code="SEN",
            species_name="Salmonella enterica",
            skf_path=str(s3_skf),
            profile_key="ska2:0.3.7:k21:fasta",
            gate_status="ok",
        )

        # Sample 1 ingested first (no peers with k31 yet).
        res1 = ingest_sample_snv(
            home,
            sample_id="S1",
            run_id="run-1",
            summary_payload={
                "steps": {
                    "mlst": {"st": "11"},
                    "snv": {
                        "status": "ok",
                        "species_code": "SEN",
                        "species_name": "Salmonella enterica",
                        "skf_path": str(s1_skf),
                        "skf_sha256": "aaa",
                        "profile_key": "ska2:0.3.7:k31:fasta",
                        "checkm2": {
                            "completeness": 98.2,
                            "contamination": 0.4,
                            "source": "checkm2_qc",
                        },
                    },
                }
            },
            ska_bin=str(fake_ska),
        )
        assert res1["indexed"] is True
        assert res1["alerts"] == []
        assert res1["snp_address"] == "1.1.1.1.1.1.1"

        # Sample 2 ingested -> compares against S1 (3 SNPs <= SEN threshold 5) -> alert!
        res2 = ingest_sample_snv(
            home,
            sample_id="S2",
            run_id="run-2",
            summary_payload={
                "steps": {
                    "mlst": {"st": "11"},
                    "snv": {
                        "status": "ok",
                        "species_code": "SEN",
                        "species_name": "Salmonella enterica",
                        "skf_path": str(s2_skf),
                        "skf_sha256": "bbb",
                        "profile_key": "ska2:0.3.7:k31:fasta",
                        "checkm2": {
                            "completeness": 95.0,
                            "contamination": 2.1,
                            "source": "checkm2_qc",
                        },
                    },
                }
            },
            ska_bin=str(fake_ska),
        )
        assert res2["compared"] == 1
        assert len(res2["alerts"]) == 1
        alert = res2["alerts"][0]
        assert alert["sample_id"] == "S2"
        assert alert["neighbor_id"] == "S1"
        assert alert["snps"] == 3
        assert alert["threshold"] == 5

        # S3_OLD (different k-mer profile) was never mixed into S2's neighbors.
        neighbors = store.neighbors_of("S2")
        assert [n["neighbor_id"] for n in neighbors] == ["S1"]

        # Verify db_inventory includes snv.sqlite and EventType.SNV_ALERT exists.
        assert any(p.name == "snv.sqlite" for p, _ in schema_targets(home))
        assert EventType.SNV_ALERT.value == "snv.alert"

        # Verify read-only Web API endpoints return alerts & neighbors.
        from bacmap.tasks.engine import task_engine

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
            alerts_resp = client.get("/api/v1/snv/alerts?species=SEN")
            assert alerts_resp.status_code == 200
            assert alerts_resp.json()["total"] == 1
            assert alerts_resp.json()["items"][0]["neighbor_id"] == "S1"

            nb_resp = client.get("/api/v1/snv/neighbors/S2")
            assert nb_resp.status_code == 200
            body = nb_resp.json()
            assert body["profile"]["sample_id"] == "S2"
            assert body["neighbors"][0]["snps"] == 3

            assert client.get("/api/v1/snv/neighbors/NOPE").status_code == 404
        finally:
            eng.shutdown_dbos()


class TestSnvWorkflowDag:
    def test_checkm2_qc_and_snv_ska_build_enter_final_dag_and_respect_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bacmap.workflow import runner as wf_runner

        home = tmp_path / "home"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        monkeypatch.delenv("BACMAP_TAXONOMY_VALIDATION", raising=False)
        deployed = wf_runner.deploy()
        asm = home / "gs" / "SNV1"
        asm.mkdir(parents=True)
        (asm / "SNV1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "SNV1\tSalmonella\t\t\t\tgs/SNV1/SNV1.fasta\n",
            encoding="utf-8",
        )
        r = wf_runner.WorkflowRunner(deployed_dir=deployed)

        # Prelim summary excludes checkm2_qc and snv_ska_build.
        prelim = r.dry_run(
            [str(home / "results" / "SNV1" / "report" / "SNV1_summary.prelim.json")]
        )
        prelim_out = prelim.stdout + prelim.stderr
        assert prelim.returncode == 0, prelim_out[-1200:]
        assert "rule checkm2_qc" not in prelim_out
        assert "rule snv_ska_build" not in prelim_out

        # Final summary includes checkm2_qc and snv_ska_build with 90/10 defaults.
        final = r.dry_run([str(home / "results" / "SNV1" / "report" / "SNV1_summary.json")])
        final_out = final.stdout + final.stderr
        assert final.returncode == 0, final_out[-1200:]
        assert "checkm2_qc" in final_out
        assert "snv_ska_build" in final_out
        assert "--min-completeness 90.0" in final_out
        assert "--max-contamination 10.0" in final_out

        # Disabling snv.enabled in config.local.yaml removes both rules from DAG.
        (deployed / "config" / "config.local.yaml").write_text(
            "snv:\n  enabled: false\n", encoding="utf-8"
        )
        disabled = r.dry_run([str(home / "results" / "SNV1" / "report" / "SNV1_summary.json")])
        disabled_out = disabled.stdout + disabled.stderr
        assert disabled.returncode == 0, disabled_out[-1200:]
        assert "rule checkm2_qc" not in disabled_out
        assert "rule snv_ska_build" not in disabled_out


class TestRealSka2EndToEndAndEdgeCases:
    def test_parse_ska_0_5_distance_tsv_and_match_count_fallback(self) -> None:
        ska05_tsv = (
            "Sample1\tSample2\tDistance\tMismatches (proportion)\tMatch count\tMismatch count\n"
            "S1\tS2\t3.00\t0.00897\t19880\t180\n"
            "S1\tS3\t25.00\t0.07239\t19220\t1500\n"
        )
        rows = parse_ska_distance_tsv(ska05_tsv)
        assert len(rows) == 2
        assert rows[0]["snps"] == 3
        assert rows[0]["mismatches"] == pytest.approx(0.00897)
        assert rows[0]["shared_fraction"] == pytest.approx(1.0 - 0.00897)
        assert rows[1]["snps"] == 25

        # Fallback when only Match count & Mismatch count columns are present.
        counts_only = (
            "Sample1\tSample2\tDistance\tMatch count\tMismatch count\n"
            "A\tB\t2\t900\t100\n"
        )
        fb = parse_ska_distance_tsv(counts_only)
        assert fb[0]["shared_fraction"] == pytest.approx(0.9)

    def test_checkm2_quality_report_tsv_parsing_stale_skf_and_ska_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tsv = tmp_path / "quality_report.tsv"
        tsv.write_text(
            "Name\tCompleteness\tContamination\tCompleteness_Model_Used\t"
            "Translation_Table_Used\tCoding_Density\tContig_N50\t"
            "Average_Gene_Length\tGenome_Size\tGC_Content\tTotal_Coding_Sequences\n"
            "S1\t97.85\t1.42\tNeural Network\t11\t0.88\t125000\t950\t4820000\t0.52\t4500\n",
            encoding="utf-8",
        )
        parsed = run_checkm2_qc._parse_quality_report(tsv)
        assert parsed is not None
        assert parsed["completeness"] == pytest.approx(97.85)
        assert parsed["contamination"] == pytest.approx(1.42)
        assert parsed["genome_size"] == 4820000
        assert parsed["contig_n50"] == 125000

        # Pre-existing stale .skf must be deleted when a re-run fails the CheckM2 gate.
        contigs = tmp_path / "S1.fasta"
        contigs.write_text(">c1\nACGTACGT\n", encoding="utf-8")
        species = tmp_path / "species_id.json"
        species.write_text(
            json.dumps({"species": "Salmonella enterica", "confidence": "high"}),
            encoding="utf-8",
        )
        checkm2 = tmp_path / "checkm2.json"
        checkm2.write_text(
            json.dumps({"status": "ok", "completeness": 82.0, "contamination": 0.5}),
            encoding="utf-8",
        )
        out_status = tmp_path / "snv" / "ska_status.json"
        out_skf = tmp_path / "snv" / "S1.skf"
        out_skf.parent.mkdir(parents=True, exist_ok=True)
        out_skf.write_bytes(b"STALE-SKF")

        rc = run_ska2_build.run(
            sample="S1",
            contigs=contigs,
            species_json=species,
            checkm2_json=checkm2,
            out_status=out_status,
            out_skf=out_skf,
        )
        assert rc == 0
        assert not out_skf.exists()
        assert json.loads(out_status.read_text(encoding="utf-8"))["status"] == "skipped_gate"

        # Non-zero exit from ska build records status="failed" cleanly without raising.
        checkm2.write_text(
            json.dumps({"status": "ok", "completeness": 98.0, "contamination": 1.0}),
            encoding="utf-8",
        )
        failing_ska = _make_executable(
            tmp_path / "ska_fail",
            "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('corrupt fasta\\n')\nsys.exit(2)\n",
        )
        monkeypatch.setattr(run_ska2_build, "find_ska_binary", lambda: str(failing_ska))
        rc2 = run_ska2_build.run(
            sample="S1",
            contigs=contigs,
            species_json=species,
            checkm2_json=checkm2,
            out_status=out_status,
            out_skf=out_skf,
        )
        assert rc2 == 0
        assert not out_skf.exists()
        failed_payload = json.loads(out_status.read_text(encoding="utf-8"))
        assert failed_payload["status"] == "failed"
        assert any("exited 2" in r for r in failed_payload["reasons"])

    def test_find_ska_binary_respects_override_and_discovers_recomb_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom = _make_executable(tmp_path / "ska_custom", "#!/usr/bin/env sh\necho ska 0.5.1\n")
        monkeypatch.setenv("BACMAP_SKA_BIN", str(custom))
        assert find_ska_binary() == str(custom)

        monkeypatch.delenv("BACMAP_SKA_BIN", raising=False)
        detected = find_ska_binary()
        repo_recomb_ska = Path(__file__).resolve().parents[2] / ".pixi" / "envs" / "recomb" / "bin" / "ska"
        if repo_recomb_ska.is_file():
            assert detected is not None and Path(detected).is_file()

    def test_real_ska2_end_to_end_dual_gate_surveillance_and_dbos_event_idempotency(
        self, tmp_path: Path
    ) -> None:
        ska_bin = find_ska_binary()
        if ska_bin is None:
            pytest.skip("ska2 binary not installed in this environment")

        import random

        rng = random.Random(20261224)
        base_sen = "".join(rng.choices("ACGT", k=25000))
        base_eco = "".join(rng.choices("ACGT", k=25000))

        def mutate(seq: str, positions: list[int]) -> str:
            flip = {"A": "C", "C": "G", "G": "T", "T": "A"}
            chars = list(seq)
            for pos in positions:
                chars[pos] = flip[chars[pos]]
            return "".join(chars)

        isolates: list[dict[str, Any]] = [
            {
                "id": "OUTBREAK_A",
                "seq": base_sen,
                "species": "Salmonella enterica",
                "comp": 98.5,
                "cont": 0.5,
                "expect_gate": True,
            },
            {
                "id": "OUTBREAK_B",
                "seq": mutate(base_sen, [3000, 11000, 19000]),  # 3 SNPs (<= SEN 5)
                "species": "Salmonella enterica",
                "comp": 96.2,
                "cont": 2.1,
                "expect_gate": True,
            },
            {
                "id": "OUTBREAK_C",
                "seq": base_sen,  # 0 SNPs identical clone
                "species": "Salmonella enterica",
                "comp": 94.0,
                "cont": 5.0,
                "expect_gate": True,
            },
            {
                "id": "DISTANT_D",
                "seq": mutate(base_sen, [500 + i * 500 for i in range(45)]),  # 45 SNPs (> 5)
                "species": "Salmonella enterica",
                "comp": 95.0,
                "cont": 1.0,
                "expect_gate": True,
            },
            {
                "id": "CONTAM_E",
                "seq": base_sen,  # Would be 0 SNPs if un-gated, but 18.5% contaminated!
                "species": "Salmonella enterica",
                "comp": 99.0,
                "cont": 18.5,
                "expect_gate": False,
            },
            {
                "id": "UNKNOWN_F",
                "seq": base_sen,  # Clean CheckM2, but gside failed!
                "species": "Unknown",
                "comp": 99.5,
                "cont": 0.1,
                "expect_gate": False,
            },
            {
                "id": "OTHER_SP_G",
                "seq": base_eco,  # Different species (ECO) must stay isolated
                "species": "Escherichia coli",
                "comp": 97.0,
                "cont": 0.8,
                "expect_gate": True,
            },
        ]

        home = tmp_path / "home"
        home.mkdir()
        results_root = home / "results"
        summaries: dict[str, dict[str, Any]] = {}

        for idx, iso in enumerate(isolates, start=1):
            sid = iso["id"]
            sdir = results_root / sid
            (sdir / "assembly").mkdir(parents=True)
            (sdir / "species").mkdir(parents=True)
            (sdir / "qc").mkdir(parents=True)
            (sdir / "snv").mkdir(parents=True)
            (sdir / "report").mkdir(parents=True)

            contigs = sdir / "assembly" / f"{sid}.fasta"
            contigs.write_text(f">{sid}_c1\n{iso['seq']}\n", encoding="utf-8")
            species_json = sdir / "species" / "species_id.json"
            species_json.write_text(
                json.dumps(
                    {
                        "species": iso["species"],
                        "confidence": "high" if iso["species"] != "Unknown" else "none",
                    }
                ),
                encoding="utf-8",
            )
            checkm2_json = sdir / "qc" / "checkm2.json"
            checkm2_json.write_text(
                json.dumps(
                    {
                        "status": "ok",
                        "source": "checkm2_qc",
                        "completeness": iso["comp"],
                        "contamination": iso["cont"],
                    }
                ),
                encoding="utf-8",
            )
            out_status = sdir / "snv" / "ska_status.json"
            out_skf = sdir / "snv" / f"{sid}.skf"
            if sid == "CONTAM_E":
                # Seed a stale .skf to verify real deletion on gate failure.
                out_skf.write_bytes(b"STALE")

            rc = run_ska2_build.run(
                sample=sid,
                contigs=contigs,
                species_json=species_json,
                checkm2_json=checkm2_json,
                out_status=out_status,
                out_skf=out_skf,
            )
            assert rc == 0
            st = json.loads(out_status.read_text(encoding="utf-8"))
            if iso["expect_gate"]:
                assert st["status"] == "ok", f"{sid}: {st}"
                assert out_skf.is_file() and out_skf.stat().st_size > 0
                assert st["profile_key"].startswith("ska2:")
            else:
                assert st["status"] == "skipped_gate", f"{sid}: {st}"
                assert not out_skf.exists()

            summary_path = sdir / "report" / f"{sid}_summary.json"
            summary = _run_collect_summary(
                sid,
                summary_path,
                species_json=species_json,
                checkm2_json=checkm2_json,
                snv_json=out_status,
                missing=tmp_path / "missing_placeholder",
            )
            assert "checkm2" in summary["steps"]
            assert "snv" in summary["steps"]
            summaries[sid] = summary

            # Run real DBOS ingestion step -> GOM + StrainIndex + SnvIndex + EventLog
            eng._step_ingest_gom(str(home), sid, f"run-{idx}", summary)

        # Verify SnvIndexStore state after all 7 isolates arrived incrementally.
        store = SnvIndexStore(home / "data" / "snv.sqlite")
        p_a = store.get_profile("OUTBREAK_A")
        p_b = store.get_profile("OUTBREAK_B")
        p_c = store.get_profile("OUTBREAK_C")
        p_d = store.get_profile("DISTANT_D")
        p_e = store.get_profile("CONTAM_E")
        p_f = store.get_profile("UNKNOWN_F")
        p_g = store.get_profile("OTHER_SP_G")

        assert p_a and p_b and p_c and p_d and p_e and p_f and p_g
        assert p_e["gate_status"] == "skipped_gate"
        assert p_f["gate_status"] == "skipped_gate"
        assert p_e["snp_address"] == ""
        assert p_f["snp_address"] == ""

        # Exact real SKA2 pairwise distances & shared_fraction parsed from ska 0.5.1 output.
        nb_c = {n["neighbor_id"]: n for n in store.neighbors_of("OUTBREAK_C")}
        assert set(nb_c.keys()) == {"OUTBREAK_A", "OUTBREAK_B", "DISTANT_D"}
        assert nb_c["OUTBREAK_A"]["snps"] == 0
        assert nb_c["OUTBREAK_B"]["snps"] == 3
        assert nb_c["DISTANT_D"]["snps"] == 45
        assert nb_c["OUTBREAK_A"]["shared_fraction"] == pytest.approx(1.0)
        assert nb_c["OUTBREAK_B"]["shared_fraction"] > 0.95
        assert nb_c["DISTANT_D"]["shared_fraction"] > 0.80

        # 7-tier SNP Address hierarchy: [250, 100, 50, 25, 10, 5, 0]
        assert p_a["snp_address"] == p_c["snp_address"]
        assert p_a["snp_address"].split(".")[:6] == p_b["snp_address"].split(".")[:6]
        assert p_a["snp_address"].split(".")[6] != p_b["snp_address"].split(".")[6]
        assert p_a["snp_address"].split(".")[:3] == p_d["snp_address"].split(".")[:3]
        assert p_a["snp_address"].split(".")[3] != p_d["snp_address"].split(".")[3]

        # Cross-species isolation: ECO has no SEN neighbors and gets its own 1.1.1.1.1.1.1.
        assert store.neighbors_of("OTHER_SP_G") == []
        assert p_g["snp_address"] == "1.1.1.1.1.1.1"

        # Alerts: only outbreak pairs (B↔A, C↔A, C↔B), zero for D/E/F/G.
        alerts = store.list_alerts(species_code="SEN", limit=20)
        alert_pairs = {(a["sample_id"], a["neighbor_id"], a["snps"]) for a in alerts}
        assert alert_pairs == {
            ("OUTBREAK_B", "OUTBREAK_A", 3),
            ("OUTBREAK_C", "OUTBREAK_A", 0),
            ("OUTBREAK_C", "OUTBREAK_B", 3),
        }

        # EventLog received exact 3 SNV_ALERT events with DataClass.D2.
        events = EventLog(home / "tasks.sqlite")
        snv_events = [e for e in events.list(after=0, limit=100) if e.type == EventType.SNV_ALERT]
        assert len(snv_events) == 3
        assert all(e.data_class == DataClass.D2 for e in snv_events)

        # Re-ingesting OUTBREAK_C must be idempotent (no duplicate SNV_ALERT events).
        eng._step_ingest_gom(str(home), "OUTBREAK_C", "run-3-replay", summaries["OUTBREAK_C"])
        snv_events_after = [
            e for e in events.list(after=0, limit=100) if e.type == EventType.SNV_ALERT
        ]
        assert len(snv_events_after) == 3

    def test_real_ska2_low_shared_fraction_suppresses_false_alert(self, tmp_path: Path) -> None:
        ska_bin = find_ska_binary()
        if ska_bin is None:
            pytest.skip("ska2 binary not installed in this environment")

        import random

        rng = random.Random(99)
        seq_1 = "".join(rng.choices("ACGT", k=25000))
        seq_2 = "".join(rng.choices("ACGT", k=25000))  # Completely unrelated sequences

        home = tmp_path / "home"
        home.mkdir()
        skf_dir = tmp_path / "skfs"
        skf_dir.mkdir()
        built: dict[str, dict[str, Any]] = {}
        for sid, seq in [("UNREL_1", seq_1), ("UNREL_2", seq_2)]:
            fa = skf_dir / f"{sid}.fasta"
            fa.write_text(f">{sid}\n{seq}\n", encoding="utf-8")
            sp = skf_dir / f"{sid}_sp.json"
            sp.write_text(json.dumps({"species": "Salmonella enterica", "confidence": "high"}))
            cm = skf_dir / f"{sid}_cm.json"
            cm.write_text(json.dumps({"status": "ok", "completeness": 98.0, "contamination": 0.5}))
            st = skf_dir / f"{sid}_status.json"
            skf = skf_dir / f"{sid}.skf"
            assert (
                run_ska2_build.run(
                    sample=sid,
                    contigs=fa,
                    species_json=sp,
                    checkm2_json=cm,
                    out_status=st,
                    out_skf=skf,
                )
                == 0
            )
            built[sid] = json.loads(st.read_text(encoding="utf-8"))

        ingest_sample_snv(
            home,
            sample_id="UNREL_1",
            run_id="r1",
            summary_payload={"steps": {"snv": built["UNREL_1"]}},
        )
        res2 = ingest_sample_snv(
            home,
            sample_id="UNREL_2",
            run_id="r2",
            summary_payload={"steps": {"snv": built["UNREL_2"]}},
        )
        # ska distance reports 0 SNPs because 0 split k-mers match, BUT mismatches proportion = 1.0
        # so shared_fraction = 0.0 < 0.80 -> MUST suppress false outbreak alert!
        assert res2["alerts"] == []
        store = SnvIndexStore(home / "data" / "snv.sqlite")
        nb = store.neighbors_of("UNREL_2")
        assert len(nb) == 1
        assert nb[0]["shared_fraction"] == pytest.approx(0.0)
        assert store.list_alerts(species_code="SEN") == []
