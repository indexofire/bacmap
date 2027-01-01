"""Architectural decomposition & DBOS module-identity contract tests.

Guardrails against re-bloating the historically largest high-defect-density
modules across batches 1-4 (``agent/llm/chat.py``,
``tasks/engine/dbos_engine.py``, ``interfaces/web/api.py``,
``research/hotspots.py``, ``research/store.py``, ``interfaces/mcp/server.py``,
``research/service.py``, ``interfaces/cli/research.py``,
``store/strain_index.py``, ``tools/_scripts/generate_report.py``, and
``interfaces/cli/main.py``), while enforcing:
1. Strict acyclic helper boundaries (helpers never import their facade).
2. Zero ``dbos`` imports in pure ``tasks/engine`` domain helpers, zero ``mcp``
   SDK imports in ``interfaces/mcp/_server_security.py``, zero ``sqlite3`` in
   ``store/_strain_extract.py``, and zero ``subprocess``/``yaml`` in
   ``tools/_scripts/_report_primitives.py``.
3. Exact DBOS workflow/step ``__module__`` identity on
   ``bacmap.tasks.engine.dbos_engine`` for persisted checkpoint compatibility.
4. Backward-compatible facade re-exports and test monkeypatch hook seams.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENT_LLM_DIR = ROOT / "src" / "bacmap" / "agent" / "llm"
TASKS_ENGINE_DIR = ROOT / "src" / "bacmap" / "tasks" / "engine"
WEB_API_DIR = ROOT / "src" / "bacmap" / "interfaces" / "web"
MCP_DIR = ROOT / "src" / "bacmap" / "interfaces" / "mcp"
CLI_DIR = ROOT / "src" / "bacmap" / "interfaces" / "cli"
RESEARCH_DIR = ROOT / "src" / "bacmap" / "research"
STORE_DIR = ROOT / "src" / "bacmap" / "store"
REPORT_SCRIPTS_DIR = ROOT / "src" / "bacmap" / "tools" / "_scripts"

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

_WEB_API_HELPERS = (
    "_api_common.py",
    "_api_auth_users.py",
    "_api_meta.py",
    "_api_selection.py",
    "_api_tasks_plans.py",
    "_api_identity_evidence.py",
)

_HOTSPOT_HELPERS = (
    "_hotspot_dsl.py",
    "_hotspot_subjects.py",
    "_hotspot_store.py",
)

_RESEARCH_STORE_HELPERS = (
    "_store_migrations.py",
    "_store_rows.py",
    "_store_sessions.py",
    "_store_cohort_helpers.py",
    "_store_evidence_mixin.py",
)

_MCP_SERVER_HELPERS = (
    "_server_security.py",
    "_tools_tasks.py",
    "_tools_research.py",
    "_tools_trace.py",
)

_RESEARCH_SERVICE_HELPERS = (
    "_service_common.py",
    "_service_figures.py",
    "_service_sessions.py",
    "_service_objects.py",
    "_service_requests.py",
)

_CLI_RESEARCH_HELPERS = (
    "_research_common.py",
    "_research_sessions_figures.py",
    "_research_phylo_stats.py",
    "_research_objects.py",
    "_research_hotspots_refs.py",
    "_research_parsers.py",
)

_STRAIN_INDEX_HELPERS = (
    "_strain_extract.py",
    "_strain_owners.py",
    "_strain_queries.py",
    "_strain_rebuild.py",
)

_GENERATE_REPORT_HELPERS = (
    "_report_primitives.py",
    "_report_sections.py",
    "_report_cohort.py",
    "_report_pdf.py",
)

_CLI_MAIN_HELPERS = (
    "_main_common.py",
    "_main_daemon.py",
    "_main_commands.py",
    "_main_parsers.py",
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


def test_web_api_decomposition_size_ceiling_and_acyclic() -> None:
    api_file = WEB_API_DIR / "api.py"
    assert _line_count(api_file) <= 400, (
        f"web/api.py regrew beyond ceiling ({_line_count(api_file)} > 400); "
        "keep route groups in sibling _api_*.py modules"
    )
    for filename in _WEB_API_HELPERS:
        helper = WEB_API_DIR / filename
        assert helper.is_file(), f"missing web api helper module: {filename}"
        assert _line_count(helper) <= 750, f"{filename} exceeded 750 lines"
        imports = _imported_modules(helper)
        assert "bacmap.interfaces.web.api" not in imports, (
            f"cyclic import: {filename} must not import bacmap.interfaces.web.api"
        )


def test_web_api_facade_reexports_and_monkeypatch_seams() -> None:
    from bacmap.interfaces.web import (
        _api_auth_users,
        _api_common,
        _api_identity_evidence,
        _api_meta,
        _api_selection,
        _api_tasks_plans,
        api,
    )

    assert api.ConfirmBody is _api_common.ConfirmBody
    assert api.TaskSubmitBody is _api_common.TaskSubmitBody
    assert api._auth_routes is _api_auth_users._auth_routes
    assert api._user_routes is _api_auth_users._user_routes
    assert api._meta_routes is _api_meta._meta_routes
    assert api._selection_routes is _api_selection._selection_routes
    assert api._task_routes is _api_tasks_plans._task_routes
    assert api._event_routes is _api_tasks_plans._event_routes
    assert api._identity_routes is _api_identity_evidence._identity_routes
    assert api._snv_routes is _api_identity_evidence._snv_routes
    assert isinstance(api._SSE_POLL_S, float)
    for hook in ("sample_rows", "sample_detail", "specimen_detail", "isolate_detail"):
        assert callable(getattr(api, hook)), f"monkeypatch seam {hook} missing from web.api"


def test_hotspots_decomposition_size_ceiling_and_zero_sqlite_in_dsl() -> None:
    hotspots_file = RESEARCH_DIR / "hotspots.py"
    assert _line_count(hotspots_file) <= 1150, (
        f"research/hotspots.py regrew beyond ceiling ({_line_count(hotspots_file)} > 1150); "
        "keep DSL, subject loading, and store in sibling _hotspot_*.py modules"
    )
    for filename in _HOTSPOT_HELPERS:
        helper = RESEARCH_DIR / filename
        assert helper.is_file(), f"missing hotspot helper module: {filename}"
        imports = _imported_modules(helper)
        assert "bacmap.research.hotspots" not in imports, (
            f"cyclic import: {filename} must not import bacmap.research.hotspots"
        )
    dsl_imports = _imported_modules(RESEARCH_DIR / "_hotspot_dsl.py")
    assert "sqlite3" not in dsl_imports, (
        "_hotspot_dsl.py must remain pure DSL/evaluator without sqlite3 imports"
    )


def test_hotspots_facade_reexports_and_monkeypatch_seams() -> None:
    from bacmap.research import (
        _hotspot_dsl,
        _hotspot_store,
        _hotspot_subjects,
        hotspots,
    )

    assert hotspots.QueryDSL is _hotspot_dsl.QueryDSL
    assert hotspots.QuerySubject is _hotspot_dsl.QuerySubject
    assert hotspots.evaluate_dsl is _hotspot_dsl.evaluate_dsl
    assert hotspots.validate_dsl is _hotspot_dsl.validate_dsl
    assert hotspots._prefilter is _hotspot_subjects._prefilter
    assert hotspots._read_metadata is _hotspot_subjects._read_metadata
    assert hotspots._identity_ids is _hotspot_subjects._identity_ids
    assert hotspots.HotspotStore is _hotspot_store.HotspotStore
    assert isinstance(hotspots.MAX_BACKFILL, int)
    assert callable(hotspots.load_subjects)
    assert callable(hotspots.preview_query)


def test_research_store_decomposition_size_ceiling_and_acyclic() -> None:
    store_file = RESEARCH_DIR / "store.py"
    assert _line_count(store_file) <= 750, (
        f"research/store.py regrew beyond ceiling ({_line_count(store_file)} > 750); "
        "keep migrations, row mappers, sessions, and mixins in sibling _store_*.py modules"
    )
    for filename in _RESEARCH_STORE_HELPERS:
        helper = RESEARCH_DIR / filename
        assert helper.is_file(), f"missing research store helper module: {filename}"
        imports = _imported_modules(helper)
        assert "bacmap.research.store" not in imports, (
            f"cyclic import: {filename} must not import bacmap.research.store"
        )
    row_imports = _imported_modules(RESEARCH_DIR / "_store_rows.py")
    assert not any(m.startswith("bacmap.store") for m in row_imports), (
        "_store_rows.py must stay pure row-to-model mapping without bacmap.store imports"
    )


def test_research_store_facade_reexports_preserve_identity() -> None:
    from bacmap.research import (
        _store_cohort_helpers,
        _store_evidence_mixin,
        _store_migrations,
        _store_rows,
        _store_sessions,
        store,
    )

    assert store.RESEARCH_MIGRATIONS is _store_migrations.RESEARCH_MIGRATIONS
    assert store.SENSITIVE_METADATA_FIELDS is _store_migrations.SENSITIVE_METADATA_FIELDS
    assert store.safe_entity_root is _store_migrations.safe_entity_root
    assert store.safe_confined_path is _store_migrations.safe_confined_path
    assert store.research_transaction is _store_migrations.research_transaction
    assert store._row_to_session is _store_rows._row_to_session
    assert store._row_to_claim is _store_rows._row_to_claim
    assert store.ResearchStore is _store_sessions.ResearchStore
    assert store.compute_plan_hash is _store_cohort_helpers.compute_plan_hash
    assert (
        store.compute_cohort_snapshot_hash
        is _store_cohort_helpers.compute_cohort_snapshot_hash
    )
    assert store.red_cohort_member_ids is _store_cohort_helpers.red_cohort_member_ids
    assert store.run_belongs_to_cohort is _store_cohort_helpers.run_belongs_to_cohort
    assert issubclass(
        store.ResearchObjectStore, _store_evidence_mixin._ResearchEvidenceStoreMixin
    )


def _has_future_annotations(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
        ):
            return True
    return False


def test_mcp_server_decomposition_size_ceiling_and_acyclic() -> None:
    server_file = MCP_DIR / "server.py"
    assert _line_count(server_file) <= 350, (
        f"interfaces/mcp/server.py regrew beyond ceiling ({_line_count(server_file)} > 350); "
        "keep tool groups and security helpers in sibling _server_security/_tools_* modules"
    )
    assert not _has_future_annotations(server_file), (
        "server.py must not enable PEP 563 future annotations (breaks MCP SDK runtime inspection)"
    )
    for filename in _MCP_SERVER_HELPERS:
        helper = MCP_DIR / filename
        assert helper.is_file(), f"missing MCP server helper module: {filename}"
        assert _line_count(helper) <= 1050, f"{filename} exceeded 1050 lines"
        imports = _imported_modules(helper)
        assert "bacmap.interfaces.mcp.server" not in imports, (
            f"cyclic import: {filename} must not import bacmap.interfaces.mcp.server"
        )
        if filename.startswith("_tools_"):
            assert not _has_future_annotations(helper), (
                f"{filename} must not enable PEP 563 future annotations "
                "(breaks MCP SDK runtime schema inspection for closure-scoped types)"
            )
    sec_imports = _imported_modules(MCP_DIR / "_server_security.py")
    assert not any(m == "mcp" or m.startswith("mcp.") for m in sec_imports), (
        "_server_security.py must remain free of MCP SDK imports"
    )


def test_mcp_server_facade_reexports_and_monkeypatch_seams() -> None:
    from bacmap.interfaces.mcp import (
        _server_security,
        _tools_research,
        _tools_tasks,
        _tools_trace,
        server,
    )

    assert callable(server.build_server)
    assert callable(server.exposed_specs)
    assert server.DEFAULT_PROFILE is not None
    assert server._scrub_mcp_host_paths is _server_security._scrub_mcp_host_paths
    assert server._safe_research_input_path is _server_security._safe_research_input_path
    assert server._evidence_item_class is _server_security._evidence_item_class
    assert server._register_plan_tools is _tools_tasks._register_plan_tools
    assert server._register_dag_tools is _tools_research._register_dag_tools
    assert server._register_trace_tools is _tools_trace._register_trace_tools


def test_research_service_decomposition_size_ceiling_and_acyclic() -> None:
    service_file = RESEARCH_DIR / "service.py"
    assert _line_count(service_file) <= 150, (
        f"research/service.py regrew beyond ceiling ({_line_count(service_file)} > 150); "
        "keep service implementations in sibling _service_*.py modules"
    )
    for filename in _RESEARCH_SERVICE_HELPERS:
        helper = RESEARCH_DIR / filename
        assert helper.is_file(), f"missing research service helper module: {filename}"
        assert _line_count(helper) <= 1050, f"{filename} exceeded 1050 lines"
        imports = _imported_modules(helper)
        assert "bacmap.research.service" not in imports, (
            f"cyclic import: {filename} must not import bacmap.research.service"
        )


def test_research_service_facade_reexports_and_os_patch_seam() -> None:
    from bacmap.research import (
        _service_common,
        _service_figures,
        _service_objects,
        _service_requests,
        _service_sessions,
        service,
    )

    assert service.ResearchService is _service_sessions.ResearchService
    assert service.ResearchObjectService is _service_objects.ResearchObjectService
    assert service.ResearchRequestService is _service_requests.ResearchRequestService
    assert service.default_profile is _service_common.default_profile
    assert service._atomic_write_bytes is _service_common._atomic_write_bytes
    assert service.os is os
    assert issubclass(service.ResearchService, _service_figures._ResearchFiguresMixin)


def test_cli_research_decomposition_size_ceiling_and_acyclic() -> None:
    cli_file = CLI_DIR / "research.py"
    assert _line_count(cli_file) <= 400, (
        f"interfaces/cli/research.py regrew beyond ceiling ({_line_count(cli_file)} > 400); "
        "keep command handlers and parser trees in sibling _research_*.py modules"
    )
    for filename in _CLI_RESEARCH_HELPERS:
        helper = CLI_DIR / filename
        assert helper.is_file(), f"missing CLI research helper module: {filename}"
        ceiling = 1300 if filename == "_research_parsers.py" else 650
        assert _line_count(helper) <= ceiling, f"{filename} exceeded {ceiling} lines"
        imports = _imported_modules(helper)
        assert "bacmap.interfaces.cli.research" not in imports, (
            f"cyclic import: {filename} must not import bacmap.interfaces.cli.research"
        )


def test_cli_research_facade_reexports_and_monkeypatch_seams() -> None:
    from bacmap.interfaces.cli import (
        _research_common,
        _research_hotspots_refs,
        _research_objects,
        _research_phylo_stats,
        _research_sessions_figures,
    )
    from bacmap.interfaces.cli import research as cli_research
    from bacmap.research import phylo

    assert callable(cli_research.add_parser)
    assert cli_research.phylo is phylo
    assert cli_research._load_profile is _research_phylo_stats._load_profile
    assert cli_research._load_plan is _research_phylo_stats._load_plan
    assert cli_research._reference_service is _research_common._reference_service
    assert cli_research.run_create is _research_sessions_figures.run_create
    assert cli_research.run_sensitivity is _research_objects.run_sensitivity
    assert cli_research.run_hotspot_scan is _research_hotspots_refs.run_hotspot_scan
    for hook in ("run_phylo_validate", "run_phylo_xml", "run_reference_show"):
        fn = getattr(cli_research, hook)
        assert callable(fn)
        assert fn.__module__ == "bacmap.interfaces.cli.research", (
            f"monkeypatch wrapper {hook} must live on bacmap.interfaces.cli.research"
        )


def test_strain_index_decomposition_size_ceiling_and_zero_sqlite_in_extract() -> None:
    index_file = STORE_DIR / "strain_index.py"
    assert _line_count(index_file) <= 550, (
        f"store/strain_index.py regrew beyond ceiling ({_line_count(index_file)} > 550); "
        "keep extraction, owner sync, queries, and rebuild in sibling _strain_*.py modules"
    )
    for filename in _STRAIN_INDEX_HELPERS:
        helper = STORE_DIR / filename
        assert helper.is_file(), f"missing strain index helper module: {filename}"
        assert _line_count(helper) <= 750, f"{filename} exceeded 750 lines"
        imports = _imported_modules(helper)
        assert "bacmap.store.strain_index" not in imports, (
            f"cyclic import: {filename} must not import bacmap.store.strain_index"
        )
    extract_imports = _imported_modules(STORE_DIR / "_strain_extract.py")
    assert "sqlite3" not in extract_imports, (
        "_strain_extract.py must remain pure domain extraction without sqlite3 imports"
    )


def test_strain_index_facade_reexports_and_ro_snapshot_seam() -> None:
    from bacmap.store import (
        _strain_extract,
        _strain_owners,
        _strain_queries,
        _strain_rebuild,
        strain_index,
    )

    assert issubclass(
        strain_index.StrainGenotypeIndex,
        (
            _strain_owners._StrainOwnerSyncMixin,
            _strain_queries._StrainQueryMixin,
            _strain_rebuild._StrainRebuildMixin,
        ),
    )
    assert strain_index.GenotypeMatch is _strain_extract.GenotypeMatch
    assert strain_index._extract_genotype is _strain_extract._extract_genotype
    assert strain_index.red_strain_ids is _strain_rebuild.red_strain_ids
    assert strain_index._SYNCED_OWNER_FP is _strain_owners._SYNCED_OWNER_FP
    assert strain_index._ro_snapshot is _strain_owners._ro_snapshot
    assert (
        strain_index.StrainGenotypeIndex._open_ro_snapshot.__module__
        == "bacmap.store.strain_index"
    )


def test_generate_report_decomposition_size_ceiling_and_acyclic() -> None:
    report_file = REPORT_SCRIPTS_DIR / "generate_report.py"
    assert _line_count(report_file) <= 1000, (
        f"tools/_scripts/generate_report.py regrew beyond ceiling ({_line_count(report_file)} > 1000); "
        "keep primitives, sections, cohort reports, and PDF helpers in _report_*.py modules"
    )
    for filename in _GENERATE_REPORT_HELPERS:
        helper = REPORT_SCRIPTS_DIR / filename
        assert helper.is_file(), f"missing report helper module: {filename}"
        assert _line_count(helper) <= 1150, f"{filename} exceeded 1150 lines"
        imports = _imported_modules(helper)
        assert "bacmap.tools._scripts.generate_report" not in imports, (
            f"cyclic import: {filename} must not import bacmap.tools._scripts.generate_report"
        )
    prim_imports = _imported_modules(REPORT_SCRIPTS_DIR / "_report_primitives.py")
    assert not any(
        m in {"bacmap.config", "subprocess", "yaml"} for m in prim_imports
    ), "_report_primitives.py must remain pure HTML/SVG/metric helpers"


def test_generate_report_facade_reexports_and_monkeypatch_seams() -> None:
    from bacmap.tools._scripts import (
        _report_cohort,
        _report_pdf,
        _report_primitives,
        generate_report,
    )

    assert generate_report.shutil is shutil
    assert generate_report.subprocess is subprocess
    assert generate_report._atomic_write_text is _report_primitives._atomic_write_text
    assert generate_report.generate_cohort_html is _report_cohort.generate_cohort_html
    assert (
        generate_report.generate_cgmlst_cohort_html
        is _report_cohort.generate_cgmlst_cohort_html
    )
    assert generate_report.html_to_pdf is _report_pdf.html_to_pdf
    for hook in (
        "_load_reference_profiles",
        "_compute_projection",
        "_render_cgmlst_section",
        "_render_nli_section",
        "_render_assembly_qc_section",
        "_render_pai_section",
    ):
        fn = getattr(generate_report, hook)
        assert callable(fn)
        assert fn.__module__ == "bacmap.tools._scripts.generate_report", (
            f"monkeypatch wrapper {hook} must live on bacmap.tools._scripts.generate_report"
        )


def test_cli_main_decomposition_size_ceiling_and_acyclic() -> None:
    main_file = CLI_DIR / "main.py"
    assert _line_count(main_file) <= 380, (
        f"interfaces/cli/main.py regrew beyond ceiling ({_line_count(main_file)} > 380); "
        "keep daemon lifecycle, command handlers, and parser trees in _main_*.py modules"
    )
    for filename in _CLI_MAIN_HELPERS:
        helper = CLI_DIR / filename
        assert helper.is_file(), f"missing CLI main helper module: {filename}"
        assert _line_count(helper) <= 900, f"{filename} exceeded 900 lines"
        imports = _imported_modules(helper)
        assert "bacmap.interfaces.cli.main" not in imports, (
            f"cyclic import: {filename} must not import bacmap.interfaces.cli.main"
        )
    common_imports = _imported_modules(CLI_DIR / "_main_common.py")
    assert not any(
        m in {"uvicorn", "dbos"} or m.startswith("bacmap.tasks.engine")
        for m in common_imports
    ), "_main_common.py must stay lightweight without uvicorn/engine imports"


def test_cli_main_facade_reexports_and_monkeypatch_seams() -> None:
    from bacmap.interfaces.cli import (
        _main_common,
        _main_daemon,
    )
    from bacmap.interfaces.cli import main as cli_main

    assert callable(cli_main.build_parser)
    assert callable(cli_main.main)
    assert cli_main._ORIG_RUN_WEB is cli_main._run_web
    assert cli_main._safe is _main_common._safe
    assert cli_main._console is _main_common._console
    assert cli_main._web_daemon_running is _main_daemon._web_daemon_running
    assert cli_main._stop_web_daemon is _main_daemon._stop_web_daemon
    assert cli_main._daemonize is _main_daemon._daemonize
    for hook in (
        "_engine",
        "_run_web",
        "_run_stop",
        "_run_restart",
        "_run_mcp",
        "_run_overview",
        "_run_task_submit",
    ):
        fn = getattr(cli_main, hook)
        assert callable(fn)
        assert fn.__module__ == "bacmap.interfaces.cli.main", (
            f"monkeypatch wrapper {hook} must live on bacmap.interfaces.cli.main"
        )
