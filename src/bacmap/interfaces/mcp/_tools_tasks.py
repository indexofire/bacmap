"""Task, plan, record, database, capability, prompt, and skill registrations for MCP."""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from bacmap.interfaces.mcp._server_security import (
    _gate_summary,
    _owns_task,
    _plan_confirmation_prompt,
    _read_confined_skill_md,
    _redacted_failure,
    _scrub_mcp_host_paths,
    _serialize_task_status,
    _skill_reader,
    _validate_species_db_selectors,
)
from bacmap.interfaces.mcp.profiles import ProfileSpec
from bacmap.tools.spec import DataClass, ToolContext

logger = logging.getLogger("bacmap.interfaces.mcp.server")


def _register_gaxis_upstream(
    server: MCPServer,
    profile: ProfileSpec,
    *,
    read_only: bool = False,
    home: Path | None = None,
) -> None:
    """可选：把本地 gaxis 服务的工具挂成 ``bacmap_chart_*``（ADR-03 薄适配器）。

    未配置 ``BACMAP_GAXIS_URL`` 或未安装 gaxis 时静默跳过——bacmap 行为不变。
    数据级别裁剪在适配器内完成（注册期 + 调用期双重 fail-closed）；带副作用、
    执行沙箱或联网的 gaxis 工具一律不注册（含只读/local-trusted 模式）。
    """
    try:
        from bacmap.interfaces.mcp.upstream.gaxis import (
            build_upstream,
            is_exposable_spec,
        )
    except ImportError as exc:  # gaxis 未安装：不影响 bacmap 自身
        logger.info("gaxis upstream skipped (%s)", exc)
        return
    upstream = build_upstream(profile, home=home)
    if upstream is None:
        return
    try:
        specs = [
            spec
            for spec in upstream.visible_specs()
            if upstream.allows(spec) and is_exposable_spec(spec)
        ]
        if read_only:
            specs = [spec for spec in specs if is_exposable_spec(spec)]
        names = upstream.register(server, specs=specs)
    except Exception as exc:
        logger.warning("gaxis upstream not registered: %s", exc)
        return
    logger.info(
        "gaxis upstream: %d tool(s) exposed at ceiling %s",
        len(names),
        profile.max_data_class.name,
    )


def _register_role_prompts(server: MCPServer) -> None:
    """角色说明书经 MCP prompts 暴露（ADR-12：外部助手获得领域指导）。

    外部 agent 不受 ``role.yaml`` 的权限字段约束，实际权限由 MCP Profile 决定；
    因此这里使用 ``audience="external"`` 的说明书，避免把内部权限声明误当成强制。
    """
    from bacmap.agent import roledef

    for role in roledef.list_roles():

        def _prompt(role_name: str = role) -> str:
            return roledef.build_system_prompt(role_name, audience="external")

        _prompt.__name__ = f"bacmap_role_{role}"
        _prompt.__doc__ = f"bacmap {role} 角色说明书：全局原则 + SKILL 指导"
        server.prompt(
            name=f"bacmap_role_{role}",
            description=(
                f"bacmap {role} 角色说明书：全局原则 + SKILL 指导。"
                "外部智能体以该角色使用 bacmap 工具前应先取此说明；"
                "实际权限由 MCP Profile 决定。"
            ),
        )(_prompt)


def _register_typed_tool(
    server: MCPServer, spec: Any, model: type, profile: ProfileSpec
) -> None:
    def _fn(params: Any) -> str:
        # 调用层二次校验（防御纵深）：发现层已按 Profile 过滤，此处再拒一次。
        if not profile.allows(spec.output_data_class):
            return json.dumps(
                {
                    "error": f"{spec.name} exceeds profile data class "
                    f"{profile.max_data_class.name}"
                },
                ensure_ascii=False,
            )
        result = spec.call(
            params,
            ToolContext(
                role=profile.profile.value,
                actor=profile.actor,
                profile=profile.profile.value,
            ),
        )
        return json.dumps(result.wire_payload(), ensure_ascii=False)

    # 运行时注解必须是输入模型：MCP SDK 据此构建 JSON Schema（模型即契约）。
    # 静态上用 Any（动态模型无静态类型），故此处显式补注解，而非抑制类型检查。
    _fn.__annotations__["params"] = model
    _fn.__name__ = spec.name
    _fn.__doc__ = spec.description
    server.tool(name=spec.name, description=spec.description)(_fn)


def _register_task_tools(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:
    from bacmap.tasks.spec import TaskId, TaskType

    actor = profile.actor

    @server.tool(
        name="bacmap_submit_task",
        description=(
            "直接提交任务（兼容入口；新客户端请优先用 bacmap_create_plan，经用户在 bacmap 中"
            "确认后执行）。task_type: analyze（基因组分析）| curate（特征库构建）。"
            "analyze 需要 samples（样本 ID 列表）；curate 可选 scope（pathogen 等筛选）。"
            "返回 task_id，用 bacmap_task_status 轮询；可传 callback_url（本机 HTTP 端点）"
            "在 step/进度/终态时接收 POST 通知。"
        ),
    )
    def submit_task(
        task_type: str,
        samples: list[str] | None = None,
        scope: dict[str, Any] | None = None,
        callback_url: str = "",
        annotation: bool | None = None,
    ) -> str:
        try:
            tt = TaskType(task_type)
        except ValueError:
            return json.dumps(
                {"error": f"unknown task_type: {task_type!r}"}, ensure_ascii=False
            )
        # MCP 提交仅支持 analyze/curate（mine/write 属开放路径，需要 script/draft 等
        # 参数，经内建智能体或 Web 提交；此处暴露会退化为空任务）。
        if tt not in (TaskType.ANALYZE, TaskType.CURATE):
            return json.dumps(
                {
                    "error": f"task_type {tt.value!r} is not submittable via MCP "
                    f"(use analyze or curate)"
                },
                ensure_ascii=False,
            )
        if samples:
            # P2-2：样本 ID 直接进 results/ 路径拼接——白名单校验，拒绝遍历串。
            from bacmap.tools._common import _validate_sample_id

            bad = [s for s in samples if not _validate_sample_id(s)]
            if bad:
                return json.dumps(
                    {"error": f"invalid sample id(s): {bad!r}"}, ensure_ascii=False
                )
        params: dict[str, Any] = {}
        if samples:
            params["samples"] = samples
        if scope:
            params["scope"] = scope
        if annotation is not None and tt is TaskType.ANALYZE:
            params["annotation"] = bool(annotation)
        if callback_url:
            from bacmap.tasks.notifications import validate_callback_url

            try:
                validate_callback_url(callback_url)
            except ValueError as exc:
                return json.dumps({"error": str(exc)}, ensure_ascii=False)
            params["callback_url"] = callback_url
        try:
            # 提交者身份由服务端（Profile/传输）决定，不接受客户端自填（审计链）。
            tid = engine.submit(tt, params, actor)
        except (ValueError, NotImplementedError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps({"task_id": tid, "state": "running"}, ensure_ascii=False)

    @server.tool(
        name="bacmap_task_status",
        description=(
            "查询本客户端提交的任务状态（直接提交或由本客户端创建的计划派生；"
            "state: running/succeeded/failed/awaiting_approval/cancelled）。"
        ),
    )
    def task_status(task_id: str) -> str:
        try:
            task = engine.get_task(TaskId(task_id))
            st = engine.status(TaskId(task_id))
        except KeyError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        if not _owns_task(engine, task, profile.actor):
            return json.dumps(
                {
                    "code": "forbidden",
                    "error": "only tasks submitted by this client can be read",
                },
                ensure_ascii=False,
            )
        return _serialize_task_status(st, profile, home=Path(engine.home))


def _register_plan_tools(  # noqa: C901
    server: MCPServer, engine: Any, profile: ProfileSpec
) -> None:
    """计划工具（ADR-21）：Harness 创建/修订/查询；确认只在可信界面或服务端预授权策略。"""
    from bacmap.agent.sandbox.access import (
        InputPathError,
        reject_protected_home_path,
        validate_input_path,
    )
    from bacmap.application.errors import ApplicationError
    from bacmap.application.plans import PlanRecord, PlanService
    from bacmap.interfaces.mcp import confirm as confirm_helpers
    from bacmap.tasks.params import (
        AnalyzeParams,
        MineParams,
        PlannableTask,
        ResearchParams,
    )

    actor = profile.actor
    service = PlanService(engine, Path(engine.db))

    def _declared_task_paths(tasks: list[PlannableTask]) -> set[str]:
        declared: set[str] = set()
        for task in tasks:
            for attr in ("fasta_dir", "fastq_dir", "data_path", "code_path", "source"):
                val = getattr(task, attr, None)
                if isinstance(val, str) and val.strip():
                    declared.add(val.strip())
            for item in getattr(task, "input_paths", ()) or ():
                if isinstance(item, str) and item.strip():
                    declared.add(item.strip())
        return declared

    def _out(rec: PlanRecord) -> str:
        data = rec.model_dump(mode="json")
        if not profile.allows(DataClass.D2):
            if rec.inputs:
                declared = _declared_task_paths(rec.tasks)
                redacted_inputs: dict[str, str] = {}
                server_idx = 0
                for key in rec.inputs:
                    if key in declared:
                        redacted_inputs[key] = "<withheld>"
                    else:
                        server_idx += 1
                        redacted_inputs[f"server_input_{server_idx}"] = "<withheld>"
                data["inputs"] = redacted_inputs
                data["inputs_withheld"] = True
            else:
                data["inputs_withheld"] = False
            data["confirmed_by"] = ""
            if rec.message:
                data["message"] = ""
                data["failure"] = _redacted_failure(rec.message)
        else:
            if not profile.allows(DataClass.D3):
                if rec.inputs:
                    declared = _declared_task_paths(rec.tasks)
                    masked_inputs: dict[str, str] = {}
                    server_idx = 0
                    for key, fingerprint in rec.inputs.items():
                        if key in declared:
                            masked_inputs[key] = fingerprint
                        else:
                            server_idx += 1
                            masked_inputs[f"server_input_{server_idx}"] = fingerprint
                    data["inputs"] = masked_inputs
                if rec.confirmed_by and not rec.confirmed_by.startswith(
                    ("policy:", "local-dialog")
                ):
                    data["confirmed_by"] = ""
            if rec.message and profile.max_data_class < DataClass.D4:
                from bacmap.agent.llm.gateway import classify_text_data_class

                if classify_text_data_class(rec.message) > profile.max_data_class:
                    data["message"] = ""
                    data["failure"] = _redacted_failure(rec.message)
                else:
                    data["message"] = _scrub_mcp_host_paths(
                        rec.message, Path(engine.home)
                    )
        if rec.state.value == "awaiting_confirmation":
            data["confirm_url"] = confirm_helpers.confirm_url(rec.plan_id, rec.version)
            data["next_step"] = (
                "Ask the user to review and confirm this exact version in bacmap itself: "
                f"`bacmap plan confirm {rec.plan_id} --version {rec.version} "
                f"--hash {rec.short_hash}` (or the Web console). You cannot confirm it; "
                "poll bacmap_get_plan for task_ids after confirmation."
            )
        return json.dumps(data, ensure_ascii=False)

    def _err(exc: ApplicationError) -> str:
        return json.dumps(exc.to_dict(), ensure_ascii=False)

    def _maybe_auto_confirm(rec: PlanRecord) -> PlanRecord:
        if confirm_helpers.auto_confirm_allows(Path(engine.home), rec.tasks):
            return service.confirm(
                rec.plan_id, rec.version, rec.plan_hash, confirm_helpers.AUTO_ACTOR
            )
        return rec

    def _validate_mcp_plan_tasks(tasks: list[PlannableTask]) -> str | None:
        from bacmap.core.pipeline.definitions import SAFE_PIPELINE_NAME_RE

        home_root = Path(engine.home).resolve()
        for task in tasks:
            if (
                isinstance(task, AnalyzeParams)
                and task.pipeline
                and not SAFE_PIPELINE_NAME_RE.match(task.pipeline)
            ):
                return (
                    "MCP analyze tasks must reference a registered pipeline template name "
                    f"(got {task.pipeline!r}); arbitrary host YAML paths are not allowed"
                )
            if isinstance(task, AnalyzeParams) and task.species_db:
                bad_db = _validate_species_db_selectors(
                    task.species_db, home_root, profile
                )
                if bad_db is not None:
                    return bad_db
            host_paths: list[str] = []
            if isinstance(task, AnalyzeParams):
                host_paths.extend(p for p in (task.fasta_dir, task.fastq_dir) if p)
            elif isinstance(task, MineParams):
                host_paths.extend(p for p in task.input_paths if p)
            elif isinstance(task, ResearchParams):
                host_paths.extend(p for p in (task.data_path, task.code_path) if p)
                src = str(task.source or "").strip()
                if src and not src.lower().startswith(("http://", "https://")):
                    host_paths.append(src)
            for raw_path in host_paths:
                try:
                    resolved = validate_input_path(raw_path)
                    reject_protected_home_path(resolved, home_root)
                except InputPathError as exc:
                    detail = (
                        str(exc)
                        if profile.allows(DataClass.D4)
                        else _scrub_mcp_host_paths(str(exc), home_root)
                    )
                    return f"rejected plan input path: {detail}"
        return None

    @server.tool(
        name="bacmap_create_plan",
        description=(
            "Create an analysis plan with typed parameters. Nothing runs until the user confirms "
            "this exact version in the bacmap CLI or Web console, unless an administrator has "
            "enabled the server-side auto-confirm policy. analyze takes exactly one of "
            "samples / fasta_dir / fastq_dir and supports optional pipeline, skip_steps "
            "(e.g. ['qc'] when reads are already clean data, ['annotation'], ['snp']), "
            "typed tool_params (fastp / shovill / flye / unicycler; flye.min_overlap defaults "
            "to auto, pass 0 to force auto), and input_assumptions (recorded for review); "
            "curate takes scope; mine takes objective + script "
            "(runs in the sandbox, no network) + optional absolute input_paths; write takes "
            "objective + draft. Returns plan_id, version and plan_hash; the user reviews full "
            "parameters (skipped steps, tool overrides, script/draft) before confirming."
        ),
    )
    def create_plan(
        tasks: list[PlannableTask], rationale: str = "", callback_url: str = ""
    ) -> str:
        from bacmap.tasks.notifications import register_watch, validate_callback_url

        bad_task = _validate_mcp_plan_tasks(tasks)
        if bad_task is not None:
            return json.dumps({"error": bad_task}, ensure_ascii=False)
        if callback_url:
            try:
                validate_callback_url(callback_url)
            except ValueError as exc:
                return json.dumps({"error": str(exc)}, ensure_ascii=False)
        try:
            rec = service.create(tasks, rationale, actor)
            if callback_url:
                register_watch(engine.home, "plan", rec.plan_id, callback_url)
            return _out(_maybe_auto_confirm(rec))
        except ApplicationError as exc:
            return _err(exc)

    @server.tool(
        name="bacmap_revise_plan",
        description=(
            "Replace the tasks of an unconfirmed or rejected plan. Creates a new version; the "
            "previous version can no longer be confirmed."
        ),
    )
    def revise_plan(
        plan_id: str, tasks: list[PlannableTask], rationale: str = ""
    ) -> str:
        bad_task = _validate_mcp_plan_tasks(tasks)
        if bad_task is not None:
            return json.dumps({"error": bad_task}, ensure_ascii=False)
        try:
            if service.get(plan_id).created_by != actor:
                return json.dumps(
                    {
                        "code": "forbidden",
                        "error": "only the MCP client that created this plan may revise it",
                    },
                    ensure_ascii=False,
                )
            rec = service.revise(plan_id, tasks, rationale, actor)
            return _out(_maybe_auto_confirm(rec))
        except ApplicationError as exc:
            return _err(exc)

    if actor.startswith("mcp-stdio"):
        _register_local_confirm(server, service, actor, _out)

    @server.tool(
        name="bacmap_get_plan",
        description=(
            "Get a plan (latest version unless version is given): state "
            "(awaiting_confirmation / submitted / rejected / superseded / failed), parameters, "
            "plan_hash and, once confirmed, task_ids to poll with bacmap_task_status."
        ),
    )
    def get_plan(plan_id: str, version: int | None = None) -> str:
        try:
            rec = service.get(plan_id, version)
            if rec.created_by != actor:
                # 计划参数可能含脚本/草稿（D3/D4）；跨客户端读取按最小权限拒绝。
                return json.dumps(
                    {
                        "code": "forbidden",
                        "error": "only the MCP client that created this plan may read it",
                    },
                    ensure_ascii=False,
                )
            return _out(rec)
        except ApplicationError as exc:
            return _err(exc)


def _register_capabilities(
    server: MCPServer, profile: ProfileSpec, *, read_only: bool = False
) -> None:
    """能力协商：客户端在调用前了解 Profile、可计划任务与长任务机制（ADR-12）。"""
    from importlib.metadata import version as _version

    @server.tool(
        name="bacmap_capabilities",
        description=(
            "This bacmap instance's capabilities: server version, MCP profile and the highest "
            "data class it may return, read-only mode, plannable task types, the recommended "
            "write path, and how long-running tasks are represented. Call this first."
        ),
    )
    def capabilities() -> str:
        return json.dumps(
            {
                "server": "bacmap",
                "bacmap_version": _version("bacmap"),
                "api": "mcp",
                "profile": profile.profile.value,
                "max_data_class": profile.max_data_class.name,
                "read_only": read_only,
                "write_paths_available": not read_only,
                "plannable_task_types": [
                    "analyze",
                    "reanalyze",
                    "curate",
                    "mine",
                    "write",
                    "research",
                ],
                "recommended_write_path": (
                    "bacmap_create_plan -> user confirms in bacmap CLI/Web -> "
                    "bacmap_get_plan -> bacmap_task_status"
                ),
                "local_confirmation_available": (
                    not read_only and profile.actor.startswith("mcp-stdio")
                ),
                "long_running": (
                    "explicit task handles; callback_url (loopback) or "
                    "bacmap_task_notifications long-poll for step/progress/finished"
                ),
                # 2026-07-28 规范把 Tasks 移为官方扩展；Python SDK 2.3 尚未实现，
                # 因此 bacmap 继续用显式句柄，语义对齐该扩展以便日后迁移。
                "tasks_extension": "unsupported_by_sdk",
            },
            ensure_ascii=False,
        )


def _register_local_confirm(
    server: MCPServer, service: Any, actor: str, format_plan: Any
) -> None:
    """B：本地系统弹窗确认（仅 stdio；人的点击即确认事实，审计 actor=local-dialog）。"""
    from bacmap.application.errors import ApplicationError
    from bacmap.application.plans import PlanState
    from bacmap.interfaces.mcp import confirm as confirm_helpers

    def _err(exc: ApplicationError) -> str:
        return json.dumps(exc.to_dict(), ensure_ascii=False)

    @server.tool(
        name="bacmap_confirm_plan_locally",
        description=(
            "Open a local confirmation dialog on the bacmap workstation (stdio sessions only) "
            "showing the full plan parameters, rationale, input fingerprints, id, version and "
            "hash. Only the human's click confirms; if no dialog is available the reply "
            "contains the Web confirm_url instead."
        ),
    )
    def confirm_plan_locally(plan_id: str, version: int) -> str:
        if not actor.startswith("mcp-stdio"):
            return json.dumps(
                {
                    "code": "forbidden",
                    "error": "local confirmation is only available over stdio",
                },
                ensure_ascii=False,
            )
        try:
            rec = service.get(plan_id, version)
        except ApplicationError as exc:
            return _err(exc)
        if rec.created_by != actor:
            return json.dumps(
                {
                    "code": "forbidden",
                    "error": "only the MCP client that created this plan may confirm it locally",
                },
                ensure_ascii=False,
            )
        if rec.state is not PlanState.AWAITING_CONFIRMATION:
            return json.dumps(
                {
                    "code": "conflict",
                    "error": (
                        f"plan {plan_id} v{version} is {rec.state.value}; "
                        "only awaiting_confirmation plans can be confirmed locally"
                    ),
                },
                ensure_ascii=False,
            )
        prompt = _plan_confirmation_prompt(rec)
        if confirm_helpers.ask_local_confirmation(prompt) is True:
            try:
                return str(
                    format_plan(
                        service.confirm(
                            plan_id,
                            version,
                            rec.plan_hash,
                            confirm_helpers.DIALOG_ACTOR,
                        )
                    )
                )
            except ApplicationError as exc:
                return _err(exc)
        return json.dumps(
            {
                "code": "conflict",
                "error": "cancelled or no local dialog available",
                "confirm_url": confirm_helpers.confirm_url(plan_id, version),
            },
            ensure_ascii=False,
        )


def _register_record_tool(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:
    """数据管理（v1.8.4）：D4 Profile 下允许智能体经任务层录入元数据/化验/知识库。"""
    if not profile.allows(DataClass.D4):
        return

    from bacmap.tasks.records import parse_record
    from bacmap.tasks.spec import TaskType

    @server.tool(
        name="bacmap_record_data",
        description=(
            "Record data through the task layer (audited). record.kind is one of: metadata "
            "(strain_id, sample_id, fields, extra, replace), specimen_metadata (specimen_id, "
            "data, replace), library_metadata (library_id, data, replace), lab_result "
            "(strain_id, category, test_name, result, optional unit/method/interpretation/"
            "standard/tested_date/tested_by/lab/notes/extra), lab_result_update (result_id, "
            "fields), lab_result_delete (result_id), metadata_delete (strain_id), "
            "specimen_metadata_delete (specimen_id), library_metadata_delete (library_id), "
            "specimen_create (specimen_id, origin, note), isolate_create (isolate_id, "
            "specimen_id?, lineage_id?, passage?), knowledge_import (title, authors, year, "
            "source, identifier, content, entry_kind), knowledge_approve (entry_id), "
            "specimen_assign (specimen_id, isolates[], datasets[]). Knowledge entries are "
            "staged until approved."
        ),
    )
    def record_data(record: dict[str, Any]) -> str:
        payload = dict(record)
        # 归属只能由审核/受控 Web 流程注入，MCP 客户端不得自报 owner。
        payload.pop("owner_user_id", None)
        if payload.get("kind") == "batch":
            raw_rows = payload.get("rows")
            if isinstance(raw_rows, list):
                payload["rows"] = [
                    {k: v for k, v in row.items() if k != "owner_user_id"}
                    if isinstance(row, dict)
                    else row
                    for row in raw_rows
                ]
        payload.setdefault("kind", "")
        try:
            parse_record(payload)
        except ValueError as exc:
            return json.dumps(
                {"code": "validation_error", "error": str(exc)}, ensure_ascii=False
            )
        try:
            tid = engine.submit(TaskType.RECORD, payload, profile.actor)
        except ValueError as exc:
            return json.dumps(
                {"code": "validation_error", "error": str(exc)}, ensure_ascii=False
            )
        return json.dumps(
            {"task_id": tid, "kind": payload["kind"], "state": "running"},
            ensure_ascii=False,
        )


def _register_skill_resources(server: MCPServer, home: Path | None = None) -> None:
    """角色说明书以 skill:// 资源发布（agentskills.io 原文 + sha256 摘要，ADR-12/21）。

    v1.10.20：同时发布用户安装的领域技能（``<home>/skills/<name>/SKILL.md``，
    如 figures4papers 的 figure-maker 作图技能）——角色技能在包内、领域技能在
    本机数据目录，两者同以 ``skill://bacmap/<name>/…`` 分发；目录缺失时静默跳过。
    ``home`` 缺省回退导入期 ``BACMAP_HOME``；引擎注入的实例应传入 ``engine.home``，
    否则 --home/多实例部署下会读到错误的数据目录。
    """
    import hashlib

    from bacmap.agent import roledef

    def _publish(uri: str, name: str, description: str, text: str) -> None:
        server.resource(
            uri,
            name=name,
            description=description,
            mime_type="text/markdown",
            meta={"sha256": hashlib.sha256(text.encode()).hexdigest()},
        )(_skill_reader(text))

    for role in roledef.list_roles():
        text = roledef.skill_markdown(role)
        _publish(
            f"skill://bacmap/{role}/SKILL.md",
            name=f"bacmap-{role}-skill",
            description=f"bacmap {role} 角色说明书（SKILL.md 原文）",
            text=text,
        )

    if home is None:
        from bacmap.config import BACMAP_HOME

        home = Path(BACMAP_HOME)
    skills_dir = home / "skills"
    if not skills_dir.is_dir():
        return
    try:
        skills_root = skills_dir.resolve(strict=True)
    except OSError:
        return

    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        skill = skill_md.parent.name
        skill_text = _read_confined_skill_md(skill_md, skills_root)
        if skill_text is None:
            continue
        _publish(
            f"skill://bacmap/{skill}/SKILL.md",
            name=f"bacmap-{skill}-skill",
            description=f"bacmap 领域技能 {skill}（SKILL.md 原文，用户安装）",
            text=skill_text,
        )
        refs = skill_md.parent / "references"
        try:
            resolved_refs = refs.resolve(strict=True)
        except OSError:
            continue
        if not resolved_refs.is_dir() or not resolved_refs.is_relative_to(skills_root):
            continue
        for ref in sorted(refs.glob("*.md")):
            ref_text = _read_confined_skill_md(ref, skills_root)
            if ref_text is None:
                continue
            _publish(
                f"skill://bacmap/{skill}/references/{ref.name}",
                name=f"bacmap-{skill}-{ref.stem}",
                description=f"bacmap 领域技能 {skill} 参考：{ref.stem}",
                text=ref_text,
            )


def _register_database_tool(
    server: MCPServer, engine: Any, profile: ProfileSpec
) -> None:
    """Read-only database preflight for agent planning (D1; no sample paths)."""
    if not profile.allows(DataClass.D1):
        return

    @server.tool(
        name="bacmap_database_status",
        description=(
            "Read-only preflight of local databases/references required by an analyze run. "
            "Returns missing resource names and exact install commands; never downloads. "
            "'decisions' lists typing schemes the catalog has for these species but the "
            "species never declared (that step would silently write N/A) — surface them to "
            "the user and ask whether to download/enable; cached=true means it is already "
            "downloaded and only needs `bacmap selection select`. D1."
        ),
    )
    def database_status(samples: list[str], annotation: bool = True) -> str:
        from bacmap.core.pipeline.resources import preflight_resources

        home_path = Path(engine.home)
        home_variants = tuple(
            dict.fromkeys((str(home_path.resolve()), str(home_path)))
        )

        def _scrub_home(text: str) -> str:
            out = str(text or "")
            for prefix in home_variants:
                if prefix:
                    out = out.replace(prefix, "$BACMAP_HOME")
            return out

        report = preflight_resources(home_path, list(samples), annotation=annotation)
        warning_text = _scrub_home(report.warning)
        if not profile.allows(DataClass.D2) and warning_text:
            warning_text = (
                "preflight warning (sample details withheld under D1 profile)"
            )
        payload = {
            "ok": report.ok,
            "missing": [
                {
                    "name": item.name,
                    "kind": item.kind,
                    "install": _scrub_home(item.install),
                }
                for item in report.missing
            ],
            "checked": [item.name for item in report.checked],
            "skipped": [item.name for item in report.skipped],
            "decisions": [
                {
                    "name": item.name,
                    "kind": item.kind,
                    "install": _scrub_home(item.install),
                    "cached": item.present,
                    "detail": (
                        _scrub_home(item.detail)
                        if profile.allows(DataClass.D2)
                        else ""
                    ),
                }
                for item in report.decisions
            ],
            "warning": warning_text,
        }
        return json.dumps(payload, ensure_ascii=False)


def _register_task_control_tools(  # noqa: C901
    server: MCPServer, engine: Any, profile: ProfileSpec
) -> None:
    from bacmap.tasks.spec import TaskId

    def _err(code: str, message: str) -> str:
        return json.dumps({"code": code, "error": message}, ensure_ascii=False)

    @server.tool(
        name="bacmap_task_cancel",
        description=(
            "Cancel a running task that this client submitted (directly or through a plan it "
            "created). Finished tasks cannot be cancelled."
        ),
    )
    def task_cancel(task_id: str) -> str:
        try:
            task = engine.get_task(TaskId(task_id))
        except KeyError:
            return _err("not_found", f"no such task: {task_id}")
        if not _owns_task(engine, task, profile.actor):
            return _err(
                "forbidden", "only tasks submitted by this client can be cancelled"
            )
        try:
            engine.cancel(TaskId(task_id))
        except ValueError as exc:
            return _err("conflict", str(exc))
        return _serialize_task_status(
            engine.status(TaskId(task_id)), profile, home=Path(engine.home)
        )

    @server.tool(
        name="bacmap_task_result",
        description=(
            "Result summary of this client's finished task: state, run_id and gate verdicts "
            "(per sample when this profile may see single-strain data, otherwise counts only). "
            "Large files and reports are not returned; open them in the bacmap Web console."
        ),
    )
    def task_result(task_id: str) -> str:
        try:
            task = engine.get_task(TaskId(task_id))
            st = engine.status(TaskId(task_id))
            result = engine.workflow_result(TaskId(task_id))
        except KeyError:
            return _err("not_found", f"no such task: {task_id}")
        if not _owns_task(engine, task, profile.actor):
            return _err("forbidden", "only tasks submitted by this client can be read")
        out: dict[str, Any] = {
            "task_id": task_id,
            "state": st.state.value,
            "finished": False,
        }
        if result is not None:
            out["finished"] = True
            out["run_id"] = result.get("run_id")
            out.update(_gate_summary(result, profile))
        return json.dumps(out, ensure_ascii=False)

    @server.tool(
        name="bacmap_task_watch",
        description=(
            "Register a local HTTP callback for an existing task. The callback receives POST "
            "JSON on step/progress/finished events (D1 metadata only: task_id, state, step, "
            "progress_pct). Loopback hosts only unless BACMAP_NOTIFY_ALLOWED_HOSTS is set."
        ),
    )
    def task_watch(task_id: str, callback_url: str) -> str:
        from bacmap.tasks.notifications import register_watch

        try:
            task = engine.get_task(TaskId(task_id))
        except KeyError:
            return _err("not_found", f"no such task: {task_id}")
        if not _owns_task(engine, task, profile.actor):
            return _err(
                "forbidden", "only tasks submitted by this client can be watched"
            )
        try:
            watch_id = register_watch(engine.home, "task", task_id, callback_url)
        except ValueError as exc:
            return _err("validation_error", str(exc))
        return json.dumps({"task_id": task_id, "watch_id": watch_id})

    @server.tool(
        name="bacmap_task_notifications",
        description=(
            "Read task notifications from the durable outbox (submitted/step/progress/finished). "
            "Pass after=cursor from the previous call; task_id or plan_id limits the scope; "
            "wait_seconds (0-30) long-polls for the next event. Notifications contain D1 "
            "metadata only; use bacmap_task_status/result for details."
        ),
    )
    async def task_notifications(
        after: int = 0,
        task_id: str = "",
        plan_id: str = "",
        wait_seconds: int = 0,
    ) -> str:
        import time as _time

        from bacmap.tasks import notifications

        def _check_access() -> str | None:
            if task_id:
                try:
                    task = engine.get_task(TaskId(task_id))
                except KeyError:
                    return _err("not_found", f"no such task: {task_id}")
                if not _owns_task(engine, task, profile.actor):
                    return _err(
                        "forbidden",
                        "only tasks submitted by this client can be read",
                    )
            if plan_id:
                from bacmap.application.errors import NotFound
                from bacmap.application.plans import PlanService

                try:
                    plan = PlanService(engine, Path(engine.db)).get(plan_id)
                except NotFound:
                    return _err("not_found", f"no such plan: {plan_id}")
                if plan.created_by != profile.actor:
                    return _err(
                        "forbidden",
                        "only plans created by this client can be read",
                    )
            return None

        if task_id or plan_id:
            denied = await asyncio.to_thread(_check_access)
            if denied is not None:
                return denied
        cursor = max(0, after)
        deadline = _time.monotonic() + max(0, min(wait_seconds, 30))
        items: list[dict[str, Any]] = []
        while True:
            items = await asyncio.to_thread(
                notifications.list_after,
                engine.home,
                after=cursor,
                task_id=task_id,
                plan_id=plan_id,
                owner_actor=profile.actor,
            )
            remaining = deadline - _time.monotonic()
            if items or remaining <= 0:
                break
            await asyncio.sleep(min(1.0, remaining))
        if items:
            cursor = int(items[-1]["seq"])
        return json.dumps(
            {"notifications": items, "cursor": cursor}, ensure_ascii=False
        )
