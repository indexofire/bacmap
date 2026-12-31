"""CheckM2 三档红/黄/绿基因组质控门与红色基因组全链路阻断回归测试。"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.core.analysis.genome_qc import (
    GenomeQcConfig,
    evaluate_genome_qc,
    extract_genome_qc_from_summary,
    is_red_genome_summary,
)
from bacmap.interfaces.web.app import create_app
from bacmap.research.models import ResearchError
from bacmap.research.service import ResearchObjectService
from bacmap.store import baseline, runs
from bacmap.store.strain_index import StrainGenotypeIndex, red_strain_ids
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.gates import GateVerdict, evaluate_analysis_claims
from bacmap.workflow.config_validation import ConfigError, validate_workflow_config
from bacmap.workflow.scripts import run_checkm2_qc
from bacmap.workflow.snv_surveillance import ingest_sample_snv
from bacmap.workflow.trace_exchange import export_trace_bundle


def _make_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestGenomeQcTrafficLightModel:
    def test_green_yellow_red_and_unchecked_classification(self) -> None:
        cfg = GenomeQcConfig()

        green = evaluate_genome_qc(
            {"status": "ok", "completeness": 99.2, "contamination": 8.5}, cfg
        )
        assert green.status == "green"
        assert green.blocks_downstream is False
        assert green.warning is False
        assert green.reasons == []

        # 完整度在 90–95% 或污染度在 10–20% → 黄色风险警告，允许继续分析
        yellow_comp = evaluate_genome_qc(
            {"status": "ok", "completeness": 92.4, "contamination": 1.2}, cfg
        )
        assert yellow_comp.status == "yellow"
        assert yellow_comp.blocks_downstream is False
        assert yellow_comp.warning is True
        assert any("完整度" in r for r in yellow_comp.reasons)

        yellow_cont = evaluate_genome_qc(
            {"status": "ok", "completeness": 98.5, "contamination": 14.2}, cfg
        )
        assert yellow_cont.status == "yellow"
        assert yellow_cont.blocks_downstream is False
        assert yellow_cont.warning is True
        assert any("污染度" in r for r in yellow_cont.reasons)

        # 完整度 < 90% 或污染度 > 20% → 红色未通过，阻断后续分析
        red_comp = evaluate_genome_qc(
            {"status": "ok", "completeness": 84.0, "contamination": 2.0}, cfg
        )
        assert red_comp.status == "red"
        assert red_comp.blocks_downstream is True
        assert red_comp.warning is True
        assert any("84.00%" in r for r in red_comp.reasons)

        red_cont = evaluate_genome_qc(
            {"status": "ok", "completeness": 98.1, "contamination": 22.6}, cfg
        )
        assert red_cont.status == "red"
        assert red_cont.blocks_downstream is True
        assert any("22.60%" in r for r in red_cont.reasons)

        # SKA2 溯源门仍保持 10%，不覆盖 genome_qc 默认 10%/20% 污染度档位
        from_snv_cfg = GenomeQcConfig.from_workflow_config(
            {"snv": {"enabled": True, "checkm2_max_contamination": 10.0}}
        )
        assert from_snv_cfg.green_max_contamination == 10.0
        assert from_snv_cfg.yellow_max_contamination == 20.0

        # 本机未安装 CheckM2 → unchecked，不阻断
        unchecked = evaluate_genome_qc(
            {"status": "skipped_tool", "reason": "checkm2 not found"}, cfg
        )
        assert unchecked.status == "unchecked"
        assert unchecked.blocks_downstream is False

    def test_config_validation_rejects_inverted_thresholds(self) -> None:
        validate_workflow_config(
            {
                "genome_qc": {
                    "enabled": True,
                    "block_red_downstream": True,
                    "green_min_completeness": 96.0,
                    "green_max_contamination": 3.0,
                    "yellow_min_completeness": 90.0,
                    "yellow_max_contamination": 8.0,
                }
            }
        )
        with pytest.raises(ConfigError):
            validate_workflow_config(
                {
                    "genome_qc": {
                        "green_min_completeness": 88.0,
                        "yellow_min_completeness": 92.0,
                    }
                }
            )
        with pytest.raises(ConfigError):
            validate_workflow_config(
                {
                    "genome_qc": {
                        "green_max_contamination": 12.0,
                        "yellow_max_contamination": 8.0,
                    }
                }
            )

    def test_run_checkm2_qc_writes_traffic_light_verdict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contigs = tmp_path / "S_RED.fasta"
        contigs.write_text(">c1\n" + "ACGT" * 200 + "\n", encoding="utf-8")
        db_file = tmp_path / "uniref100.KO.1.dmnd"
        db_file.write_bytes(b"dmnd")
        fake_checkm2 = _make_executable(
            tmp_path / "checkm2",
            "#!/bin/sh\n"
            "out=''\n"
            "while [ $# -gt 0 ]; do\n"
            "  if [ \"$1\" = '--output-directory' ]; then out=\"$2\"; shift 2; continue; fi\n"
            "  shift\n"
            "done\n"
            "mkdir -p \"$out\"\n"
            "printf 'Name\\tCompleteness\\tContamination\\tCoding_Density\\tGenome_Size\\tContig_N50\\n"
            "S_RED\\t86.50\\t24.20\\t0.85\\t4900000\\t120000\\n' > \"$out/quality_report.tsv\"\n",
        )
        monkeypatch.setenv("BACMAP_CHECKM2_BIN", str(fake_checkm2))
        monkeypatch.setenv("CHECKM2DB", str(db_file))
        out_json = tmp_path / "qc" / "checkm2.json"

        rc = run_checkm2_qc.run(contigs, out_json)
        assert rc == 0
        payload = json.loads(out_json.read_text(encoding="utf-8"))
        assert payload["status"] == "ok"
        assert payload["qc_status"] == "red"
        assert payload["blocks_downstream"] is True
        assert len(payload["qc_reasons"]) == 2
        assert payload["genome_qc"]["status"] == "red"


class TestStage0Checkm2GateInAnalyze:
    def test_stage0_blocks_red_sample_and_continues_green_yellow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        deployed = home / "workflows" / "bacmap"
        (deployed / "config").mkdir(parents=True)
        (deployed / "config" / "config.yaml").write_text(
            f"project_root: {str(home)!r}\nthreads: 4\n",
            encoding="utf-8",
        )
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\n"
            "S_GREEN\tSAL\t\t\t\tfasta/S_GREEN.fa\tS_GREEN\tasm\t\n"
            "S_YELLOW\tSAL\t\t\t\tfasta/S_YELLOW.fa\tS_YELLOW\tasm\t\n"
            "S_RED\tSAL\t\t\t\tfasta/S_RED.fa\tS_RED\tasm\t\n",
            encoding="utf-8",
        )
        # Initialize tasks.sqlite so GENOME_QC_ALERT events are persisted
        EventLog(home / "tasks.sqlite")

        run_dir = home / "results" / "runs" / "task-qc-1"
        calls: list[list[str]] = []
        seen_sample_files: list[str] = []

        class FakeRunner:
            def __init__(self, *a: Any, **k: Any) -> None:
                pass

            def run(
                self,
                targets: list[str] | None = None,
                cores: int | None = None,
                config_overrides: dict[str, Any] | None = None,
                timeout: int | None = None,
                env_overrides: dict[str, str] | None = None,
            ) -> SimpleNamespace:
                tgts = list(targets or [])
                calls.append(tgts)
                sfile = (config_overrides or {}).get("samples_file", "")
                if sfile and Path(sfile).is_file():
                    seen_sample_files.append(Path(sfile).read_text(encoding="utf-8"))
                # Stage 0: write CheckM2 outputs for all 3 genomes
                if all(t.endswith("/qc/checkm2.json") for t in tgts):
                    for sid, comp, cont in (
                        ("S_GREEN", 99.4, 8.5),
                        ("S_YELLOW", 92.0, 13.5),
                        ("S_RED", 81.2, 24.9),
                    ):
                        p = run_dir / sid / "qc" / "checkm2.json"
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text(
                            json.dumps(
                                {
                                    "status": "ok",
                                    "source": "checkm2_qc",
                                    "completeness": comp,
                                    "contamination": cont,
                                }
                            ),
                            encoding="utf-8",
                        )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(eng, "_deploy_for_home", lambda _h: deployed)
        monkeypatch.setattr(eng, "_verify_deployed_project_root", lambda *_a: None)
        monkeypatch.setattr(eng, "_checkm2_gate_runtime_ready", lambda: True)
        monkeypatch.setattr(eng, "_progress", lambda *a, **k: None)
        monkeypatch.setattr("bacmap.workflow.runner.WorkflowRunner", FakeRunner)
        monkeypatch.setattr("bacmap.store.results_layout.link_run_results", lambda *a, **k: None)
        monkeypatch.setattr("bacmap.tasks.engine.step_watch.StepWatcher.start", lambda self: None)
        monkeypatch.setattr("bacmap.tasks.engine.step_watch.StepWatcher.stop", lambda self: None)

        res = eng._run_snakemake(
            {
                "home": str(home),
                "samples": ["S_GREEN", "S_YELLOW", "S_RED"],
                "task_id": "task-qc-1",
                "timeout": 60,
            }
        )
        assert res.returncode == 0
        # Stage 0 (checkm2.json x3), Red lightweight assembly stats, Stage 1 prelim (x2), Stage 2 final (x2)
        assert len(calls) == 4
        assert all(t.endswith("/qc/checkm2.json") for t in calls[0])
        assert all("S_RED" in t and "/assembly/" in t for t in calls[1])
        # S_RED MUST NOT appear in Stage 1 prelim or Stage 2 final targets
        assert all("S_RED" not in t for t in calls[2])
        assert all("S_RED" not in t for t in calls[3])
        assert any("S_GREEN" in t for t in calls[3])
        assert any("S_YELLOW" in t for t in calls[3])
        # Filtered run samples.tsv for Stage 1/2 must exclude S_RED (preventing cohort SNP/cgMLST leak)
        assert "S_RED" not in seen_sample_files[-1]
        assert "S_GREEN" in seen_sample_files[-1]
        assert "S_YELLOW" in seen_sample_files[-1]

        # QC-blocked summary written for S_RED
        red_summary = json.loads(
            (run_dir / "S_RED" / "report" / "S_RED_summary.json").read_text(encoding="utf-8")
        )
        assert red_summary["qc_blocked"] is True
        assert red_summary["genome_qc"]["status"] == "red"
        assert red_summary["steps"]["species"]["verdict"] == "QC_BLOCKED"
        assert is_red_genome_summary(red_summary) is True

        # Alerts emitted for S_RED and S_YELLOW, not S_GREEN
        events = EventLog(home / "tasks.sqlite").list(after=0, limit=50)
        qc_alerts = [ev for ev in events if ev.type is EventType.GENOME_QC_ALERT]
        by_sample = {str(ev.payload["sample_id"]): ev.payload for ev in qc_alerts}
        assert set(by_sample.keys()) == {"S_RED", "S_YELLOW"}
        assert by_sample["S_RED"]["status"] == "red"
        assert by_sample["S_RED"]["blocked"] is True
        assert by_sample["S_YELLOW"]["status"] == "yellow"
        assert by_sample["S_YELLOW"]["blocked"] is False

    def test_stage0_all_red_skips_downstream_phases_entirely(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        deployed = home / "workflows" / "bacmap"
        (deployed / "config").mkdir(parents=True)
        (deployed / "config" / "config.yaml").write_text(
            f"project_root: {str(home)!r}\nthreads: 2\n",
            encoding="utf-8",
        )
        run_dir = home / "results" / "runs" / "task-all-red"
        calls: list[list[str]] = []

        class FakeRunner:
            def __init__(self, *a: Any, **k: Any) -> None:
                pass

            def run(self, targets: list[str] | None = None, **k: Any) -> SimpleNamespace:
                tgts = list(targets or [])
                calls.append(tgts)
                if all(t.endswith("/qc/checkm2.json") for t in tgts):
                    p = run_dir / "BAD1" / "qc" / "checkm2.json"
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(
                        json.dumps({"status": "ok", "completeness": 65.0, "contamination": 25.0}),
                        encoding="utf-8",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(eng, "_deploy_for_home", lambda _h: deployed)
        monkeypatch.setattr(eng, "_verify_deployed_project_root", lambda *_a: None)
        monkeypatch.setattr(eng, "_checkm2_gate_runtime_ready", lambda: True)
        monkeypatch.setattr(eng, "_progress", lambda *a, **k: None)
        monkeypatch.setattr("bacmap.workflow.runner.WorkflowRunner", FakeRunner)
        monkeypatch.setattr("bacmap.store.results_layout.link_run_results", lambda *a, **k: None)
        monkeypatch.setattr("bacmap.tasks.engine.step_watch.StepWatcher.start", lambda self: None)
        monkeypatch.setattr("bacmap.tasks.engine.step_watch.StepWatcher.stop", lambda self: None)

        res = eng._run_snakemake(
            {"home": str(home), "samples": ["BAD1"], "task_id": "task-all-red", "timeout": 60}
        )
        assert res.returncode == 0
        # Only Stage 0 + lightweight assembly stats ran; zero prelim / final summary targets!
        assert len(calls) == 2
        assert all("_summary" not in t for batch in calls for t in batch)
        assert (run_dir / "BAD1" / "report" / "BAD1_summary.json").is_file()


class TestDownstreamRedGenomeExclusion:
    def test_gate_baseline_reanalyze_snv_trace_research_and_api(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()

        red_summary: dict[str, Any] = {
            "sample": "S_RED",
            "qc_blocked": True,
            "genome_qc": {
                "status": "red",
                "label": "质控未通过",
                "blocks_downstream": True,
                "warning": True,
                "completeness": 79.5,
                "contamination": 14.8,
                "reasons": ["基因组污染度 14.80% 超过红线阈值 10.00%（疑似污染外源序列）"],
            },
            "steps": {
                "checkm2": {
                    "status": "ok",
                    "completeness": 79.5,
                    "contamination": 14.8,
                },
                "species": {"verdict": "QC_BLOCKED", "status": "blocked_by_checkm2_qc"},
                "mlst": {"st": "N/A", "scheme": "", "alleles": {}},
                "amr": {},
                "plasmid": {},
            },
        }
        green_summary: dict[str, Any] = {
            "sample": "S_GREEN",
            "genome_qc": {
                "status": "green",
                "label": "通过",
                "blocks_downstream": False,
                "warning": False,
                "completeness": 99.6,
                "contamination": 0.4,
                "reasons": [],
            },
            "steps": {
                "checkm2": {"status": "ok", "completeness": 99.6, "contamination": 0.4},
                "species": {"verdict": "Salmonella enterica"},
                "mlst": {"st": "ST11", "scheme": "senterica_2", "alleles": {}},
                "amr": {},
                "plasmid": {},
            },
        }
        assert extract_genome_qc_from_summary(red_summary) is not None

        # 1) analysis_claims gate rejects red genomes
        gate = evaluate_analysis_claims("", red_summary, "S_RED")
        assert gate.verdict is GateVerdict.REJECT
        assert gate.details["reason"] == "genome_qc_red"

        # 2) baseline / curate _qc_ok rejects red genomes even for assembly_only FASTA!
        assert baseline._qc_ok(red_summary, assembly_only=True) is False
        assert baseline._qc_ok(green_summary, assembly_only=True) is True

        # 3) SNV surveillance blocks red genome
        snv_res = ingest_sample_snv(
            home,
            sample_id="S_RED",
            run_id="run-1",
            summary_payload=red_summary,
        )
        assert snv_res["indexed"] is False
        assert snv_res["status"] == "blocked_genome_qc_red"

        # 4) Index green/yellow/red strains into gom.sqlite (Migration 4)
        with StrainGenotypeIndex(home / "gom.sqlite") as idx:
            idx.upsert(
                strain_id="S_GREEN",
                organism="Salmonella enterica",
                species="SEN",
                mlst_st="ST11",
                qc_status="green",
                checkm2_completeness=99.6,
                checkm2_contamination=0.4,
                qc_reasons=[],
            )
            idx.upsert(
                strain_id="S_YELLOW",
                organism="Salmonella enterica",
                species="SEN",
                mlst_st="ST11",
                qc_status="yellow",
                checkm2_completeness=92.0,
                checkm2_contamination=6.2,
                qc_reasons=["污染度处于风险区间"],
            )
            idx.upsert(
                strain_id="S_RED",
                organism="",
                species="",
                qc_status="red",
                checkm2_completeness=79.5,
                checkm2_contamination=14.8,
                qc_reasons=["基因组污染度 14.80% 超过红线阈值 10.00%"],
            )
        assert red_strain_ids(home) == {"S_RED"}

        # 5) reanalyze preflight refuses red genome
        pre = eng._step_preflight_reanalyze(
            {"home": str(home), "samples": ["S_RED"], "steps": ["mlst"]}
        )
        assert pre is not None and pre["ok"] is False
        assert "S_RED" in pre["failure_message"]

        # 6) trace export refuses red genome
        with pytest.raises(ValueError, match="CheckM2 genome QC"):
            export_trace_bundle(home, "S_RED")

        # 7) Research cohort preview & create reject red genome
        svc = ResearchObjectService(home)
        study = svc.create_study(question="QC Guard Study", actor="tester")
        preview = svc.preview_cohort(
            study.study_id,
            [{"isolate_id": "S_RED", "dataset_id": "S_RED"}],
        )
        assert preview["ok"] is False
        assert preview["red_qc_strains"] == ["S_RED"]
        with pytest.raises(ResearchError, match="S_RED"):
            svc.create_cohort(
                study.study_id,
                [{"isolate_id": "S_RED", "dataset_id": "S_RED"}],
                name="bad-cohort",
                actor="tester",
            )

        # 8) Research generic _run_refs excludes red genome automatically
        wf_dir = home / "workflows" / "bacmap"
        wf_dir.mkdir(parents=True, exist_ok=True)
        run_rec = runs.create_run(
            workflow="bacmap",
            workflow_dir=wf_dir,
            strain_ids=["S_GREEN", "S_RED"],
            input_files=[],
            db_path=home / "runs.sqlite",
            task_id="t-mix",
        )
        from bacmap.research.generic import _run_refs

        refs, scope = _run_refs(home, [run_rec.run_id])
        assert [r["label"] for r in refs] == ["S_GREEN"]
        assert scope["excluded_red_qc"] == ["S_RED"]

        # 9) Hotspots _read_index_rows excludes red genome
        from bacmap.research.hotspots import _read_index_rows

        hs_rows = _read_index_rows(home)
        assert {str(r["strain_id"]) for r in hs_rows} == {"S_GREEN", "S_YELLOW"}

        # 10) Web API /api/v1/samples filters & sorts by qc_status and exposes metrics
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
            r_all = client.get("/api/v1/samples?sort=qc_status&order=asc")
            assert r_all.status_code == 200
            ids_asc = [item["sample_id"] for item in r_all.json()["items"]]
            assert ids_asc == ["S_RED", "S_YELLOW", "S_GREEN"]

            r_red = client.get("/api/v1/samples?qc_status=red")
            assert r_red.status_code == 200
            items_red = r_red.json()["items"]
            assert len(items_red) == 1
            assert items_red[0]["sample_id"] == "S_RED"
            assert items_red[0]["qc_status"] == "red"
            assert items_red[0]["qc_blocked"] is True
            assert items_red[0]["checkm2_completeness"] == pytest.approx(79.5)
            assert items_red[0]["checkm2_contamination"] == pytest.approx(14.8)
        finally:
            eng.shutdown_dbos()

    def test_html_report_renders_red_qc_badge_and_banner(self, tmp_path: Path) -> None:
        from bacmap.tools._scripts import generate_report as gr

        sample_dir = tmp_path / "S_RED" / "report"
        sample_dir.mkdir(parents=True)
        summary = {
            "sample": "S_RED",
            "qc_blocked": True,
            "genome_qc": {
                "status": "red",
                "label": "质控未通过",
                "blocks_downstream": True,
                "warning": True,
                "completeness": 75.0,
                "contamination": 18.0,
                "reasons": ["基因组污染度 18.00% 超过红线阈值 10.00%（疑似污染外源序列）"],
            },
            "steps": {
                "checkm2": {"status": "ok", "completeness": 75.0, "contamination": 18.0},
                "species": {"verdict": "QC_BLOCKED"},
                "mlst": {"st": "N/A", "scheme": "", "alleles": {}},
                "amr": {},
                "plasmid": {},
            },
        }
        (sample_dir / "S_RED_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False), encoding="utf-8"
        )
        old_results = gr.RESULTS_DIR
        gr.RESULTS_DIR = tmp_path
        html_path = sample_dir / "S_RED_report.html"
        try:
            verification = gr.DeterministicVerifier().verify_all(summary)
            gr.generate_html("S_RED", summary, verification, html_path)
        finally:
            gr.RESULTS_DIR = old_results
        html = html_path.read_text(encoding="utf-8")
        assert "CheckM2 未通过（红·已阻断后续分析）" in html
        assert "75.00%" in html
        assert "18.00%" in html
        assert "已阻止纳入后续分析" in html
