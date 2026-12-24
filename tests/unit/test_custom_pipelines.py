"""可定制 analyze Snakemake 分析流程（CLI YAML / 本地自定义 .smk / Web 拖拽编排）回归测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.core.pipeline.definitions import (
    BUILTIN_PIPELINES,
    PipelineDefinition,
    PipelineEdge,
    PipelineNode,
    pipeline_from_yaml,
    pipeline_to_yaml,
    validate_pipeline,
)
from bacmap.interfaces.cli import main as cli_main
from bacmap.interfaces.web.app import create_app
from bacmap.store.pipelines import (
    build_runtime_manifest,
    custom_rules_dir,
    delete_pipeline,
    get_default_pipeline_name,
    list_pipelines,
    module_catalog_for,
    resolve_pipeline,
    save_pipeline,
    set_default_pipeline,
)
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine


class TestPipelineDefinitionsAndValidator:
    def test_builtin_presets_validate_and_roundtrip_yaml(self) -> None:
        assert set(BUILTIN_PIPELINES.keys()) == {"full", "fast-surveillance", "qc-assembly-only"}
        for name, preset in BUILTIN_PIPELINES.items():
            res = validate_pipeline(preset)
            assert res.valid is True, f"{name}: {res.errors}"
            assert "report" in res.enabled_modules

            yaml_text = pipeline_to_yaml(preset)
            parsed = pipeline_from_yaml(yaml_text, name_override=f"{name}-copy")
            res2 = validate_pipeline(parsed)
            assert res2.valid is True, res2.errors
            assert res2.enabled_modules == res.enabled_modules

        fast_val = validate_pipeline(BUILTIN_PIPELINES["fast-surveillance"])
        assert fast_val.compiled_config["annotation"] is False
        assert fast_val.compiled_config["snv_ska_enabled"] is True
        assert "snp" not in fast_val.enabled_modules

        qc_val = validate_pipeline(BUILTIN_PIPELINES["qc-assembly-only"])
        assert qc_val.compiled_config["annotation"] is False
        assert qc_val.compiled_config["snv_ska_enabled"] is False
        assert qc_val.compiled_config["snv_enabled"] is True

    def test_dag_validator_rejects_cycles_port_mismatches_and_missing_inputs(self) -> None:
        # 1) Incompatible port type: input_samples.reads (reads) -> species.contigs (contigs)
        bad_port = PipelineDefinition(
            name="bad-port",
            nodes=[
                PipelineNode(id="input_samples", module="input_samples"),
                PipelineNode(id="assembly", module="assembly"),
                PipelineNode(id="species", module="species"),
                PipelineNode(id="report", module="report"),
            ],
            edges=[
                PipelineEdge(
                    source="input_samples",
                    source_port="contigs",
                    target="assembly",
                    target_port="contigs",
                ),
                PipelineEdge(
                    source="input_samples",
                    source_port="reads",
                    target="species",
                    target_port="contigs",
                ),
                PipelineEdge(
                    source="species",
                    source_port="species_id",
                    target="report",
                    target_port="artifacts",
                ),
            ],
        )
        res_port = validate_pipeline(bad_port)
        assert res_port.valid is False
        assert any("incompatible port connection" in e for e in res_port.errors)

        # 2) Missing required checkm2 gate port on snv_ska
        missing_gate = BUILTIN_PIPELINES["qc-assembly-only"].model_copy(
            deep=True, update={"name": "no-checkm2-edge", "builtin": False}
        )
        missing_gate.nodes.append(PipelineNode(id="snv_ska", module="snv_ska"))
        missing_gate.edges.extend(
            [
                PipelineEdge(
                    source="assembly", source_port="contigs", target="snv_ska", target_port="contigs"
                ),
                PipelineEdge(
                    source="species",
                    source_port="species_id",
                    target="snv_ska",
                    target_port="species_id",
                ),
                PipelineEdge(
                    source="snv_ska",
                    source_port="snv_skf",
                    target="report",
                    target_port="artifacts",
                ),
            ]
        )
        res_missing = validate_pipeline(missing_gate)
        assert res_missing.valid is False
        assert any("port 'checkm2'" in e for e in res_missing.errors)

        # 3) Cycle detection
        cyclic = PipelineDefinition(
            name="cyclic",
            nodes=[
                PipelineNode(id="input_samples", module="input_samples"),
                PipelineNode(id="assembly", module="assembly"),
                PipelineNode(id="species", module="species"),
                PipelineNode(id="report", module="report"),
            ],
            edges=[
                PipelineEdge(
                    source="input_samples",
                    source_port="contigs",
                    target="assembly",
                    target_port="contigs",
                ),
                PipelineEdge(
                    source="assembly",
                    source_port="contigs",
                    target="species",
                    target_port="contigs",
                ),
                PipelineEdge(
                    source="species",
                    source_port="species_id",
                    target="report",
                    target_port="artifacts",
                ),
                # Reverse edge via assembly optional contigs port creates a cycle? Use self-loop
                PipelineEdge(
                    source="species",
                    source_port="species_id",
                    target="species",
                    target_port="contigs",
                ),
            ],
        )
        res_cyc = validate_pipeline(cyclic)
        assert res_cyc.valid is False
        assert any("self-loop" in e for e in res_cyc.errors)


class TestCustomSmkAndPipelineStore:
    def test_custom_smk_scanner_and_pipeline_store_crud(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        cdir = custom_rules_dir(home)
        cdir.mkdir(parents=True)

        # Valid local custom .smk module
        (cdir / "demo_metric.smk").write_text(
            'rule demo_metric:\n'
            '    input:\n'
            '        contigs=str(WORKDIR) + "/{sample}/assembly/{sample}.fasta"\n'
            '    output:\n'
            '        out=str(WORKDIR) + "/{sample}/custom/demo_metric.json"\n'
            '    shell:\n'
            '        "mkdir -p $(dirname {output.out}) && echo \'{}\' > {output.out}"\n',
            encoding="utf-8",
        )
        (cdir / "demo_metric.module.yaml").write_text(
            "id: custom:demo_metric\n"
            "label: 自定义指标\n"
            "description: 本地自定义 Snakemake 规则示例\n"
            "smk_file: demo_metric.smk\n"
            "target_template: '{workdir}/{sample}/custom/demo_metric.json'\n"
            "inputs:\n"
            "  - name: contigs\n"
            "    port_type: contigs\n"
            "    label: Contigs\n"
            "outputs:\n"
            "  - name: metric\n"
            "    port_type: custom_artifact\n"
            "    label: 指标 JSON\n",
            encoding="utf-8",
        )
        # Malicious traversal module must be silently ignored
        (cdir / "evil.module.yaml").write_text(
            "id: custom:evil\nsmk_file: ../outside.smk\ntarget_template: /etc/passwd\n",
            encoding="utf-8",
        )

        catalog = module_catalog_for(home)
        assert "custom:demo_metric" in catalog
        assert "custom:evil" not in catalog

        # Build custom pipeline using custom:demo_metric and save it
        base = BUILTIN_PIPELINES["qc-assembly-only"].model_copy(
            deep=True, update={"name": "my-custom", "title": "带自定义规则流程", "builtin": False}
        )
        base.nodes.append(PipelineNode(id="demo_metric", module="custom:demo_metric", x=820, y=420))
        base.edges.extend(
            [
                PipelineEdge(
                    source="assembly",
                    source_port="contigs",
                    target="demo_metric",
                    target_port="contigs",
                ),
                PipelineEdge(
                    source="demo_metric",
                    source_port="metric",
                    target="report",
                    target_port="artifacts",
                ),
            ]
        )
        saved, val = save_pipeline(home, base)
        assert saved.name == "my-custom"
        assert val.valid is True
        assert val.custom_smk_files == ["custom_rules/demo_metric.smk"]
        assert val.custom_targets == {
            "custom:demo_metric": "{workdir}/{sample}/custom/demo_metric.json"
        }

        # Cannot overwrite or delete built-in presets
        with pytest.raises(ValueError, match="built-in"):
            save_pipeline(home, BUILTIN_PIPELINES["full"])
        with pytest.raises(ValueError, match="built-in"):
            delete_pipeline(home, "full")

        # Set default and prevent deleting active default
        assert set_default_pipeline(home, "my-custom") == "my-custom"
        assert get_default_pipeline_name(home) == "my-custom"
        with pytest.raises(ValueError, match="active default"):
            delete_pipeline(home, "my-custom")

        # Resolve from local YAML path
        ext_yaml = tmp_path / "external.yaml"
        ext_yaml.write_text(pipeline_to_yaml(saved), encoding="utf-8")
        r_defn, r_val = resolve_pipeline(home, str(ext_yaml))
        assert r_defn.name == "my-custom" and r_val.valid is True

        # Switch default back and delete custom template
        set_default_pipeline(home, "full")
        assert delete_pipeline(home, "my-custom") is True
        assert not any(row["name"] == "my-custom" for row in list_pipelines(home))


class TestSnakemakeDynamicPipelineDag:
    def test_snakemake_dry_run_prunes_modules_and_includes_custom_smk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bacmap.workflow import runner as wf_runner

        home = tmp_path / "home"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        monkeypatch.delenv("BACMAP_TAXONOMY_VALIDATION", raising=False)
        deployed = wf_runner.deploy()

        asm = home / "gs" / "P1"
        asm.mkdir(parents=True)
        (asm / "P1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "P1\tSalmonella\t\t\t\tgs/P1/P1.fasta\n",
            encoding="utf-8",
        )
        runner = wf_runner.WorkflowRunner(deployed_dir=deployed)
        target = [str(home / "results" / "P1" / "report" / "P1_summary.json")]

        # 1) qc-assembly-only excludes mlst, amrfinderplus, gspec_typing, annotation, snv_ska_build
        m_qc = build_runtime_manifest(home, "qc-assembly-only")
        p_qc = tmp_path / "qc_manifest.json"
        p_qc.write_text(json.dumps(m_qc), encoding="utf-8")
        dr_qc = runner.dry_run(target, env_overrides={"BACMAP_PIPELINE_MANIFEST": str(p_qc)})
        out_qc = dr_qc.stdout + dr_qc.stderr
        assert dr_qc.returncode == 0, out_qc[-1500:]
        assert "species_identify" in out_qc
        assert "checkm2_qc" in out_qc
        assert "rule snv_ska_build" not in out_qc
        assert "rule mlst" not in out_qc
        assert "rule amrfinderplus" not in out_qc
        assert "rule annotate" not in out_qc

        # 2) fast-surveillance includes mlst & snv_ska_build, excludes Bakta annotation
        m_fast = build_runtime_manifest(home, "fast-surveillance")
        p_fast = tmp_path / "fast_manifest.json"
        p_fast.write_text(json.dumps(m_fast), encoding="utf-8")
        dr_fast = runner.dry_run(target, env_overrides={"BACMAP_PIPELINE_MANIFEST": str(p_fast)})
        out_fast = dr_fast.stdout + dr_fast.stderr
        assert dr_fast.returncode == 0, out_fast[-1500:]
        assert "snv_ska_build" in out_fast
        assert "mlst" in out_fast
        assert "rule annotate" not in out_fast

        # 3) Custom local .smk rule dynamically included and scheduled in Snakemake DAG!
        cdir = custom_rules_dir(home)
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "demo_metric.smk").write_text(
            'rule demo_metric:\n'
            '    input:\n'
            '        contigs=str(WORKDIR) + "/{sample}/assembly/{sample}.fasta"\n'
            '    output:\n'
            '        out=str(WORKDIR) + "/{sample}/custom/demo_metric.json"\n'
            '    shell:\n'
            '        "mkdir -p $(dirname {output.out}) && echo ok > {output.out}"\n',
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
        dr_cust = runner.dry_run(target, env_overrides={"BACMAP_PIPELINE_MANIFEST": str(p_cust)})
        out_cust = dr_cust.stdout + dr_cust.stderr
        assert dr_cust.returncode == 0, out_cust[-1500:]
        assert "demo_metric" in out_cust


class TestPipelineCliWebAndFrontendContracts:
    def test_cli_pipeline_management_workflow(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        home = tmp_path / "cli_home"
        home.mkdir()

        # Help prints cleanly without exiting non-zero
        cli_main.main(["pipeline"])
        assert "apply" in capsys.readouterr().out

        # List & modules
        cli_main.main(["pipeline", "list", "--home", str(home), "--json"])
        ls = json.loads(capsys.readouterr().out)
        assert ls["default"] == "full"
        assert ls["total"] == 3

        cli_main.main(["pipeline", "modules", "--home", str(home), "--json"])
        mods = json.loads(capsys.readouterr().out)
        assert mods["total"] >= 17

        # Export -> modify -> apply --set-default -> validate -> show -> delete
        out_yaml = tmp_path / "fast_copy.yaml"
        cli_main.main(["pipeline", "export", "fast-surveillance", "-o", str(out_yaml), "--home", str(home)])
        capsys.readouterr()
        assert out_yaml.is_file()

        cli_main.main(
            [
                "pipeline",
                "apply",
                str(out_yaml),
                "--name",
                "lab-fast",
                "--set-default",
                "--home",
                str(home),
                "--json",
            ]
        )
        applied = json.loads(capsys.readouterr().out)
        assert applied["name"] == "lab-fast"
        assert applied["is_default"] is True

        cli_main.main(["pipeline", "validate", "lab-fast", "--home", str(home), "--json"])
        v_out = json.loads(capsys.readouterr().out)
        assert v_out["valid"] is True

        cli_main.main(["pipeline", "set-default", "full", "--home", str(home), "--json"])
        assert json.loads(capsys.readouterr().out)["default"] == "full"

        cli_main.main(["pipeline", "delete", "lab-fast", "--home", str(home), "--json"])
        assert json.loads(capsys.readouterr().out)["deleted"] == "lab-fast"

    def test_web_api_pipelines_crud_default_and_task_submit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "web_home"
        home.mkdir()
        captured: list[dict[str, Any]] = []
        monkeypatch.setattr(
            task_engine.DBOS, "start_workflow", lambda wf, p: captured.append(dict(p))
        )
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")

            r_mods = client.get("/api/v1/pipelines/modules")
            assert r_mods.status_code == 200
            assert r_mods.json()["total"] >= 17

            r_list = client.get("/api/v1/pipelines")
            assert r_list.status_code == 200
            assert r_list.json()["default"] == "full"

            r_get = client.get("/api/v1/pipelines/fast-surveillance")
            assert r_get.status_code == 200
            fast_body = r_get.json()
            assert fast_body["validation"]["valid"] is True

            # Validate an edited graph
            r_val = client.post(
                "/api/v1/pipelines/validate",
                json={
                    "name": "draft-1",
                    "nodes": fast_body["pipeline"]["nodes"],
                    "edges": fast_body["pipeline"]["edges"],
                },
            )
            assert r_val.status_code == 200
            assert r_val.json()["valid"] is True

            # Save custom template and mark as default
            r_put = client.put(
                "/api/v1/pipelines/web-fast",
                json={
                    "title": "Web 拖拽自定义流程",
                    "description": "管理员后台拖拽保存",
                    "nodes": fast_body["pipeline"]["nodes"],
                    "edges": fast_body["pipeline"]["edges"],
                    "set_default": True,
                },
            )
            assert r_put.status_code == 200, r_put.text
            assert r_put.json()["is_default"] is True

            # Submit analyze task choosing explicit pipeline template
            r_task = client.post(
                "/api/v1/tasks",
                json={
                    "task_type": "analyze",
                    "samples": ["SAM-001"],
                    "pipeline": "web-fast",
                },
            )
            assert r_task.status_code == 200, r_task.text
            assert captured and captured[-1]["pipeline"] == "web-fast"

            # Unknown pipeline template rejected with 400
            r_bad_task = client.post(
                "/api/v1/tasks",
                json={
                    "task_type": "analyze",
                    "samples": ["SAM-001"],
                    "pipeline": "no-such-pipeline",
                },
            )
            assert r_bad_task.status_code == 400

            # Reset default and delete custom template
            assert client.post("/api/v1/pipelines/full/default").status_code == 200
            assert client.delete("/api/v1/pipelines/web-fast").status_code == 200
            assert client.get("/api/v1/pipelines/web-fast").status_code == 404
        finally:
            eng.shutdown_dbos()

    def test_frontend_pipeline_editor_and_task_drawer_wiring(self) -> None:
        root = Path(__file__).resolve().parents[2]
        view = (root / "frontend" / "src" / "views" / "AdminPipelinesView.vue").read_text(
            encoding="utf-8"
        )
        assert "onPaletteDragStart" in view
        assert "onCanvasDrop" in view
        assert "onOutputPortPointerDown" in view
        assert "onInputPortPointerUp" in view
        assert "setDefaultPipeline" in view

        router_src = (root / "frontend" / "src" / "router.ts").read_text(encoding="utf-8")
        assert "/admin/pipelines" in router_src
        drawer_src = (root / "frontend" / "src" / "components" / "TaskDrawer.vue").read_text(
            encoding="utf-8"
        )
        assert "task-pipeline-template" in drawer_src
        assert "payload.pipeline" in drawer_src

        # Compiled static console bundle includes the new AdminPipelinesView chunk
        assets = list((root / "src/bacmap/interfaces/web/static/console/assets").glob("AdminPipelinesView-*.js"))
        assert assets, "AdminPipelinesView must be built into static/console/assets"
