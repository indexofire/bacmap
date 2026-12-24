"""Wave 1 确认缺陷复现与回归测试（红→绿验证 9 个已定位问题）。"""

from __future__ import annotations

import asyncio
import io
import json
import random
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from pydantic import ValidationError

from bacmap.application.errors import Conflict
from bacmap.application.plans import PlanService
from bacmap.core.analysis.trace_bundle import TraceBundleManifest, write_trace_bundle
from bacmap.core.pipeline.definitions import (
    BUILTIN_PIPELINES,
    PipelineEdge,
    PipelineNode,
    pipeline_to_yaml,
    validate_pipeline,
)
from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.interfaces.mcp.server import build_server
from bacmap.interfaces.web.app import create_app
from bacmap.store.pipelines import build_runtime_manifest, save_pipeline
from bacmap.store.snv_index import SnvIndexStore
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine
from bacmap.tasks.params import AnalyzeParams
from bacmap.tools.spec import DataClass
from bacmap.workflow.scripts import run_checkm2_qc, run_ska2_build
from bacmap.workflow.snv_surveillance import find_ska_binary, ingest_sample_snv
from bacmap.workflow.trace_exchange import (
    compare_trace_bundle,
    export_trace_bundle,
    exports_dir,
    resolve_exported_bundle,
)


def _mutate(seq: str, positions: list[int]) -> str:
    flip = {"A": "C", "C": "G", "G": "T", "T": "A"}
    chars = list(seq)
    for pos in positions:
        chars[pos] = flip[chars[pos]]
    return "".join(chars)


def _write_cgmlst_json(
    home: Path, sample_id: str, scheme: str, alleles: dict[str, int | None]
) -> None:
    typing_dir = home / "results" / sample_id / "typing"
    typing_dir.mkdir(parents=True, exist_ok=True)
    allele_calls = {
        k: (
            {"call_type": "missing", "allele_id": "-"}
            if v is None
            else {"call_type": "exact", "allele_id": int(v)}
        )
        for k, v in alleles.items()
    }
    payload = {
        "schema_version": "1.0",
        "data": [
            {
                "sample_id": sample_id,
                "scheme": scheme,
                "st": "-",
                "allele_calls": allele_calls,
            }
        ],
    }
    (typing_dir / "cgmlst.json").write_text(json.dumps(payload), encoding="utf-8")


def _seed_ska_sample(
    home: Path,
    sample_id: str,
    seq: str,
    *,
    species: str = "Salmonella enterica",
    mlst_st: str = "11",
    run_id: str = "run-1",
) -> dict[str, Any]:
    sdir = home / "results" / sample_id
    for sub in ("assembly", "species", "qc", "snv"):
        (sdir / sub).mkdir(parents=True, exist_ok=True)
    contigs = sdir / "assembly" / f"{sample_id}.fasta"
    contigs.write_text(f">{sample_id}_c1\n{seq}\n", encoding="utf-8")
    sp_json = sdir / "species" / "species_id.json"
    sp_json.write_text(
        json.dumps({"species": species, "confidence": "high"}), encoding="utf-8"
    )
    cm_json = sdir / "qc" / "checkm2.json"
    cm_json.write_text(
        json.dumps(
            {"status": "ok", "source": "checkm2_qc", "completeness": 98.0, "contamination": 0.5}
        ),
        encoding="utf-8",
    )
    out_status = sdir / "snv" / "ska_status.json"
    out_skf = sdir / "snv" / f"{sample_id}.skf"
    assert (
        run_ska2_build.run(
            sample=sample_id,
            contigs=contigs,
            species_json=sp_json,
            checkm2_json=cm_json,
            out_status=out_status,
            out_skf=out_skf,
        )
        == 0
    )
    st = json.loads(out_status.read_text(encoding="utf-8"))
    ingest_sample_snv(
        home,
        sample_id=sample_id,
        run_id=run_id,
        summary_payload={"steps": {"mlst": {"st": mlst_st}, "snv": st}},
    )
    return st


def _xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "samples"
    ws.append(
        ["sample", "species", "R1", "R2", "longread", "assembly", "isolate", "platform", "specimen"]
    )
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class TestWave1Bug1PreflightAndAnnotationOverride:
    def test_fast_surveillance_keeps_annotation_disabled_even_with_default_true(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        run_dir = home / "results" / "runs" / "t1"
        run_dir.mkdir(parents=True)
        # AnalyzeParams default materializes annotation=True even when omitted by caller.
        _m, _mods, env_ov, req = eng._prepare_pipeline_runtime(
            home,
            run_dir,
            {"samples": ["S1"], "annotation": True, "pipeline": "fast-surveillance"},
            {},
        )
        assert req["annotation"] is False
        assert env_ov["BACMAP_ANNOTATION_ENABLED"] == "0"

    def test_qc_assembly_only_preflight_passes_without_disabled_stage_dbs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        cfg_dir = home / "workflows" / "bacmap" / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.yaml").write_text("species_mode: marker\n", encoding="utf-8")
        (cfg_dir / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "S1\tSalmonella\t\t\t\tgs/S1/S1.fasta\n",
            encoding="utf-8",
        )
        # Ensure external env vars cannot mask missing DBs.
        for var in (
            "BACMAP_BAKTA_DB",
            "BACMAP_EGGNOG_DATA_DIR",
            "BACMAP_AMRFINDER_DB",
            "BACMAP_GSPEC_DATADIR",
            "GMLST_CACHE_DIR",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("BACMAP_REFS_DIR", str(tmp_path / "empty_refs"))

        res = eng._step_preflight_analyze(
            {
                "home": str(home),
                "samples": ["S1"],
                "annotation": True,
                "pipeline": "qc-assembly-only",
            }
        )
        assert res is not None
        assert res["ok"] is True, res["failure_message"]


class TestWave1Bug2TaxonomyValidationRegression:
    def test_taxonomy_validation_enters_dag_for_full_and_custom_pipeline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bacmap.workflow import runner as wf_runner

        home = tmp_path / "home"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        monkeypatch.delenv("BACMAP_TAXONOMY_VALIDATION", raising=False)
        deployed = wf_runner.deploy()
        asm = home / "gs" / "T1"
        asm.mkdir(parents=True)
        (asm / "T1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "T1\tSalmonella\t\t\t\tgs/T1/T1.fasta\n",
            encoding="utf-8",
        )
        runner = wf_runner.WorkflowRunner(deployed_dir=deployed)
        target = [str(home / "results" / "T1" / "report" / "T1_summary.json")]

        # Case A: "full" pipeline + per-task taxonomy_validation=True must include taxonomy_validate
        run_dir = home / "results" / "runs" / "tax1"
        run_dir.mkdir(parents=True)
        _m, _mods, env_ov, _req = eng._prepare_pipeline_runtime(
            home,
            run_dir,
            {"samples": ["T1"], "taxonomy_validation": True},
            {},
        )
        dr1 = runner.dry_run(target, env_overrides=env_ov)
        out1 = dr1.stdout + dr1.stderr
        assert dr1.returncode == 0, out1[-1500:]
        assert "taxonomy_validate" in out1

        # Case B: custom pipeline containing taxonomy_validate node activates it via manifest alone
        custom = BUILTIN_PIPELINES["qc-assembly-only"].model_copy(
            deep=True, update={"name": "with-tax", "builtin": False}
        )
        custom.nodes.append(PipelineNode(id="taxonomy_validate", module="taxonomy_validate"))
        custom.edges.extend(
            [
                PipelineEdge(
                    source="assembly",
                    source_port="contigs",
                    target="taxonomy_validate",
                    target_port="contigs",
                ),
                PipelineEdge(
                    source="taxonomy_validate",
                    source_port="taxonomy_validation",
                    target="report",
                    target_port="artifacts",
                ),
            ]
        )
        save_pipeline(home, custom)
        manifest = build_runtime_manifest(home, "with-tax")
        m_path = tmp_path / "tax_manifest.json"
        m_path.write_text(json.dumps(manifest), encoding="utf-8")
        dr2 = runner.dry_run(target, env_overrides={"BACMAP_PIPELINE_MANIFEST": str(m_path)})
        out2 = dr2.stdout + dr2.stderr
        assert dr2.returncode == 0, out2[-1500:]
        assert "taxonomy_validate" in out2


class TestWave1Bug3CompiledConfigPropagation:
    def test_node_params_propagate_to_snakemake_and_snv_surveillance(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bacmap.workflow import runner as wf_runner

        home = tmp_path / "home"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        deployed = wf_runner.deploy()
        asm = home / "gs" / "C1"
        asm.mkdir(parents=True)
        (asm / "C1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "C1\tSalmonella\t\t\t\tgs/C1/C1.fasta\n",
            encoding="utf-8",
        )

        custom = BUILTIN_PIPELINES["fast-surveillance"].model_copy(
            deep=True, update={"name": "custom-params", "builtin": False}
        )
        for node in custom.nodes:
            if node.module == "species":
                node.params = {
                    "species_mode": "ani",
                    "species_escalation": True,
                    "species_mode_max": "sourmash",
                }
            elif node.module == "snv_ska":
                node.params = {"kmer_size": 31, "alert_snp_threshold": 2}
        custom.nodes.append(
            PipelineNode(
                id="panel_screens",
                module="panel_screens",
                params={"panel_databases": ["vfdb"]},
            )
        )
        custom.edges.extend(
            [
                PipelineEdge(
                    source="assembly",
                    source_port="contigs",
                    target="panel_screens",
                    target_port="contigs",
                ),
                PipelineEdge(
                    source="panel_screens",
                    source_port="panel_screens",
                    target="report",
                    target_port="artifacts",
                ),
            ]
        )
        save_pipeline(home, custom)
        manifest = build_runtime_manifest(home, "custom-params")
        m_path = tmp_path / "custom_params_manifest.json"
        m_path.write_text(json.dumps(manifest), encoding="utf-8")

        runner = wf_runner.WorkflowRunner(deployed_dir=deployed)
        target = [str(home / "results" / "C1" / "report" / "C1_summary.json")]
        dr = runner.dry_run(target, env_overrides={"BACMAP_PIPELINE_MANIFEST": str(m_path)})
        out = dr.stdout + dr.stderr
        assert dr.returncode == 0, out[-1500:]
        assert "--mode ani" in out
        assert "--mode-max sourmash" in out
        assert "panels/vfdb.json" in out
        assert "panels/card.json" not in out


class TestWave1Bug4TraceCompareCollisionAndLowRatio:
    def test_colliding_sample_id_and_low_cgmlst_ratio_do_not_drop_snv_matches(
        self, tmp_path: Path
    ) -> None:
        if find_ska_binary() is None:
            pytest.skip("ska2 binary not installed in this environment")

        rng = random.Random(20261226)
        base_seq = "".join(rng.choices("ACGT", k=20000))
        alleles_full = {f"LOC_{i:02d}": i for i in range(1, 21)}

        # Case A: Same sample_id ("S1") exists in both Lab A and Lab B (with 1 SNP diff) + "S2" (2 SNPs)
        home_a = tmp_path / "lab_a"
        home_a.mkdir()
        _seed_ska_sample(home_a, "S1", base_seq, mlst_st="11")
        _write_cgmlst_json(home_a, "S1", "senterica_2", alleles_full)
        bundle_a = Path(export_trace_bundle(home_a, "S1", source_lab="LAB-A")["path"])

        home_b = tmp_path / "lab_b"
        home_b.mkdir()
        _seed_ska_sample(home_b, "S1", _mutate(base_seq, [4000]), mlst_st="11", run_id="b1")
        _write_cgmlst_json(home_b, "S1", "senterica_2", alleles_full)
        _seed_ska_sample(home_b, "S2", _mutate(base_seq, [5000, 12000]), mlst_st="11", run_id="b2")
        _write_cgmlst_json(home_b, "S2", "senterica_2", alleles_full)

        res_col = compare_trace_bundle(home_b, bundle_a, max_snps=50)
        snv_by_id = {m["local_sample_id"]: m for m in res_col["snv_matches"]}
        assert "S1" in snv_by_id and snv_by_id["S1"]["snps"] == 1
        assert "S2" in snv_by_id and snv_by_id["S2"]["snps"] == 2

        # Case B: Query has <80% called cgMLST loci (15/20 = 0.75) -> must NOT drop all SKA2 candidates!
        home_q = tmp_path / "lab_q"
        home_q.mkdir()
        _seed_ska_sample(home_q, "Q_LOWCG", base_seq, mlst_st="11")
        alleles_low = {
            f"LOC_{i:02d}": (None if i <= 5 else i) for i in range(1, 21)
        }
        _write_cgmlst_json(home_q, "Q_LOWCG", "senterica_2", alleles_low)
        bundle_q = Path(export_trace_bundle(home_q, "Q_LOWCG", source_lab="LAB-Q")["path"])

        res_low = compare_trace_bundle(home_b, bundle_q, max_snps=50, prefilter="auto")
        assert res_low["summary"]["prefilter"]["candidates_selected"] == 2
        assert {m["local_sample_id"] for m in res_low["snv_matches"]} == {"S1", "S2"}


class TestWave1Bug5SampleSheetOptionsForwarding:
    def test_sample_sheet_import_forwards_pipeline_and_species_options(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "sheet_home"
        home.mkdir()
        fa = home / "asm" / "SH1.fasta"
        fa.parent.mkdir(parents=True)
        fa.write_text(">c1\nACGTACGT\n", encoding="utf-8")
        xlsx = _xlsx_bytes([["SH1", "Salmonella", "", "", "", str(fa), "", "", ""]])

        captured: list[dict[str, Any]] = []
        monkeypatch.setattr(
            task_engine.DBOS, "start_workflow", lambda wf, p: captured.append(dict(p))
        )
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
            resp = client.post(
                "/api/v1/sample-sheet/import",
                files={
                    "file": (
                        "samples.xlsx",
                        xlsx,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                data={
                    "pipeline": "fast-surveillance",
                    "species_mode": "ani",
                    "species_escalation": "true",
                    "species_mode_max": "sourmash",
                    "taxonomy_validation": "false",
                },
            )
            assert resp.status_code == 200, resp.text
            assert captured
            p = captured[-1]
            assert p.get("pipeline") == "fast-surveillance"
            assert p.get("species_mode") == "ani"
            assert p.get("species_escalation") is True
            assert p.get("species_mode_max") == "sourmash"
            assert p.get("taxonomy_validation") is False

            # Unknown pipeline rejected cleanly with HTTP 400
            bad = client.post(
                "/api/v1/sample-sheet/import",
                files={
                    "file": (
                        "samples.xlsx",
                        xlsx,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                data={"pipeline": "does-not-exist"},
            )
            assert bad.status_code == 400
        finally:
            eng.shutdown_dbos()


class TestWave1Bug6StaleSnvIndexCleanup:
    def test_reingest_gate_failure_clears_stale_address_distances_and_alerts(
        self, tmp_path: Path
    ) -> None:
        if find_ska_binary() is None:
            pytest.skip("ska2 binary not installed in this environment")

        rng = random.Random(20261227)
        base_seq = "".join(rng.choices("ACGT", k=20000))
        home = tmp_path / "snv_home"
        home.mkdir()
        _seed_ska_sample(home, "S1", base_seq, run_id="r1")
        _seed_ska_sample(home, "S2", _mutate(base_seq, [3000, 9000]), run_id="r2")

        store = SnvIndexStore(home / "data" / "snv.sqlite")
        assert len(store.list_alerts(status="open")) == 1
        assert [n["neighbor_id"] for n in store.neighbors_of("S2")] == ["S1"]
        p1_before = store.get_profile("S1")
        assert p1_before is not None and p1_before["snp_address"] != ""

        # S1 is re-analyzed and now FAILS CheckM2 gate!
        ingest_sample_snv(
            home,
            sample_id="S1",
            run_id="r3",
            summary_payload={
                "steps": {
                    "snv": {
                        "status": "skipped_gate",
                        "species_code": "SEN",
                        "species_name": "Salmonella enterica",
                        "skf_path": "",
                        "profile_key": "",
                        "reasons": ["checkm2_contamination_high: 18.00% > 10.00%"],
                    }
                }
            },
        )
        p1 = store.get_profile("S1")
        p2 = store.get_profile("S2")
        assert p1 is not None and p1["snp_address"] == ""
        assert p2 is not None and p2["snp_address"] == "1.1.1.1.1.1.1"
        assert store.neighbors_of("S2") == []
        assert store.list_alerts(status="open") == []


class TestWave1Bug7YamlErrorAndNodeParamValidation:
    def test_malformed_yaml_returns_structured_error_and_invalid_params_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "yaml_home"
        home.mkdir()
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
            r_val = client.post("/api/v1/pipelines/validate", json={"yaml_text": "nodes: ["})
            assert r_val.status_code == 200
            assert r_val.json()["valid"] is False

            r_put = client.put("/api/v1/pipelines/broken-yaml", json={"yaml_text": "nodes: ["})
            assert r_put.status_code == 400
        finally:
            eng.shutdown_dbos()

        # Invalid node parameters must fail validation cleanly without raising ValueError
        for bad_params in (
            ("snv_ska", {"kmer_size": 30}),  # even k-mer
            ("snv_ska", {"kmer_size": 0}),  # out of range
            ("snv_ska", {"kmer_size": "abc"}),  # non-numeric
            ("checkm2_qc", {"checkm2_min_completeness": 150.0}),
            ("species", {"species_mode": "bogus"}),
            ("panel_screens", {"panel_databases": ["nonexistent_db"]}),
        ):
            mod_id, pdict = bad_params
            defn = BUILTIN_PIPELINES["full"].model_copy(
                deep=True, update={"name": "bad-params", "builtin": False}
            )
            for node in defn.nodes:
                if node.module == mod_id:
                    node.params = pdict
            res = validate_pipeline(defn)
            assert res.valid is False, f"expected invalid for {mod_id}={pdict}"


class TestWave1Bug8Checkm2NestedDbPath:
    def test_checkm2_db_path_finds_nested_dmnd_and_rejects_empty_dir(
        self, tmp_path: Path
    ) -> None:
        db_root = tmp_path / "checkm2_db"
        nested = db_root / "CheckM2_database"
        nested.mkdir(parents=True)
        dmnd = nested / "uniref100.KO.1.dmnd"
        dmnd.write_bytes(b"DMND")
        assert run_checkm2_qc._resolve_checkm2_db_path(str(db_root)) == dmnd

        empty = tmp_path / "empty_db"
        empty.mkdir()
        assert run_checkm2_qc._resolve_checkm2_db_path(str(empty)) is None


class TestWave1Bug9SecurityAndBoundaryChecks:
    def test_analyze_pipeline_validation_plan_fingerprinting_and_bundle_id(
        self, tmp_path: Path
    ) -> None:
        # 1) Relative / traversal pipeline path rejected on AnalyzeParams
        with pytest.raises(ValidationError):
            AnalyzeParams(samples=["S1"], pipeline="../evil.yaml")

        # 2) Unsafe bundle_id rejected on TraceBundleManifest
        with pytest.raises(ValidationError):
            TraceBundleManifest(bundle_id="../evil", sample_id="S1")

        # 3) Non-trc_* staged bundle_id resolves cleanly
        home = tmp_path / "trace_home"
        dest = exports_dir(home) / "partner_bundle.bacmap-trace.zip"
        write_trace_bundle(
            dest,
            TraceBundleManifest(bundle_id="LABA-2026-001", sample_id="S1"),
            cgmlst_payload={"scheme": "senterica_2", "alleles": {"L1": 1}},
        )
        assert resolve_exported_bundle(home, "LABA-2026-001") == dest.resolve()

        # 4) PlanService fingerprints absolute .yaml pipeline files against TOCTOU modification
        yaml_file = tmp_path / "my_pipe.yaml"
        yaml_file.write_text(
            pipeline_to_yaml(BUILTIN_PIPELINES["fast-surveillance"]), encoding="utf-8"
        )
        svc = PlanService(engine=None, db_path=tmp_path / "plans.sqlite")
        rec = svc.create(
            [AnalyzeParams(samples=["S1"], pipeline=str(yaml_file))],
            "test pipeline fingerprint",
            "cli:tester",
        )
        assert str(yaml_file) in rec.inputs
        # Mutate YAML file -> confirm must reject with Conflict
        yaml_file.write_text(
            pipeline_to_yaml(BUILTIN_PIPELINES["qc-assembly-only"]), encoding="utf-8"
        )
        with pytest.raises(Conflict):
            svc.confirm(rec.plan_id, rec.version, rec.plan_hash, "cli:tester")

        # 5) MCP plan creation refuses arbitrary host .yaml pipeline paths
        trusted = ProfileSpec(McpProfile.LOCAL_TRUSTED, DataClass.D4, "mcp:local")
        monkey_home = tmp_path / "mcp_home"
        monkey_home.mkdir()
        eng_mcp = eng.DbosTaskEngine(monkey_home)
        try:
            srv = build_server(engine=eng_mcp, profile=trusted, home=monkey_home)
            res = asyncio.run(
                srv.call_tool(
                    "bacmap_create_plan",
                    {
                        "tasks": [
                            {
                                "task_type": "analyze",
                                "samples": ["S1"],
                                "pipeline": str(yaml_file),
                            }
                        ],
                        "rationale": "probe",
                    },
                )
            )
            body = json.loads(res.content[0].text)
            assert "error" in body
        finally:
            eng.shutdown_dbos()
