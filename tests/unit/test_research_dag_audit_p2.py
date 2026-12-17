"""Regression tests for review 16 (research DAG/reporting P1/P2 findings)."""

from __future__ import annotations

import argparse
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from bacmap.research import figure_checks, phylo, render, report_dag, reporting
from bacmap.research.dag import (
    DagValidationError,
    ResearchDag,
    dag_problems,
)
from bacmap.research.dagstore import DagStore
from bacmap.research.models import (
    AnalysisSession,
    ResearchProfile,
    SessionStatus,
    StatResult,
)
from bacmap.research.operators import get_operator, unregister
from bacmap.research.operators.spec import (
    OperatorContext,
    OperatorError,
    PortType,
    SandboxRequest,
    SandboxResult,
    operator,
)
from bacmap.research.packages import ResearchPackageService
from bacmap.research.service import ResearchObjectService
from bacmap.research.store import ResearchObjectStore, ResearchStore
from bacmap.tasks.engine import dag_engine

STAT = StatResult(
    session_id="",
    table={
        "gene_pos_resistant": 3,
        "gene_pos_susceptible": 0,
        "gene_neg_resistant": 0,
        "gene_neg_susceptible": 2,
    },
    odds_ratio=35.0,
    ci_low=0.5,
    ci_high=2435.69,
    p_value=0.1,
    n=5,
    diagnostics=["zero cell(s): Haldane-Anscombe 0.5 correction applied to OR/CI"],
)


def _dag(nodes: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": "bacmap.research.dag/1",
        "nodes": nodes,
    }
    payload.update(overrides)
    return payload


def _operator_context(
    tmp_path: Path,
    *,
    params: dict[str, Any],
    inputs: dict[str, Any] | None = None,
    input_artifacts: dict[str, str] | None = None,
    task_id: str = "t1",
    node_id: str = "n1",
    runner: Any = None,
) -> OperatorContext:
    return OperatorContext(
        home=tmp_path,
        task_id=task_id,
        node_id=node_id,
        params=params,
        inputs=inputs or {},
        input_artifacts=input_artifacts or {},
        workdir=tmp_path / "work",
        runner=runner,
    )


def _table_input() -> dict[str, Any]:
    return {
        "run_id": "run-1",
        "gene": "blaCTX-M",
        "test_name": "meropenem",
        "stat": STAT.model_dump(mode="json"),
    }


# ---------------------------------------------------------------------------
# P0: submission package data boundary / session check on historical zip
# ---------------------------------------------------------------------------


def test_package_rejects_d3_session_and_historical_zip(tmp_path: Path) -> None:
    objects = ResearchObjectService(tmp_path)
    study = objects.create_study("D2 study with D3 session", "KPN", 2, "t")
    with ResearchStore(tmp_path) as store:
        store.create_session(
            session_id="rs-d3",
            run_id="run-1",
            gene="g",
            test_name="t",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.COMPLETE_TEST,
            data_class=3,
            created_by="t",
            study_id=study.study_id,
        )
    out = tmp_path / "package"
    with pytest.raises(ValueError, match="exceeds D2"):
        reporting.build_submission_package(tmp_path, study.study_id, out)
    assert not out.exists()
    packages = ResearchPackageService(tmp_path)
    with pytest.raises(ValueError, match="exceeds D2"):
        packages.build(study.study_id, actor="web")

    # 历史包目录/记录也不能绕过：下载时重新检查 study 内会话的 data_class。
    from bacmap.research.models import SubmissionPackageRecord

    fake_dir = tmp_path / "research" / "packages" / study.study_id / "pkg-historical"
    fake_dir.mkdir(parents=True)
    record = SubmissionPackageRecord(
        package_id="pkg-historical",
        study_id=study.study_id,
        path=str(fake_dir),
        created_at="2026-01-01T00:00:00+00:00",
        created_by="web",
        label="",
        manifest_sha256="0" * 64,
        n_files=0,
        blockers=[],
    )
    with pytest.raises(ValueError, match=r"session rs-d3.*exceeds D2"):
        packages.zip_path(record)


def test_package_rejects_claim_evidence_linked_to_d3_session(tmp_path: Path) -> None:
    objects = ResearchObjectService(tmp_path)
    study = objects.create_study("D2 study", "KPN", 2, "t")
    with ResearchStore(tmp_path) as store:
        store.create_session(
            session_id="rs-d3-other",
            run_id="run-1",
            gene="g",
            test_name="t",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.COMPLETE_TEST,
            data_class=3,
            created_by="t",
        )
    from bacmap.research.models import ClaimType, EvidenceLevel

    with ResearchObjectStore(tmp_path) as store:
        store.create_claim(
            study.study_id,
            ClaimType.OBSERVATION,
            "linked D3 evidence",
            EvidenceLevel.E1,
            {"session_id": "rs-d3-other"},
            "t",
        )
    with pytest.raises(ValueError, match=r"references session rs-d3-other.*exceeds D2"):
        reporting.build_submission_package(tmp_path, study.study_id, tmp_path / "out")


# ---------------------------------------------------------------------------
# P1: figure.forest renders a forest plot and is task-independent
# ---------------------------------------------------------------------------


def test_figure_forest_uses_forest_renderer_and_is_deterministic(tmp_path: Path) -> None:
    op = get_operator("figure.forest@1.0")
    inputs = {"table": _table_input()}
    first = op.fn(
        _operator_context(tmp_path, params={}, inputs=inputs, task_id="task-a", node_id="n1")
    )
    second = op.fn(
        _operator_context(tmp_path, params={}, inputs=inputs, task_id="task-b", node_id="n2")
    )
    figure = first["figure"]
    assert figure == second["figure"]
    assert figure["format"] == "svg"
    assert "Forest plot" in figure["data"]
    assert "OR (95% CI)" in figure["data"]
    assert "no-effect line at OR = 1" in figure["data"]
    assert "task-a" not in figure["figure_id"]
    titled = op.fn(
        _operator_context(
            tmp_path, params={"title": "Custom forest"}, inputs=inputs, task_id="task-c"
        )
    )
    assert "Custom forest" in titled["figure"]["data"]


# ---------------------------------------------------------------------------
# P1: report/manuscript figure links are relative and claims carry figure id
# ---------------------------------------------------------------------------


def test_report_and_manuscript_use_relative_figure_link_and_claim_evidence() -> None:
    rendered = report_dag.render_surveillance_report(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=STAT,
        table_artifact="sha256:aaaa",
        figure_artifact="sha256:bbbb",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    assert "![森林图](figure.svg)" in rendered["markdown"]
    assert "![森林图](sha256:bbbb)" not in rendered["markdown"]
    assert all(
        "sha256:aaaa" in claim["evidence"] and "sha256:bbbb" in claim["evidence"]
        for claim in rendered["claims"]
    )
    manuscript = report_dag.render_imrad_manuscript(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=STAT,
        table_artifact="sha256:aaaa",
        figure_artifact="sha256:bbbb",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    assert "![Figure 1](figure.svg)" in manuscript["markdown"]
    assert "![Figure 1](sha256:bbbb)" not in manuscript["markdown"]
    assert all(
        "sha256:bbbb" in claim["evidence"] for claim in manuscript["claims"]
    )


@pytest.mark.parametrize(
    ("renderer", "template", "filename"),
    [
        (report_dag.render_surveillance_report, "surveillance-zh", "report.md"),
        (report_dag.render_imrad_manuscript, "imrad-en", "manuscript.md"),
    ],
)
def test_dag_export_image_link_resolves_to_written_file(
    tmp_path: Path,
    renderer: Any,
    template: str,
    filename: str,
) -> None:
    from bacmap.interfaces.cli import research_dag as cli

    rendered = renderer(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=STAT,
        table_artifact="sha256:aaaa",
        figure_artifact="sha256:bbbb",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    svg = "<svg xmlns='http://www.w3.org/2000/svg'/>"
    with DagStore(tmp_path) as store:
        store.ensure_run("t1", "hash", 2)
        store.put_artifact(
            type_="Table",
            value=_table_input(),
            task_id="t1",
            node_id="assoc",
        )
        store.put_artifact(
            type_="Figure",
            value={"format": "svg", "data": svg, "figure_id": "fig-1"},
            task_id="t1",
            node_id="forest",
        )
        store.put_artifact(
            type_="Text",
            value={
                "format": "markdown",
                "template": template,
                "markdown": rendered["markdown"],
                "slots": rendered["slots"],
                "claims": rendered["claims"],
                "audit": {"ok": True, "violations": []},
            },
            task_id="t1",
            node_id="report",
        )
    out = tmp_path / "export"
    cli.run_export(
        argparse.Namespace(home=str(tmp_path), task_id="t1", out=str(out), json=True)
    )
    report_text = (out / filename).read_text(encoding="utf-8")
    link_target = "figure.svg"
    assert f"]({link_target})" in report_text
    assert (out / link_target).is_file()
    assert (out / link_target).read_text(encoding="utf-8") == svg


# ---------------------------------------------------------------------------
# P1: deterministic/non-deterministic operator declarations and cache behavior
# ---------------------------------------------------------------------------


def test_clock_db_network_operators_are_stochastic() -> None:
    for ref in (
        "stats.assoc@1.0",
        "text.report@1.0",
        "text.manuscript@1.0",
        "env.build@1.0",
    ):
        assert get_operator(ref).spec.determinism == "stochastic"
    assert get_operator("figure.forest@1.0").spec.determinism == "deterministic"


def test_text_report_does_not_reuse_another_tasks_generated_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.research.operators import builtin as builtin_mod

    stamps = iter(
        [
            datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
            datetime(2026, 1, 2, 0, 0, 0, tzinfo=UTC),
        ]
    )

    class _FakeDateTime:
        @staticmethod
        def now(tz: Any = None) -> datetime:
            return next(stamps)

    monkeypatch.setattr(builtin_mod, "datetime", _FakeDateTime)
    with DagStore(tmp_path) as store:
        table_id = store.put_artifact(
            type_="Table", value=_table_input(), task_id="seed", node_id="t"
        )
        figure_id = store.put_artifact(
            type_="Figure",
            value={"format": "svg", "data": "<svg/>", "figure_id": "f"},
            task_id="seed",
            node_id="f",
        )
    payload_common: dict[str, Any] = {
        "home": str(tmp_path),
        "node_id": "report",
        "op": "text.report@1.0",
        "params": {},
        "inputs": {"table": table_id, "figure": figure_id},
        "data_class": 2,
    }
    first = dag_engine.execute_node({**payload_common, "task_id": "t1"})
    second = dag_engine.execute_node({**payload_common, "task_id": "t2"})
    assert first["status"] == second["status"] == "succeeded"
    assert not first.get("cache_hit") and not second.get("cache_hit")
    with DagStore(tmp_path) as store:
        first_text = store.load_artifact(
            store.node_outputs("t1", "report")["text"]
        )["value"]
        second_text = store.load_artifact(
            store.node_outputs("t2", "report")["text"]
        )["value"]
        assert store.node_rows("t2")[0]["cache_hit"] == 0
    assert first_text["slots"]["generated_at"] == "2026-01-01T00:00:00+00:00"
    assert second_text["slots"]["generated_at"] == "2026-01-02T00:00:00+00:00"


def test_report_operator_labels_plan_data_class_from_ledger(tmp_path: Path) -> None:
    with DagStore(tmp_path) as store:
        store.ensure_run("t1", "hash", 3)
        table_id = store.put_artifact(
            type_="Table",
            value=_table_input(),
            task_id="t1",
            node_id="assoc",
            data_class=3,
        )
        figure_id = store.put_artifact(
            type_="Figure",
            value={"format": "svg", "data": "<svg/>", "figure_id": "f"},
            task_id="t1",
            node_id="forest",
            data_class=3,
        )
    result = dag_engine.execute_node(
        {
            "home": str(tmp_path),
            "task_id": "t1",
            "node_id": "report",
            "op": "text.report@1.0",
            "params": {},
            "inputs": {"table": table_id, "figure": figure_id},
            "data_class": 3,
        }
    )
    assert result["status"] == "succeeded"
    with DagStore(tmp_path) as store:
        text = store.load_artifact(store.node_outputs("t1", "report")["text"])["value"]
    assert text["slots"]["data_class"] == 3
    assert "| 数据级别 | D3 |" in text["markdown"]


# ---------------------------------------------------------------------------
# P1: versioned operator references and version-isolated cache keys
# ---------------------------------------------------------------------------


class _VersionParams(BaseModel):
    pass


def test_unversioned_operator_refs_rejected_and_versions_isolated(
    tmp_path: Path,
) -> None:
    def _register(version: str, value: int) -> None:
        @operator(
            name="test.audit_version",
            version=version,
            doc="versioned test operator",
            inputs={},
            outputs={"out": PortType.TABLE},
            params=_VersionParams,
        )
        def _emit(ctx: OperatorContext) -> dict[str, Any]:
            return {"out": {"version": version, "value": value}}

    _register("1.0", 1)
    _register("1.1", 2)
    try:
        unversioned = ResearchDag.model_validate(
            _dag([{"id": "a", "op": "test.audit_version", "params": {}}])
        )
        problems = dag_problems(unversioned)
        assert any(
            "version" in problem and "test.audit_version" in problem
            for problem in problems
        )
        with pytest.raises(DagValidationError):
            unversioned.validate_dag()

        dag_v1 = ResearchDag.model_validate(
            _dag([{"id": "a", "op": "test.audit_version@1.0", "params": {}}])
        )
        dag_v2 = ResearchDag.model_validate(
            _dag([{"id": "a", "op": "test.audit_version@1.1", "params": {}}])
        )
        assert dag_problems(dag_v1) == []
        assert dag_v1.plan_hash() != dag_v2.plan_hash()

        first = dag_engine.execute_node(
            {
                "home": str(tmp_path),
                "task_id": "t1",
                "node_id": "a",
                "op": "test.audit_version@1.0",
                "params": {},
                "inputs": {},
                "data_class": 2,
            }
        )
        second = dag_engine.execute_node(
            {
                "home": str(tmp_path),
                "task_id": "t2",
                "node_id": "a",
                "op": "test.audit_version@1.1",
                "params": {},
                "inputs": {},
                "data_class": 2,
            }
        )
        assert first["status"] == second["status"] == "succeeded"
        assert not second.get("cache_hit")
        with DagStore(tmp_path) as store:
            first_value = store.load_artifact(
                store.node_outputs("t1", "a")["out"]
            )["value"]
            second_value = store.load_artifact(
                store.node_outputs("t2", "a")["out"]
            )["value"]
        assert first_value["value"] == 1
        assert second_value["value"] == 2
    finally:
        unregister("test.audit_version@1.0")
        unregister("test.audit_version@1.1")


# ---------------------------------------------------------------------------
# P1: dagstore invalidates changed DAG nodes and ignores failed/stale outputs
# ---------------------------------------------------------------------------


def test_dagstore_changed_hash_and_failed_state_do_not_leak_outputs(
    tmp_path: Path,
) -> None:
    with DagStore(tmp_path) as store:
        store.ensure_run("t1", "hash-1", 2)
        store.mark_running("t1", "n1", "test.emit@1.0")
        first_out = store.put_artifact(
            type_="Table", value={"v": 1}, task_id="t1", node_id="n1"
        )
        store.mark_succeeded("t1", "n1", {"out": first_out})
        assert store.completed_nodes("t1") == {"n1"}
        assert store.node_outputs("t1", "n1") == {"out": first_out}

        store.ensure_run("t1", "hash-2", 2)
        assert store.completed_nodes("t1") == set()
        assert store.node_outputs("t1", "n1") == {}
        assert store.node_rows("t1") == []
        assert store.list_artifacts("t1") == []

        store.mark_running("t1", "n1", "test.emit@1.0")
        second_out = store.put_artifact(
            type_="Table", value={"v": 2}, task_id="t1", node_id="n1"
        )
        store.mark_succeeded("t1", "n1", {"out": second_out})
        store.mark_failed("t1", "n1", "boom")
        assert store.completed_nodes("t1") == set()
        assert store.node_outputs("t1", "n1") == {}
        assert store.list_artifacts("t1") == []


class _EmitParams(BaseModel):
    value: int = 1


def test_rerun_with_changed_dag_recomputes_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    @operator(
        name="test.audit_emit",
        version="1.0",
        doc="emit value",
        inputs={},
        outputs={"out": PortType.TABLE},
        params=_EmitParams,
    )
    def _emit(ctx: OperatorContext) -> dict[str, Any]:
        return {"out": {"value": int(ctx.params["value"])}}

    monkeypatch.setattr(
        dag_engine, "_step_dag_operator", lambda payload: dag_engine.execute_node(payload)
    )
    try:
        dag_v1 = _dag(
            [{"id": "a", "op": "test.audit_emit@1.0", "params": {"value": 1}}]
        )
        dag_v2 = _dag(
            [{"id": "a", "op": "test.audit_emit@1.0", "params": {"value": 2}}]
        )
        first = dag_engine.run_dag(
            {"home": str(tmp_path), "task_id": "t1", "dag": dag_v1}
        )
        assert first["status"] == "SUCCEEDED"
        second = dag_engine.run_dag(
            {"home": str(tmp_path), "task_id": "t1", "dag": dag_v2}
        )
        assert second["status"] == "SUCCEEDED"
        with DagStore(tmp_path) as store:
            out_id = store.node_outputs("t1", "a")["out"]
            assert store.load_artifact(out_id)["value"] == {"value": 2}
    finally:
        unregister("test.audit_emit@1.0")


def test_on_failure_continue_is_rejected() -> None:
    dag = ResearchDag.model_validate(
        _dag(
            [{"id": "a", "op": "cohort.from_run@1.0", "params": {"run_id": "r"}}],
            execution={"on_failure": "continue"},
        )
    )
    problems = dag_problems(dag)
    assert any("continue" in problem and "not supported" in problem for problem in problems)
    assert not any(
        "continue" in problem
        for problem in dag_problems(
            ResearchDag.model_validate(
                _dag(
                    [{"id": "a", "op": "cohort.from_run@1.0", "params": {"run_id": "r"}}],
                    execution={"on_failure": "fail_fast"},
                )
            )
        )
    )


# ---------------------------------------------------------------------------
# P2: atomic artifact writes, PNG completeness, FASTA header, script sandbox
# ---------------------------------------------------------------------------


def test_artifact_write_repairs_truncated_file_atomically(tmp_path: Path) -> None:
    with DagStore(tmp_path) as store:
        first = store.put_artifact(
            type_="Table", value={"a": 1}, task_id="t1", node_id="n1"
        )
    artifact_files = list((tmp_path / "artifacts").rglob("*.json"))
    assert len(artifact_files) == 1
    artifact_files[0].write_bytes(artifact_files[0].read_bytes()[:5])
    with DagStore(tmp_path) as store:
        second = store.put_artifact(
            type_="Table", value={"a": 1}, task_id="t2", node_id="n2"
        )
        assert second == first
        assert store.load_artifact(first)["value"] == {"a": 1}
    assert not list((tmp_path / "artifacts").rglob("*.tmp"))


_SIG = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (
        len(body).to_bytes(4, "big")
        + kind
        + body
        + (zlib.crc32(kind + body) & 0xFFFFFFFF).to_bytes(4, "big")
    )


def _png() -> bytes:
    ihdr = (
        (8).to_bytes(4, "big")
        + (6).to_bytes(4, "big")
        + bytes([8, 2, 0, 0, 0])
    )
    ppm = round(300 / 0.0254)
    return b"".join(
        [
            _SIG,
            _chunk(b"IHDR", ihdr),
            _chunk(b"pHYs", ppm.to_bytes(4, "big") * 2 + b"\x01"),
            _chunk(b"IDAT", zlib.compress(b"")),
            _chunk(b"IEND", b""),
        ]
    )


def test_png_quality_gate_rejects_truncated_and_missing_iend(tmp_path: Path) -> None:
    complete = _png()
    assert figure_checks.validate_output(_write(tmp_path / "ok.png", complete), min_dpi=300) == []

    no_iend = complete[:-12]
    problems = figure_checks.validate_output(
        _write(tmp_path / "no_iend.png", no_iend), min_dpi=300
    )
    assert any("IEND" in problem for problem in problems)

    idat_offset = complete.index(b"IDAT") - 4
    before_idat = complete[:idat_offset]
    problems = figure_checks.validate_output(
        _write(tmp_path / "before_idat.png", before_idat), min_dpi=300
    )
    assert any("IEND" in problem for problem in problems)
    assert any("IDAT" in problem for problem in problems)

    truncated = complete[:-5]
    problems = figure_checks.validate_output(
        _write(tmp_path / "truncated.png", truncated), min_dpi=300
    )
    assert any("截断" in problem for problem in problems)


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_phylo_bare_fasta_header_raises_phylo_error(tmp_path: Path) -> None:
    path = tmp_path / "bare.fasta"
    path.write_text(">\nACGT\n", encoding="utf-8")
    with pytest.raises(phylo.PhyloError, match="empty FASTA header"):
        phylo.profile_alignment(path)


def test_script_python_clears_stale_sandbox_files(tmp_path: Path) -> None:
    op = get_operator("script.python@1.0")

    def _write_result(request: SandboxRequest) -> SandboxResult:
        (request.workspace / "result.json").write_text('{"answer": 1}', encoding="utf-8")
        return SandboxResult(returncode=0, backend="fake")

    first = op.fn(
        _operator_context(
            tmp_path,
            params={"code": "print(1)", "objective": "", "image": "img"},
            inputs={"data": {"rows": [1]}},
            runner=_write_result,
        )
    )
    assert first["result"] == {"answer": 1}

    def _expect_no_data(request: SandboxRequest) -> SandboxResult:
        assert not (request.workspace / "inputs" / "data.json").exists()
        (request.workspace / "result.json").write_text('{"answer": 2}', encoding="utf-8")
        return SandboxResult(returncode=0, backend="fake")

    second = op.fn(
        _operator_context(
            tmp_path,
            params={"code": "print(2)", "objective": "", "image": "img"},
            runner=_expect_no_data,
        )
    )
    assert second["result"] == {"answer": 2}

    def _no_result(request: SandboxRequest) -> SandboxResult:
        assert not (request.workspace / "result.json").exists()
        return SandboxResult(returncode=0, backend="fake")

    with pytest.raises(OperatorError, match=r"result\.json"):
        op.fn(
            _operator_context(
                tmp_path,
                params={"code": "print(3)", "objective": "", "image": "img"},
                runner=_no_result,
            )
        )


# ---------------------------------------------------------------------------
# P2: shared formatting/slots, data-class text, figure template contract
# ---------------------------------------------------------------------------


def test_report_formatting_data_class_and_template_parity(tmp_path: Path) -> None:
    assert render._fmt(35.0) == report_dag._fmt(35.0) == "35.00"
    assert render._fmt(2435.69) == report_dag._fmt(2435.69) == "2435.69"
    assert render._fmt_p(0.0001) == report_dag._fmt_p(0.0001) == "<0.001"

    session = AnalysisSession(
        session_id="rs-test",
        run_id="run-1",
        gene="blaCTX-M-15",
        test_name="meropenem",
        profile=ResearchProfile.RESEARCH,
        status=SessionStatus.REVIEW_REQUIRED,
        data_class=3,
        created_by="t",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        label="REVIEW REQUIRED",
    )
    legacy_report = render.render_report_markdown(session, STAT)
    assert "data class: D3" in legacy_report
    assert "odds ratio = 35.00" in legacy_report
    manuscript = render.render_manuscript_markdown(session, STAT)
    assert "## Abstract" in manuscript
    assert "## Data availability" in manuscript
    assert "data class D3" in manuscript

    rendered = report_dag.render_surveillance_report(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=STAT,
        table_artifact="sha256:aaaa",
        generated_at="2026-01-01T00:00:00+00:00",
        data_class=3,
    )
    assert rendered["slots"]["data_class"] == 3
    assert "| 数据级别 | D3 |" in rendered["markdown"]
    assert "| 数据级别 | D2 |" not in rendered["markdown"]
    imrad = report_dag.render_imrad_manuscript(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=STAT,
        table_artifact="sha256:aaaa",
        generated_at="2026-01-01T00:00:00+00:00",
        data_class=3,
    )
    assert "data class D3" in imrad["markdown"]

    from bacmap.research import figure_template

    template = figure_template.render_template()
    assert repr(list(render.ASSOCIATION_PALETTE)) in template
    for key, label in render.ASSOCIATION_ROWS:
        assert key in template and label in template
    compile(template, "figure_script.py", "exec")
