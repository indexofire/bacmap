"""弹性 analyze 计划（AI 交互步骤省略、白名单工具参数覆盖、clean data 跳过 fastp、
Flye --min-overlap 默认 auto、ONT 头特征识别与混合测序目录配对）回归测试。"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from bacmap.application.plans import PlanService, plan_hash
from bacmap.core.fastq_probe import classify, probe_file
from bacmap.core.pipeline.definitions import (
    PipelineDefinition,
    PipelineEdge,
    PipelineNode,
    validate_pipeline,
)
from bacmap.interfaces.cli import main as cli_main
from bacmap.interfaces.web.app import create_app
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine
from bacmap.tasks.params import (
    AnalyzeParams,
    AnalyzeToolParams,
    FastpToolParams,
    FlyeToolParams,
    ShovillToolParams,
    UnicyclerToolParams,
    engine_params,
    parse_engine_params,
)
from bacmap.tasks.spec import TaskType
from bacmap.workflow.samples_registry import _load_table, register_fastqs_dir


def _make_fastq(
    path: Path,
    read_lengths: list[int],
    *,
    header_fn: Any = None,
) -> None:
    lines: list[str] = []
    for i, length in enumerate(read_lengths):
        header = header_fn(i) if header_fn is not None else f"@read{i}"
        lines.append(header)
        lines.append("A" * length)
        lines.append("+")
        lines.append("I" * length)
    data = "\n".join(lines) + "\n"
    if path.suffix == ".gz":
        path.write_bytes(gzip.compress(data.encode()))
    else:
        path.write_text(data, encoding="utf-8")


class TestAnalyzeParamsOverrides:
    def test_valid_skip_steps_tool_params_and_assumptions(self) -> None:
        task = AnalyzeParams(
            samples=["S1"],
            skip_steps=["qc", "annotation", "qc"],
            tool_params=AnalyzeToolParams(
                shovill=ShovillToolParams(minlen=300, depth=80),
                flye=FlyeToolParams(
                    ont_mode="hq",
                    min_overlap=0,
                    genome_size="5m",
                    iterations=2,
                    meta=True,
                ),
                unicycler=UnicyclerToolParams(mode="bold"),
            ),
            input_assumptions=[
                " 输入短读已是 clean data，跳过 fastp ",
                "Nanopore 已过滤 1kb 以下小片段，Flye 使用默认 min-overlap",
                "输入短读已是 clean data，跳过 fastp",
            ],
        )
        assert task.skip_steps == ["qc", "annotation"]
        assert len(task.input_assumptions) == 2

        dumped = engine_params(task)
        assert dumped["skip_steps"] == ["qc", "annotation"]
        assert dumped["tool_params"]["flye"]["min_overlap"] == 0
        assert dumped["tool_params"]["flye"]["genome_size"] == "5m"
        assert dumped["tool_params"]["flye"]["meta"] is True
        assert dumped["tool_params"]["unicycler"]["mode"] == "bold"
        assert len(dumped["input_assumptions"]) == 2

        parsed = parse_engine_params(TaskType.ANALYZE, dumped)
        assert parsed == dumped

    def test_default_analyze_params_compact_unchanged(self) -> None:
        task = AnalyzeParams(samples=["S1"])
        assert engine_params(task) == {"samples": ["S1"], "annotation": True}
        assert parse_engine_params(TaskType.ANALYZE, {"samples": ["S1"]}) == {
            "samples": ["S1"],
            "annotation": True,
        }

    def test_rejects_core_steps_unknown_flags_and_contradictions(self) -> None:
        for forbidden in ("input_samples", "assembly", "species", "report", "bogus"):
            with pytest.raises(ValidationError):
                AnalyzeParams.model_validate({"samples": ["S1"], "skip_steps": [forbidden]})

        with pytest.raises(ValidationError):
            AnalyzeParams.model_validate(
                {"samples": ["S1"], "tool_params": {"flye": {"extra_args": "; rm -rf /"}}}
            )

        with pytest.raises(ValidationError):
            AnalyzeParams.model_validate(
                {"samples": ["S1"], "tool_params": {"flye": {"min_overlap": 500}}}
            )

        with pytest.raises(ValidationError):
            AnalyzeParams.model_validate(
                {"samples": ["S1"], "tool_params": {"flye": {"genome_size": "5m; id"}}}
            )

        with pytest.raises(ValidationError):
            AnalyzeParams(
                samples=["S1"],
                taxonomy_validation=True,
                skip_steps=["taxonomy_validate"],
            )

        with pytest.raises(ValidationError):
            AnalyzeParams(
                samples=["S1"],
                skip_steps=["qc"],
                tool_params=AnalyzeToolParams(
                    fastp=FastpToolParams(qualified_quality_phred=25)
                ),
            )

    def test_plan_hash_reflects_overrides(self) -> None:
        base = [AnalyzeParams(samples=["S1"])]
        skipped = [AnalyzeParams(samples=["S1"], skip_steps=["qc"])]
        tuned = [
            AnalyzeParams(
                samples=["S1"],
                tool_params=AnalyzeToolParams(flye=FlyeToolParams(min_overlap=3000)),
            )
        ]
        noted = [AnalyzeParams(samples=["S1"], input_assumptions=["clean data"])]
        hashes = {
            plan_hash(base, {}),
            plan_hash(skipped, {}),
            plan_hash(tuned, {}),
            plan_hash(noted, {}),
        }
        assert len(hashes) == 4


class TestPipelineDefinitionsAndEngineRuntime:
    def test_direct_reads_to_assembly_pipeline_and_node_tool_params(self) -> None:
        defn = PipelineDefinition(
            name="clean-data-direct",
            nodes=[
                PipelineNode(id="input_samples", module="input_samples"),
                PipelineNode(
                    id="assembly",
                    module="assembly",
                    params={
                        "shovill_minlen": 300,
                        "shovill_depth": 80,
                        "flye_ont_mode": "corr",
                        "flye_min_overlap": 0,
                        "flye_genome_size": "4.8m",
                        "flye_iterations": 2,
                        "flye_meta": True,
                        "unicycler_mode": "conservative",
                    },
                ),
                PipelineNode(id="species", module="species"),
                PipelineNode(id="report", module="report"),
            ],
            edges=[
                PipelineEdge(
                    source="input_samples",
                    source_port="reads",
                    target="assembly",
                    target_port="reads",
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
            ],
        )
        res = validate_pipeline(defn)
        assert res.valid is True, res.errors
        assert "qc" not in res.enabled_modules
        tools_cfg = res.compiled_config["tools"]
        assert tools_cfg["shovill"] == {"minlen": 300, "depth": 80}
        assert tools_cfg["flye"] == {
            "ont_mode": "corr",
            "min_overlap": 0,
            "genome_size": "4.8m",
            "iterations": 2,
            "meta": True,
        }
        assert tools_cfg["unicycler"] == {"mode": "conservative"}

    def test_prepare_pipeline_runtime_cascades_skips_and_merges_tool_params(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        run_dir = home / "results" / "runs" / "t1"
        run_dir.mkdir(parents=True)
        manifest, mods, env_overrides, req_meta = eng._prepare_pipeline_runtime(
            home,
            run_dir,
            {
                "samples": ["S1"],
                "pipeline": "full",
                "skip_steps": ["qc", "checkm2_qc", "snp", "annotation"],
                "tool_params": {
                    "flye": {"ont_mode": "raw", "min_overlap": 0, "meta": True},
                    "shovill": {"minlen": 400},
                },
                "input_assumptions": ["输入已为 clean data，跳过 fastp"],
            },
            {},
        )
        assert "qc" not in mods
        assert "checkm2_qc" not in mods
        assert "snv_ska" not in mods  # 级联关闭
        assert "snp" not in mods
        assert "recombination" not in mods  # 级联关闭
        assert "annotation" not in mods
        assert env_overrides["BACMAP_ANNOTATION_ENABLED"] == "0"
        assert manifest["compiled_config"]["tools"]["flye"] == {
            "ont_mode": "raw",
            "min_overlap": 0,
            "meta": True,
        }
        assert manifest["compiled_config"]["tools"]["shovill"] == {"minlen": 400}
        assert req_meta["skip_steps"] == ["qc", "checkm2_qc", "snp", "annotation"]
        assert req_meta["input_assumptions"] == ["输入已为 clean data，跳过 fastp"]
        written = json.loads((run_dir / ".bacmap_pipeline.json").read_text(encoding="utf-8"))
        assert written["skip_steps"] == ["qc", "checkm2_qc", "snp", "annotation"]
        assert written["input_assumptions"] == ["输入已为 clean data，跳过 fastp"]


SAMPLES_HEADER = (
    "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum"
)


@pytest.fixture
def wf_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from bacmap.workflow import runner as wf_runner

    monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", tmp_path / "workflows")
    monkeypatch.setattr(wf_runner, "BACMAP_HOME", tmp_path)
    wf_runner.deploy()
    return tmp_path


def _write_samples(home: Path, rows: list[list[str]]) -> None:
    body = "\n".join("\t".join(row) for row in rows)
    (home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        SAMPLES_HEADER + "\n" + body + "\n", encoding="utf-8"
    )


def _dry_with_manifest(
    home: Path,
    targets: list[str],
    manifest: dict[str, Any] | None = None,
):
    from bacmap.workflow import runner as wf_runner

    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")
    env_over: dict[str, str] | None = None
    if manifest is not None:
        mpath = home / "results" / ".test_pipeline_manifest.json"
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        env_over = {"BACMAP_PIPELINE_MANIFEST": str(mpath)}
    return runner.dry_run([*targets, "-p"], env_overrides=env_over)


def _commands(proc: Any, needle: str) -> list[str]:
    return [
        line
        for line in proc.stdout.splitlines()
        if line.startswith("Shell command:") and needle in line
    ]


class TestSnakemakeFlexibleDryRun:
    def test_skip_qc_bypasses_fastp_for_illumina_hybrid_and_snp(self, wf_home: Path) -> None:
        d = wf_home / "reads"
        d.mkdir(parents=True)
        for sid in ("ILL1", "ILL2", "HYB1"):
            (d / f"{sid}_R1.fastq.gz").write_bytes(b"")
            (d / f"{sid}_R2.fastq.gz").write_bytes(b"")
        lr = d / "HYB1_ont.fastq.gz"
        _make_fastq(lr, [4000] * 60)

        _write_samples(
            wf_home,
            [
                ["ILL1", "SAL", str(d / "ILL1_R1.fastq.gz"), str(d / "ILL1_R2.fastq.gz"), "", "", "ILL1", "ilm", ""],
                ["ILL2", "SAL", str(d / "ILL2_R1.fastq.gz"), str(d / "ILL2_R2.fastq.gz"), "", "", "ILL2", "ilm", ""],
                ["HYB1", "VPA", str(d / "HYB1_R1.fastq.gz"), str(d / "HYB1_R2.fastq.gz"), str(lr), "", "HYB1", "ont", ""],
            ],
        )
        manifest = {
            "schema": "bacmap.pipeline_runtime/1",
            "pipeline_name": "full",
            "enabled_modules": [
                "input_samples",
                "assembly",
                "species",
                "mlst",
                "amr",
                "snp",
                "report",
            ],
            "compiled_config": {"annotation": False},
        }
        targets = [
            str(wf_home / "results" / "ILL1" / "report" / "ILL1_summary.json"),
            str(wf_home / "results" / "HYB1" / "report" / "HYB1_summary.json"),
            str(wf_home / "results" / "snp" / "salmonella" / "snp_summary.json"),
        ]
        proc = _dry_with_manifest(wf_home, targets, manifest)
        assert proc.returncode == 0, proc.stderr[-1200:]
        assert "qc_fastp" not in proc.stdout
        assert "_clean_R1.fastq.gz" not in proc.stdout

        shovill_cmds = _commands(proc, "shovill ")
        assert shovill_cmds and str(d / "ILL1_R1.fastq.gz") in shovill_cmds[0]
        unicycler_cmds = _commands(proc, "unicycler ")
        assert unicycler_cmds and str(d / "HYB1_R1.fastq.gz") in unicycler_cmds[0]
        bwa_cmds = _commands(proc, "bwa mem ")
        assert any(str(d / "ILL1_R1.fastq.gz") in cmd for cmd in bwa_cmds)
        assert any(str(d / "ILL2_R1.fastq.gz") in cmd for cmd in bwa_cmds)

    def test_flye_defaults_to_auto_min_overlap_and_honors_overrides(
        self, wf_home: Path
    ) -> None:
        d = wf_home / "ont"
        d.mkdir(parents=True)
        lr = d / "ONT1.fastq.gz"
        _make_fastq(lr, [3500] * 60)
        _write_samples(
            wf_home,
            [["ONT1", "VPA", "", "", str(lr), "", "ONT1", "ont", ""]],
        )
        target = [str(wf_home / "results" / "ONT1" / "report" / "ONT1_summary.json")]

        # 1) 默认不传 --min-overlap（Flye 自动 [auto]）
        proc_default = _dry_with_manifest(wf_home, target)
        assert proc_default.returncode == 0, proc_default.stderr[-1000:]
        cmd_default = _commands(proc_default, "flye ")[0]
        assert "flye --nano-hq" in cmd_default
        assert "--min-overlap" not in cmd_default
        assert "--genome-size" not in cmd_default
        assert "--meta" not in cmd_default

        # 2) 显式工具参数覆盖（ont_mode=raw, min_overlap=3000, genome_size=4.8m, iterations=2, meta=True）
        manifest_explicit = {
            "schema": "bacmap.pipeline_runtime/1",
            "pipeline_name": "qc-assembly-only",
            "enabled_modules": ["input_samples", "assembly", "species", "report"],
            "compiled_config": {
                "annotation": False,
                "tools": {
                    "flye": {
                        "ont_mode": "raw",
                        "min_overlap": 3000,
                        "genome_size": "4.8m",
                        "iterations": 2,
                        "meta": True,
                    }
                },
            },
        }
        proc_explicit = _dry_with_manifest(wf_home, target, manifest_explicit)
        assert proc_explicit.returncode == 0, proc_explicit.stderr[-1000:]
        cmd_explicit = _commands(proc_explicit, "flye ")[0]
        assert "flye --nano-raw" in cmd_explicit
        assert "--min-overlap 3000" in cmd_explicit
        assert "--genome-size 4.8m" in cmd_explicit
        assert "--iterations 2" in cmd_explicit
        assert "--meta" in cmd_explicit

        # 3) 即使 config.local.yaml 遗留 tools.flye.minlen=2000，任务传 min_overlap=0 仍恢复 [auto]
        local_cfg = wf_home / "workflows" / "bacmap" / "config" / "config.local.yaml"
        local_cfg.write_text("tools:\n  flye:\n    minlen: 2000\n", encoding="utf-8")
        manifest_reset = {
            "schema": "bacmap.pipeline_runtime/1",
            "pipeline_name": "qc-assembly-only",
            "enabled_modules": ["input_samples", "assembly", "species", "report"],
            "compiled_config": {
                "annotation": False,
                "tools": {"flye": {"min_overlap": 0}},
            },
        }
        proc_reset = _dry_with_manifest(wf_home, target, manifest_reset)
        assert proc_reset.returncode == 0, proc_reset.stderr[-1000:]
        cmd_reset = _commands(proc_reset, "flye ")[0]
        assert "--min-overlap" not in cmd_reset

    def test_fastp_shovill_unicycler_tool_overrides(self, wf_home: Path) -> None:
        d = wf_home / "mix"
        d.mkdir(parents=True)
        for sid in ("S_ILM", "S_HYB"):
            (d / f"{sid}_R1.fastq.gz").write_bytes(b"")
            (d / f"{sid}_R2.fastq.gz").write_bytes(b"")
        lr = d / "S_HYB.fastq.gz"
        _make_fastq(lr, [4000] * 60)
        _write_samples(
            wf_home,
            [
                ["S_ILM", "VPA", str(d / "S_ILM_R1.fastq.gz"), str(d / "S_ILM_R2.fastq.gz"), "", "", "S_ILM", "ilm", ""],
                ["S_HYB", "VPA", str(d / "S_HYB_R1.fastq.gz"), str(d / "S_HYB_R2.fastq.gz"), str(lr), "", "S_HYB", "ont", ""],
            ],
        )
        manifest = {
            "schema": "bacmap.pipeline_runtime/1",
            "pipeline_name": "qc-assembly-only",
            "enabled_modules": ["input_samples", "qc", "assembly", "species", "report"],
            "compiled_config": {
                "annotation": False,
                "tools": {
                    "fastp": {
                        "qualified_quality_phred": 25,
                        "length_required": 75,
                        "detect_adapter_for_pe": False,
                    },
                    "shovill": {"minlen": 300, "depth": 80},
                    "unicycler": {"mode": "bold"},
                },
            },
        }
        targets = [
            str(wf_home / "results" / "S_ILM" / "report" / "S_ILM_summary.json"),
            str(wf_home / "results" / "S_HYB" / "report" / "S_HYB_summary.json"),
        ]
        proc = _dry_with_manifest(wf_home, targets, manifest)
        assert proc.returncode == 0, proc.stderr[-1000:]
        fastp_cmd = _commands(proc, "fastp ")[0]
        assert "--qualified_quality_phred 25" in fastp_cmd
        assert "--length_required 75" in fastp_cmd
        assert "--detect_adapter_for_pe" not in fastp_cmd
        shovill_cmd = _commands(proc, "shovill ")[0]
        assert "--minlen 300" in shovill_cmd
        assert "--depth 80" in shovill_cmd
        unicycler_cmd = _commands(proc, "unicycler ")[0]
        assert "--mode bold" in unicycler_cmd


class TestOntProbeAndHybridPairing:
    def test_prefiltered_ont_with_uuid_header_not_misclassified_as_hifi(
        self, tmp_path: Path
    ) -> None:
        fq = tmp_path / "ont_filtered_1kb.fastq.gz"
        # 典型过滤 <1kb 后的 ONT R10.4.1：中位 8kb、P10 >= 1200，带 ONT UUID/runid 头
        _make_fastq(
            fq,
            [1200, 3500, 6000, 8000, 9500, 12000, 15000] * 12,
            header_fn=lambda i: (
                f"@12345678-1234-4123-8123-{i:012x} runid=abc ch=12 start_time=2026-01-01T00:00:00Z"
            ),
        )
        probe = probe_file(fq)
        assert probe.header_hint == "nanopore"
        assert classify(probe) == "nanopore"

    def test_prefiltered_ont_without_headers_broad_distribution_is_nanopore(
        self, tmp_path: Path
    ) -> None:
        fq = tmp_path / "ont_stripped.fastq"
        # 无 ONT 头，但分布极宽（P10=1200, median=7000, P90=20000，P90/P10 > 4）
        _make_fastq(
            fq,
            [1200, 1500, 3000, 7000, 11000, 16000, 20000, 25000] * 10,
        )
        assert classify(probe_file(fq)) == "nanopore"

    def test_pacbio_hifi_ccs_header_classified_correctly(self, tmp_path: Path) -> None:
        fq = tmp_path / "hifi.fastq"
        _make_fastq(
            fq,
            [12000, 15000, 14000, 16000] * 20,
            header_fn=lambda i: f"@m64011_200501_123456/{i + 1}/ccs rq=0.999",
        )
        probe = probe_file(fq)
        assert probe.header_hint == "pacbio_hifi"
        assert classify(probe) == "pacbio_hifi"

    def test_register_fastqs_dir_merges_common_hybrid_suffixes(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        (home / "workflows" / "bacmap" / "config").mkdir(parents=True)
        fq_dir = tmp_path / "batch"
        fq_dir.mkdir()
        # 混合样本：S1_R1/R2 + S1_ont
        _make_fastq(fq_dir / "S1_R1.fastq.gz", [150] * 80)
        _make_fastq(fq_dir / "S1_R2.fastq.gz", [150] * 80)
        _make_fastq(fq_dir / "S1_ont.fastq.gz", [4000] * 60)
        # 独立纯长读样本：SOLO_ont（无 SOLO 短读，应保留为独立长读行）
        _make_fastq(fq_dir / "SOLO_ont.fastq.gz", [3500] * 60)

        res = register_fastqs_dir(home, fq_dir, species="ECO")
        assert set(res["samples"]) == {"S1", "SOLO_ont"}

        _, header, rows = _load_table(home)
        by_id = {r[header.index("sample")]: r for r in rows}
        assert by_id["S1"][header.index("R1")].endswith("S1_R1.fastq.gz")
        assert by_id["S1"][header.index("R2")].endswith("S1_R2.fastq.gz")
        assert by_id["S1"][header.index("longread")].endswith("S1_ont.fastq.gz")
        assert by_id["SOLO_ont"][header.index("R1")] == ""
        assert by_id["SOLO_ont"][header.index("longread")].endswith("SOLO_ont.fastq.gz")


class TestAiPlanWebAndCliSurfaces:
    def test_chat_plan_tooling_creates_and_confirms_flexible_analyze_plan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from bacmap.agent.llm.chat import _PlanTooling

        home = tmp_path / "home"
        home.mkdir()
        captured: list[dict[str, Any]] = []
        monkeypatch.setattr(
            task_engine.DBOS, "start_workflow", lambda wf, p: captured.append(dict(p))
        )
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            plans = PlanService(engine, home / "tasks.sqlite")
            side: list[Any] = []
            actor = SimpleNamespace(
                username="analyst1",
                role="analyst",
                can_read_all=True,
                can_confirm_plans=True,
            )
            tooling = _PlanTooling(plans, engine, actor, side)
            task = AnalyzeParams(
                samples=["S1"],
                skip_steps=["qc"],
                tool_params=AnalyzeToolParams(
                    flye=FlyeToolParams(ont_mode="hq", min_overlap=0)
                ),
                input_assumptions=[
                    "短读数据已为 clean data，跳过 fastp",
                    "Nanopore 已过滤 <1kb，Flye 使用默认 min-overlap",
                ],
            )
            raw_reply = tooling.create_plan([task], rationale="按用户数据前提省略 fastp 并使用 Flye 默认 overlap")
            card = json.loads(raw_reply)
            assert card["state"] == "awaiting_confirmation"
            assert card["tasks"][0]["skip_steps"] == ["qc"]
            assert card["tasks"][0]["tool_params"]["flye"]["min_overlap"] == 0
            assert len(card["tasks"][0]["input_assumptions"]) == 2
            assert any(ev.name == "bacmap.plan_card" for ev in side)

            # 人工确认后参数完整流入任务引擎
            confirmed = plans.confirm(
                card["plan_id"], card["version"], card["plan_hash"], "web:analyst1"
            )
            assert confirmed.state.value == "submitted"
            assert captured
            submitted = captured[-1]
            assert submitted["skip_steps"] == ["qc"]
            assert submitted["tool_params"] == {"flye": {"ont_mode": "hq", "min_overlap": 0}}
            assert submitted["input_assumptions"] == [
                "短读数据已为 clean data，跳过 fastp",
                "Nanopore 已过滤 <1kb，Flye 使用默认 min-overlap",
            ]
        finally:
            eng.shutdown_dbos()

    def test_web_api_and_cli_accept_flexible_analyze_options(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        captured: list[dict[str, Any]] = []
        monkeypatch.setattr(
            task_engine.DBOS, "start_workflow", lambda wf, p: captured.append(dict(p))
        )
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
            r_ok = client.post(
                "/api/v1/tasks",
                json={
                    "task_type": "analyze",
                    "samples": ["SAM-001"],
                    "skip_steps": ["qc", "annotation"],
                    "tool_params": {"flye": {"ont_mode": "hq", "min_overlap": 0}},
                    "input_assumptions": ["clean data"],
                },
            )
            assert r_ok.status_code == 200, r_ok.text
            assert captured[-1]["skip_steps"] == ["qc", "annotation"]
            assert captured[-1]["tool_params"] == {"flye": {"ont_mode": "hq", "min_overlap": 0}}
            assert captured[-1]["input_assumptions"] == ["clean data"]

            # 禁止跳过核心步骤
            r_bad_skip = client.post(
                "/api/v1/tasks",
                json={
                    "task_type": "analyze",
                    "samples": ["SAM-001"],
                    "skip_steps": ["assembly"],
                },
            )
            assert r_bad_skip.status_code == 400

            # 禁止非 analyze 携带 skip_steps
            r_bad_type = client.post(
                "/api/v1/tasks",
                json={
                    "task_type": "curate",
                    "skip_steps": ["qc"],
                },
            )
            assert r_bad_type.status_code == 400

            # CLI 提交路径同样支持 --skip-steps / --tool-params / --assumption
            monkeypatch.setattr(cli_main, "_engine", lambda _home: engine)
            rc = cli_main.main(
                [
                    "task",
                    "submit",
                    "--type",
                    "analyze",
                    "--samples",
                    "SAM-002",
                    "--skip-steps",
                    "qc,snp",
                    "--tool-params",
                    '{"flye":{"min_overlap":0,"ont_mode":"raw"}}',
                    "--assumption",
                    "clean data",
                    "--home",
                    str(home),
                    "--json",
                ]
            )
            assert rc in (0, None)
            assert captured[-1]["skip_steps"] == ["qc", "snp"]
            assert captured[-1]["tool_params"] == {"flye": {"min_overlap": 0, "ont_mode": "raw"}}
            assert captured[-1]["input_assumptions"] == ["clean data"]
        finally:
            eng.shutdown_dbos()
