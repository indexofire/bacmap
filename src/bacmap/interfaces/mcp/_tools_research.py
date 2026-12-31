"""Research Workbench, DAG, evidence, request, analysis, and phylo MCP tool registrations."""

import json
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from bacmap.interfaces.mcp._server_security import (
    _D3_ANALYSIS_TYPES,
    _evidence_item_class,
    _mcp_allows_level,
    _owns_task,
    _safe_research_input_path,
    _sanitize_analysis_payload,
    _scrub_mcp_host_paths,
)
from bacmap.interfaces.mcp.profiles import ProfileSpec
from bacmap.tools.spec import DataClass


def _register_dag_tools(  # noqa: C901
    server: MCPServer, engine: Any, profile: ProfileSpec
) -> None:
    """研究编排层 P1：DAG 节点状态与产物（调用方已完成 D2 门）。"""
    from bacmap.tasks.spec import TaskId

    def _check_owned_task(task_id: str) -> str | None:
        try:
            task = engine.get_task(TaskId(task_id))
        except KeyError:
            return json.dumps(
                {"code": "not_found", "error": f"no such task: {task_id}"},
                ensure_ascii=False,
            )
        if not _owns_task(engine, task, profile.actor):
            return json.dumps(
                {
                    "code": "forbidden",
                    "error": "only tasks submitted by this client can be read",
                },
                ensure_ascii=False,
            )
        return None

    @server.tool(
        name="bacmap_research_plan",
        description=(
            "Compile a natural-language research question into a typed research DAG draft "
            "using only registered operators. Returns dag/questions/rationale/problems; "
            "nothing is created or executed. To run it, pass the dag to bacmap_create_plan "
            "(task_type=research, analysis='dag') and let a human confirm. D2 metadata only."
        ),
    )
    def research_plan(question: str, max_data_class: int = 2) -> str:
        from bacmap.agent.llm.endpoints import load_llm_config
        from bacmap.agent.llm.gateway import (
            DataClassViolationError,
            LlmGateway,
            LlmUnavailableError,
        )
        from bacmap.agent.planner import (
            PlannerConstraints,
            propose_dag,
            recent_run_summaries,
        )
        from bacmap.config import config_path

        home = Path(engine.home)
        ceiling = min(max(int(max_data_class), 0), 2)
        try:
            gateway = LlmGateway(load_llm_config(config_path(home)))
            proposal = propose_dag(
                question,
                gateway,
                constraints=PlannerConstraints(max_data_class=ceiling),
                runs=recent_run_summaries(home),
            )
        except DataClassViolationError as exc:
            return json.dumps(
                {"code": "data_policy", "error": str(exc)},
                ensure_ascii=False,
            )
        except ValueError as exc:
            return json.dumps(
                {"code": "invalid_argument", "error": str(exc)},
                ensure_ascii=False,
            )
        except LlmUnavailableError as exc:
            err_msg = str(exc)
            hint = f"add `planner = <endpoint>` under [llm.routing] in {config_path(home)}"
            if not profile.allows(DataClass.D4):
                err_msg = _scrub_mcp_host_paths(err_msg, home)
                hint = _scrub_mcp_host_paths(hint, home)
            return json.dumps(
                {
                    "error": "planner_unavailable",
                    "message": err_msg,
                    "hint": hint,
                },
                ensure_ascii=False,
            )
        return json.dumps(proposal.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="bacmap_research_dag_nodes",
        description=(
            "Node-level states of a research DAG task (P1 orchestration): node_id, op, state,"
            " cache_hit, error. Read-only, D2 metadata; artifacts are listed separately."
        ),
    )
    def research_dag_nodes(task_id: str) -> str:
        from bacmap.agent.llm.chat import _scrub_host_paths
        from bacmap.agent.llm.gateway import classify_text_data_class
        from bacmap.research.dagstore import DagStore

        denied = _check_owned_task(task_id)
        if denied is not None:
            return denied
        with DagStore(Path(engine.home)) as store:
            run = store.get_run(task_id)
            if run is None:
                if not profile.allows(DataClass.D4):
                    return json.dumps([], ensure_ascii=False)
            else:
                run_dc = int(run.get("data_class", 4))
                if not _mcp_allows_level(profile, run_dc):
                    return json.dumps(
                        {
                            "code": "forbidden",
                            "error": (
                                f"DAG task {task_id} data class D{run_dc} exceeds "
                                "MCP profile ceiling"
                            ),
                        },
                        ensure_ascii=False,
                    )
            rows = store.node_rows(task_id)
        if not profile.allows(DataClass.D4):
            sanitized: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                err_txt = str(item.get("error") or "")
                if err_txt:
                    if classify_text_data_class(err_txt) > profile.max_data_class:
                        item["error"] = "[redacted: exceeds MCP profile data class]"
                    else:
                        item["error"] = _scrub_host_paths(err_txt)
                sanitized.append(item)
            rows = sanitized
        return json.dumps(rows, ensure_ascii=False)

    @server.tool(
        name="bacmap_research_dag_artifacts",
        description=(
            "Content-addressed artifacts produced by a research DAG task (artifact_id, type,"
            " size, producing node). Read-only, D2 metadata."
        ),
    )
    def research_dag_artifacts(task_id: str) -> str:
        from bacmap.research.dagstore import DagStore

        denied = _check_owned_task(task_id)
        if denied is not None:
            return denied
        with DagStore(Path(engine.home)) as store:
            run = store.get_run(task_id)
            if run is None:
                if not profile.allows(DataClass.D4):
                    return json.dumps([], ensure_ascii=False)
            else:
                run_dc = int(run.get("data_class", 4))
                if not _mcp_allows_level(profile, run_dc):
                    return json.dumps(
                        {
                            "code": "forbidden",
                            "error": (
                                f"DAG task {task_id} data class D{run_dc} exceeds "
                                "MCP profile ceiling"
                            ),
                        },
                        ensure_ascii=False,
                    )
            rows = store.list_artifacts(task_id)
        visible: list[dict[str, Any]] = []
        for row in rows:
            art_dc = int(row.get("data_class", 4))
            if not _mcp_allows_level(profile, art_dc):
                continue
            item = dict(row)
            if not profile.allows(DataClass.D3):
                item.pop("path", None)
            visible.append(item)
        return json.dumps(visible, ensure_ascii=False)


def _register_research_tools(  # noqa: C901
    server: MCPServer, engine: Any, profile: ProfileSpec
) -> None:
    """P1 Research Workbench 只读工具（D2；cloud D1 不注册）。"""
    from bacmap.research.models import ResearchError
    from bacmap.research.service import ResearchService, default_profile

    service = ResearchService(Path(engine.home))

    def _err(exc: ResearchError) -> str:
        return json.dumps({"code": exc.code, "error": exc.message}, ensure_ascii=False)

    @server.tool(
        name="bacmap_research_capabilities",
        description=(
            "Research Workbench capabilities: P1 creates a deterministic AMR association draft "
            "from an existing run (stat, figure, report, manuscript). No LLM and no new data."
        ),
    )
    def research_capabilities() -> str:
        cap = service.capabilities(default_profile())
        return json.dumps(cap.model_dump(mode="json"), ensure_ascii=False)

    if not profile.allows(DataClass.D2):
        return

    def _allows_level(level: int) -> bool:
        clamped = max(0, min(4, int(level)))
        return profile.allows(DataClass(clamped))

    def _forbidden(reason: str) -> str:
        return json.dumps({"code": "forbidden", "error": reason}, ensure_ascii=False)

    def _session_class(session: Any) -> int:
        from bacmap.research.claims import session_effective_data_class

        return int(session_effective_data_class(Path(engine.home), session))

    def _study_class(study_id: str) -> int | None:
        from bacmap.research.store import ResearchObjectStore

        if not study_id:
            return None
        with ResearchObjectStore(Path(engine.home)) as store:
            try:
                return int(store.get_study(study_id).data_class)
            except KeyError:
                return None

    @server.tool(
        name="bacmap_research_sessions",
        description="List recent Research Workbench sessions (P1 AMR association drafts).",
    )
    def research_sessions(limit: int = 20) -> str:
        from bacmap.research.claims import session_effective_data_class
        from bacmap.research.store import ResearchStore

        home = Path(engine.home)
        want = max(1, min(limit, 100))
        fetch_limit = want if profile.allows(DataClass.D4) else 200
        allowed: list[Any] = []
        with ResearchStore(home) as rstore:
            items = rstore.list_sessions(fetch_limit)
            for sess in items:
                eff = int(session_effective_data_class(home, sess, conn=rstore._conn))
                if _allows_level(eff):
                    allowed.append(sess)
                    if len(allowed) >= want:
                        break
        return json.dumps(
            [s.model_dump(mode="json") for s in allowed], ensure_ascii=False
        )

    @server.tool(
        name="bacmap_research_session",
        description=(
            "Get one Research Workbench session: stat table, diagnostics and generated artifact "
            "paths (figure/report/manuscript). P1 output is TEST/UNVERIFIED."
        ),
    )
    def research_session(session_id: str) -> str:
        try:
            view = service.get_session(session_id)
        except ResearchError as exc:
            return _err(exc)
        eff = _session_class(view.session)
        if not _allows_level(eff):
            return _forbidden(
                f"session {session_id} data class D{eff} exceeds MCP profile ceiling"
            )
        payload = view.model_dump(mode="json")
        if not profile.allows(DataClass.D3):
            for art in payload.get("artifacts") or []:
                if isinstance(art, dict):
                    art.pop("path", None)
        return json.dumps(payload, ensure_ascii=False)

    @server.tool(
        name="bacmap_research_figure_spec",
        description=(
            "Get the publication figure contract for a research session: exact counts and "
            "statistics, source IDs, journal style constraints and required provenance. "
            "Numbers must come from this spec; custom plotting scripts run through the mine "
            "sandbox and are attached with hashes. Read-only."
        ),
    )
    def research_figure_spec(session_id: str) -> str:
        try:
            view = service.get_session(session_id)
            eff = _session_class(view.session)
            if not _allows_level(eff):
                return _forbidden(
                    f"session {session_id} data class D{eff} exceeds MCP profile ceiling"
                )
            spec = service.figure_spec(session_id)
        except ResearchError as exc:
            return _err(exc)
        return json.dumps(
            spec.model_dump(mode="json", by_alias=True), ensure_ascii=False
        )

    @server.tool(
        name="bacmap_research_figure_recipes",
        description=(
            "List versioned figure recipes (standard plots, tree rendering, heatmaps, "
            "PCA, volcano, flow diagrams, custom fallback) with language, packages and "
            "status. Choose a stable recipe before writing custom plotting code. Read-only."
        ),
    )
    def research_figure_recipes(executable_only: bool = False) -> str:
        from bacmap.research import recipes

        items = recipes.list_recipes(executable_only=executable_only)
        return json.dumps(
            [recipe.model_dump(mode="json") for recipe in items], ensure_ascii=False
        )

    @server.tool(
        name="bacmap_research_power",
        description=(
            "Sample size / achieved power for a two-proportion comparison (a priori "
            "design): give p1/p2 (or baseline+odds_ratio), optional alpha/power/ratio; "
            "or n1/n2 for achieved power; or a research session_id to reuse its "
            "observed proportions as the design input. Deterministic normal "
            "approximation, no data leaves the workstation. D2; read-only compute."
        ),
    )
    def research_power(
        p1: float | None = None,
        p2: float | None = None,
        baseline: float | None = None,
        odds_ratio: float | None = None,
        n1: int | None = None,
        n2: int | None = None,
        alpha: float = 0.05,
        power: float = 0.80,
        ratio: float = 1.0,
        session_id: str = "",
    ) -> str:
        from bacmap.research import power as power_mod

        if session_id:
            try:
                view = service.get_session(session_id)
            except ResearchError as exc:
                return json.dumps({"error": str(exc)}, ensure_ascii=False)
            eff = _session_class(view.session)
            if not _allows_level(eff):
                return _forbidden(
                    f"session {session_id} data class D{eff} exceeds MCP profile ceiling"
                )
        try:
            payload = power_mod.compute(
                p1=p1,
                p2=p2,
                baseline=baseline,
                odds_ratio=odds_ratio,
                n1=n1,
                n2=n2,
                alpha=alpha,
                power=power,
                ratio=ratio,
                session_id=session_id,
                home=engine.home,
            )
        except (ValueError, ResearchError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(payload, ensure_ascii=False)

    @server.tool(
        name="bacmap_research_reporting_checklist",
        description=(
            "Return the deterministic STROBE-style checklist draft for a study: met/partial/"
            "missing items with evidence IDs. A human must complete the missing narrative and "
            "limitations items. D2; read-only."
        ),
    )
    def research_reporting_checklist(study_id: str) -> str:
        from bacmap.research import reporting

        study_cls = _study_class(study_id)
        if study_cls is not None and not _allows_level(study_cls):
            return _forbidden(
                f"study {study_id} data class D{study_cls} exceeds MCP profile ceiling"
            )
        try:
            checklist = reporting.checklist_for_study(Path(engine.home), study_id)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(
            checklist.model_dump(mode="json", by_alias=True), ensure_ascii=False
        )

    _register_dag_tools(server, engine, profile)
    _register_evidence_tools(server, engine, service, profile)
    _register_analysis_tools(server, engine, profile)
    _register_request_tools(server, engine, profile)
    _register_phylo_tools(server, engine, profile)


def _register_evidence_tools(
    server: MCPServer, engine: Any, service: Any, profile: ProfileSpec
) -> None:
    """D2 evidence edges and figure drafts; read-only."""

    @server.tool(
        name="bacmap_research_figure_drafts",
        description=(
            "List intermediate figure drafts for a research session, including notes, "
            "feedback, status and SHA-256. Humans finalize drafts in the Web console; "
            "this tool is read-only. D2."
        ),
    )
    def research_figure_drafts(session_id: str) -> str:
        from bacmap.research.claims import session_effective_data_class
        from bacmap.research.models import ResearchError

        try:
            view = service.get_session(session_id)
            eff = int(session_effective_data_class(Path(engine.home), view.session))
            if not _mcp_allows_level(profile, eff):
                return json.dumps(
                    {
                        "code": "forbidden",
                        "error": (
                            f"session {session_id} data class D{eff} exceeds "
                            "MCP profile ceiling"
                        ),
                    },
                    ensure_ascii=False,
                )
            drafts = service.list_drafts(session_id)
        except ResearchError as exc:
            return json.dumps({"error": exc.message}, ensure_ascii=False)
        out_drafts: list[dict[str, Any]] = []
        for draft in drafts:
            item = draft.model_dump(mode="json")
            if not profile.allows(DataClass.D3):
                item.pop("path", None)
            out_drafts.append(item)
        return json.dumps(out_drafts, ensure_ascii=False)

    @server.tool(
        name="bacmap_research_evidence",
        description=(
            "List evidence edges for a study/session/object identifier: source, edge type, "
            "target, reason and timestamp. Read-only. D2."
        ),
    )
    def research_evidence(identifier: str) -> str:
        from bacmap.research.store import ResearchObjectStore, ResearchStore

        home = Path(engine.home)
        cls_cache: dict[tuple[str, str], int | None] = {}
        with (
            ResearchObjectStore(home) as store,
            ResearchStore(home, conn=store._conn) as rstore,
        ):
            shared_conn = store._conn
            for probe_kind in (
                "study",
                "session",
                "claim",
                "analysis",
                "request",
                "cohort",
                "plan",
                "experiment",
                "package",
            ):
                cls = _evidence_item_class(
                    store,
                    home,
                    probe_kind,
                    identifier,
                    sessions=rstore,
                    conn=shared_conn,
                    cache=cls_cache,
                )
                if cls is not None:
                    if not _mcp_allows_level(profile, cls):
                        return json.dumps(
                            {
                                "code": "forbidden",
                                "error": (
                                    f"object {identifier} data class D{cls} exceeds "
                                    "MCP profile ceiling"
                                ),
                            },
                            ensure_ascii=False,
                        )
                    break
            edges = store.list_edges_for_id(identifier)
            allowed_edges = []
            for edge in edges:
                src_cls = _evidence_item_class(
                    store,
                    home,
                    edge.src_type,
                    edge.src_id,
                    sessions=rstore,
                    conn=shared_conn,
                    cache=cls_cache,
                )
                dst_cls = _evidence_item_class(
                    store,
                    home,
                    edge.dst_type,
                    edge.dst_id,
                    sessions=rstore,
                    conn=shared_conn,
                    cache=cls_cache,
                )
                # Fail closed: unknown/unmapped edge endpoint types are hidden unless D4.
                eff_src = 4 if src_cls is None else src_cls
                eff_dst = 4 if dst_cls is None else dst_cls
                if not _mcp_allows_level(profile, eff_src):
                    continue
                if not _mcp_allows_level(profile, eff_dst):
                    continue
                allowed_edges.append(edge)
        return json.dumps(
            [edge.model_dump(mode="json") for edge in allowed_edges],
            ensure_ascii=False,
        )


def _register_request_tools(
    server: MCPServer, engine: Any, profile: ProfileSpec
) -> None:
    """D2+ research request drafts; writes only a request, never research objects."""
    from bacmap.research.models import ResearchError

    @server.tool(
        name="bacmap_research_request",
        description=(
            "Propose a research request draft (question, runs, gene/phenotype, analysis "
            "type, optional members/plan spec). This does NOT create Study/Cohort/Plan or "
            "run analysis: a human approves the request in the bacmap Web console. D2+."
        ),
    )
    def research_request(
        question: str,
        pathogen_scope: str = "",
        data_class: int = 2,
        run_ids: list[str] | None = None,
        gene: str = "",
        test_name: str = "",
        analysis: str = "association",
        members: list[dict[str, Any]] | None = None,
        plan_spec: dict[str, Any] | None = None,
        note: str = "",
    ) -> str:
        from bacmap.research.service import ResearchRequestService

        if not _mcp_allows_level(profile, data_class):
            return json.dumps(
                {
                    "code": "forbidden",
                    "error": (
                        f"request data_class D{data_class} exceeds MCP profile ceiling"
                    ),
                },
                ensure_ascii=False,
            )
        analyses: dict[str, Any] = {
            "association": "association",
            "logistic": "logistic",
            "phylo": "phylo",
            "figure": "figure",
        }
        if analysis not in analyses:
            return json.dumps(
                {"error": f"unknown analysis: {analysis!r}"}, ensure_ascii=False
            )
        try:
            request_obj = ResearchRequestService(Path(engine.home)).propose_request(
                question,
                pathogen_scope=pathogen_scope,
                data_class=data_class,
                run_ids=list(run_ids or []),
                gene=gene,
                test_name=test_name,
                analysis=analyses[analysis],
                members=list(members or []),
                plan_spec=dict(plan_spec or {}),
                note=note,
                actor=profile.actor,
            )
        except (ValueError, ResearchError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(request_obj.model_dump(mode="json"), ensure_ascii=False)

    @server.tool(
        name="bacmap_research_requests",
        description=(
            "List research request drafts (default: proposed). Read-only; use "
            "bacmap_research_request to propose a new one. D2+."
        ),
    )
    def research_requests(status: str = "proposed", limit: int = 20) -> str:
        from bacmap.research.service import ResearchRequestService

        want = max(1, min(limit, 100))
        fetch_limit = want if profile.allows(DataClass.D4) else 500
        try:
            items = ResearchRequestService(Path(engine.home)).list_requests(
                status=status or None, limit=fetch_limit
            )
        except (ValueError, ResearchError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        allowed = [
            item for item in items if _mcp_allows_level(profile, item.data_class)
        ][:want]
        return json.dumps(
            [item.model_dump(mode="json") for item in allowed], ensure_ascii=False
        )


def _register_analysis_tools(
    server: MCPServer, engine: Any, profile: ProfileSpec
) -> None:
    """D2 persisted analysis results; read-only."""

    def _study_class(home: Path, study_id: str) -> int:
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(home) as store:
            try:
                return int(store.get_study(study_id).data_class)
            except KeyError:
                return 4

    def _record_effective_class(study_cls: int, record: Any) -> int:
        atype = str(record.analysis_type or "").strip().lower()
        min_cls = 3 if atype in _D3_ANALYSIS_TYPES else 2
        return max(study_cls, min_cls)

    @server.tool(
        name="bacmap_research_analyses",
        description=(
            "List persisted analysis results for a study (logistic/power/phylo "
            "etc.), with result hashes and timestamps. Read-only. D2."
        ),
    )
    def research_analyses(
        study_id: str, analysis_type: str = "", limit: int = 50
    ) -> str:
        from bacmap.research.analyses import ResearchAnalysisService

        home = Path(engine.home)
        want = max(1, min(limit, 100))
        fetch_limit = want if profile.allows(DataClass.D4) else 500
        try:
            items = ResearchAnalysisService(home).list_analyses(
                study_id, analysis_type or None, fetch_limit
            )
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        if not items:
            return json.dumps([], ensure_ascii=False)
        study_cls = _study_class(home, study_id)
        allowed = [
            _sanitize_analysis_payload(item, profile, home=home)
            for item in items
            if _mcp_allows_level(profile, _record_effective_class(study_cls, item))
        ][:want]
        return json.dumps(allowed, ensure_ascii=False)

    @server.tool(
        name="bacmap_research_analysis",
        description=(
            "Get one persisted analysis result by analysis_id: params, result, input hashes "
            "and provenance. Read-only. D2."
        ),
    )
    def research_analysis(analysis_id: str) -> str:
        from bacmap.research.analyses import ResearchAnalysisService

        home = Path(engine.home)
        try:
            record = ResearchAnalysisService(home).get_analysis(analysis_id)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        eff = _record_effective_class(_study_class(home, record.study_id), record)
        if not _mcp_allows_level(profile, eff):
            return json.dumps(
                {
                    "code": "forbidden",
                    "error": (
                        f"analysis {analysis_id} data class D{eff} exceeds "
                        "MCP profile ceiling"
                    ),
                },
                ensure_ascii=False,
            )
        return json.dumps(
            _sanitize_analysis_payload(record, profile, home=home), ensure_ascii=False
        )


def _register_phylo_tools(
    server: MCPServer, engine: Any, profile: ProfileSpec
) -> None:
    """D3 phylogenetic planning tools; only local-trusted profiles see them."""
    if not profile.allows(DataClass.D3):
        return
    home = Path(engine.home)

    @server.tool(
        name="bacmap_research_phylo_profile",
        description=(
            "Summarise an alignment for phylogenetic planning: taxa, sites, missing data, "
            "variable/informative sites, dates and warnings. D3; local-trusted only. "
            "Read-only."
        ),
    )
    def research_phylo_profile(alignment: str, dates_file: str = "") -> str:
        from bacmap.research import phylo

        try:
            safe_alignment = _safe_research_input_path(home, alignment, "alignment")
            safe_dates = (
                _safe_research_input_path(home, dates_file, "dates_file")
                if dates_file.strip()
                else None
            )
            result = phylo.profile_alignment(
                str(safe_alignment), dates=str(safe_dates) if safe_dates else None
            )
        except (phylo.PhyloError, ValueError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(
            result.model_dump(mode="json", by_alias=True), ensure_ascii=False
        )

    @server.tool(
        name="bacmap_research_phylo_plan",
        description=(
            "Return a deterministic starting PhyloPlan (IQ-TREE ML or BEAST2 Bayesian) "
            "from an alignment profile. The agent may revise the plan; bacmap validates "
            "it before rendering XML. D3; local-trusted only."
        ),
    )
    def research_phylo_plan(
        alignment: str, goal: str = "bayesian", dates_file: str = ""
    ) -> str:
        from bacmap.research import phylo

        if goal not in {"ml", "bayesian"}:
            return json.dumps({"error": f"unknown goal: {goal!r}"}, ensure_ascii=False)
        try:
            safe_alignment = _safe_research_input_path(home, alignment, "alignment")
            safe_dates = (
                _safe_research_input_path(home, dates_file, "dates_file")
                if dates_file.strip()
                else None
            )
            profile_obj = phylo.profile_alignment(
                str(safe_alignment), dates=str(safe_dates) if safe_dates else None
            )
            plan = phylo.recommend_plan(
                profile_obj, "ml" if goal == "ml" else "bayesian"
            )
        except (phylo.PhyloError, ValueError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(
            {
                "profile": profile_obj.model_dump(mode="json", by_alias=True),
                "plan": plan.model_dump(mode="json", by_alias=True),
            },
            ensure_ascii=False,
        )

    @server.tool(
        name="bacmap_research_logistic",
        description=(
            "Fit a multivariable logistic regression from a CSV/TSV table: outcome must be "
            "0/1, predictors are numeric columns. Returns coefficients, odds ratios, 95% CIs, "
            "p-values and diagnostics. D3; local-trusted only. Deterministic, read-only."
        ),
    )
    def research_logistic(
        data_path: str, outcome: str, predictors: list[str]
    ) -> str:
        from bacmap.research import regression

        try:
            safe_data = _safe_research_input_path(home, data_path, "data_path")
            rows, outcomes, dropped = regression.load_table(
                str(safe_data), outcome, predictors
            )
            result = regression.fit_logistic(rows, outcomes, predictors)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(
            {
                "schema": "bacmap.logistic_regression/1",
                "n": result.n,
                "events": result.events,
                "dropped": dropped,
                "result": result.model_dump(mode="json"),
            },
            ensure_ascii=False,
        )
