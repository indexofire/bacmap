"""Architectural decomposition & DBOS module-identity contract tests.

Guardrails against re-bloating the two historically largest high-defect-density
modules (``agent/llm/chat.py`` and ``tasks/engine/dbos_engine.py``), while
enforcing:
1. Strict acyclic helper boundaries (helpers never import their facade).
2. Zero ``dbos`` imports in pure ``tasks/engine`` domain helpers.
3. Exact DBOS workflow/step ``__module__`` identity on
   ``bacmap.tasks.engine.dbos_engine`` for persisted checkpoint compatibility.
4. Backward-compatible facade re-exports and test monkeypatch hook seams.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENT_LLM_DIR = ROOT / "src" / "bacmap" / "agent" / "llm"
TASKS_ENGINE_DIR = ROOT / "src" / "bacmap" / "tasks" / "engine"

_CHAT_HELPERS = (
    "_chat_context.py",
    "_chat_task_tools.py",
    "_chat_gaxis_tools.py",
    "_chat_ui_tools.py",
)

_DBOS_HELPERS = (
    "_analyze_pipeline.py",
    "_ingest_helpers.py",
    "_mine_helpers.py",
    "_research_gaxis_helpers.py",
    "_record_ops.py",
    "_reanalyze_helpers.py",
)


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def test_chat_module_decomposition_and_size_ceiling() -> None:
    chat_file = AGENT_LLM_DIR / "chat.py"
    assert _line_count(chat_file) <= 1250, (
        f"chat.py regrew beyond ceiling ({_line_count(chat_file)} > 1250); "
        "keep domain tooling in sibling _chat_*.py modules"
    )
    for filename in _CHAT_HELPERS:
        helper = AGENT_LLM_DIR / filename
        assert helper.is_file(), f"missing chat helper module: {filename}"
        assert _line_count(helper) <= 900, f"{filename} exceeded 900 lines"
        imports = _imported_modules(helper)
        assert "bacmap.agent.llm.chat" not in imports, (
            f"cyclic import: {filename} must not import bacmap.agent.llm.chat"
        )


def test_chat_facade_reexports_preserve_identity() -> None:
    from bacmap.agent.llm import (
        _chat_context,
        _chat_gaxis_tools,
        _chat_task_tools,
        _chat_ui_tools,
        chat,
    )

    assert chat._SideEventBuffer is _chat_context._SideEventBuffer
    assert chat._filter_turn_context is _chat_context._filter_turn_context
    assert (
        chat._guard_tool_output_for_ceiling
        is _chat_context._guard_tool_output_for_ceiling
    )
    assert chat._TaskTooling is _chat_task_tools._TaskTooling
    assert chat._PlanTooling is _chat_task_tools._PlanTooling
    assert chat._GaxisChatTooling is _chat_gaxis_tools._GaxisChatTooling
    assert chat._UiActionTooling is _chat_ui_tools._UiActionTooling
    assert chat._DataCardTooling is _chat_ui_tools._DataCardTooling
    assert chat._build_curate_preview_view is _chat_ui_tools._build_curate_preview_view


def test_dbos_engine_decomposition_size_ceiling_and_zero_dbos_in_helpers() -> None:
    engine_file = TASKS_ENGINE_DIR / "dbos_engine.py"
    assert _line_count(engine_file) <= 2200, (
        f"dbos_engine.py regrew beyond ceiling ({_line_count(engine_file)} > 2200); "
        "keep domain logic in sibling helper modules"
    )
    for filename in _DBOS_HELPERS:
        helper = TASKS_ENGINE_DIR / filename
        assert helper.is_file(), f"missing engine helper module: {filename}"
        imports = _imported_modules(helper)
        assert not any(m == "dbos" or m.startswith("dbos.") for m in imports), (
            f"pure engine helper {filename} must not import dbos"
        )
        assert "bacmap.tasks.engine.dbos_engine" not in imports, (
            f"cyclic import: {filename} must not import bacmap.tasks.engine.dbos_engine"
        )


def test_dbos_workflows_and_steps_preserve_module_identity() -> None:
    from bacmap.tasks.engine import dbos_engine

    expected_workflows = (
        "analyze_workflow",
        "mine_workflow",
        "research_workflow",
        "write_workflow",
        "curate_workflow",
        "record_workflow",
        "reanalyze_workflow",
    )
    expected_steps = (
        "_step_run",
        "_step_create_run",
        "_step_mark_terminal",
        "_step_load_summary",
        "_step_build_and_store_mine_manifest",
        "_step_finish_run",
        "_step_ingest_gom",
        "_step_ingest_cgmlst_profiles",
        "_step_ingest_cohorts",
        "_step_gate",
        "_step_record_gate",
        "_step_gate_audit",
        "_step_register_inputs",
        "_step_preflight_analyze",
        "_step_report",
        "_step_compact",
        "_step_mine_run",
        "_step_mining_gate",
        "_step_mine_repair",
        "_step_research_session",
        "_step_research_advstats",
        "_step_gaxis_action",
        "_step_run_dag",
        "_step_write_draft",
        "_step_citation_gate",
        "_step_curate_build",
        "_step_record",
        "_step_prepare_reanalysis",
        "_step_run_reanalyze",
        "_step_preflight_reanalyze",
        "_step_link_run_results",
        "_step_mark_run_ingested",
    )

    for name in (*expected_workflows, *expected_steps):
        fn = getattr(dbos_engine, name)
        assert callable(fn), f"{name} must be callable on dbos_engine"
        assert fn.__module__ == "bacmap.tasks.engine.dbos_engine", (
            f"DBOS checkpoint identity broken: {name}.__module__={fn.__module__!r}"
        )


def test_dbos_engine_facade_reexports_and_monkeypatch_seams() -> None:
    from bacmap.tasks.engine import (
        _analyze_pipeline,
        _ingest_helpers,
        _mine_helpers,
        _reanalyze_helpers,
        _record_ops,
        _research_gaxis_helpers,
        dbos_engine,
        task_engine,
    )

    assert dbos_engine.DbosTaskEngine is task_engine.DbosTaskEngine
    assert dbos_engine._cohort_targets is _analyze_pipeline._cohort_targets
    assert dbos_engine._prepare_pipeline_runtime is _analyze_pipeline._prepare_pipeline_runtime
    assert dbos_engine._ingest_gom_impl is _ingest_helpers._ingest_gom_impl
    assert dbos_engine._mine_run_impl is _mine_helpers._mine_run_impl
    assert dbos_engine._run_gaxis_action_impl is _research_gaxis_helpers._run_gaxis_action_impl
    assert dbos_engine._execute_record_step is _record_ops._execute_record_step
    assert dbos_engine._run_reanalyze_impl is _reanalyze_helpers._run_reanalyze_impl

    for hook in (
        "_build_sandbox_spec",
        "_checkm2_gate_runtime_ready",
        "_clear_stale_snakemake_locks",
        "_deploy_for_home",
        "_fastqs",
        "_generate_report_for",
        "_load_summary",
        "_memory_arbiter",
        "_memory_arbiter_for",
        "_progress",
        "_run_sandbox",
        "_run_snakemake",
        "_run_targets_with_retry",
        "_sandbox_backend_name",
        "_snakemake_cores",
        "_verify_deployed_project_root",
    ):
        assert callable(getattr(dbos_engine, hook)), (
            f"monkeypatch seam {hook} missing from dbos_engine"
        )
