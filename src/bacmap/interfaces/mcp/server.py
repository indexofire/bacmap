"""bacmap MCP server（ADR-12）。

从工具注册表生成：只暴露 effect=read/compute 的工具——写操作一律经
bacmap_submit_task 提交任务（V11④：MCP 通道无直写）；并按实例绑定的
Profile 裁剪 ``output_data_class``（v1.5，ADR-16：默认 ``cloud``，D3/D4 不出）。
每个工具的输入 schema 由注册表中的 pydantic input_model 生成（模型即契约），
经单参数 `params` 传入；返回统一经 ToolResult 处理。
传输：stdio（本机客户端，如 Hermes / Claude / Codex）。
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import tomllib
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from bacmap.agent.instructions import external_operating_rules
from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.tools import registry as tool_registry
from bacmap.tools.spec import DataClass, Effect, ToolContext

logger = logging.getLogger(__name__)

_FILE_URI_RE = re.compile(r"file://[^\s,;\"'()]+", re.IGNORECASE)
_HOST_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_.:/-])/(?:home|Users|tmp|var|opt|srv|data|mnt|root|etc|usr|proc|media|Volumes)/[^\s,;\"'()]+"
    r"|(?<![A-Za-z0-9_.:/-])/(?:[A-Za-z0-9_.-]+/){2,}[^\s,;\"'()]+)"
)
_SKILL_MAX_BYTES = 2 * 1024 * 1024
_SAFE_SPECIES_DB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_D3_ANALYSIS_TYPES = frozenset(
    {
        "phylo",
        "logistic",
        "advstats",
        "mixed_logistic",
        "iptw",
        "matching",
        "survival_km",
        "cox",
    }
)


def _scrub_mcp_host_paths(text: str, home: Path | None = None) -> str:
    out = str(text or "")
    out = _FILE_URI_RE.sub("<host_path>", out)
    if home is not None:
        for prefix in dict.fromkeys((str(home.resolve()), str(home))):
            if prefix:
                out = out.replace(prefix, "$BACMAP_HOME")
    return _HOST_PATH_RE.sub("<host_path>", out)


def _scrub_json_host_paths(value: Any, home: Path | None = None) -> Any:
    if isinstance(value, str):
        return _scrub_mcp_host_paths(value, home)
    if isinstance(value, list):
        return [_scrub_json_host_paths(item, home) for item in value]
    if isinstance(value, dict):
        return {
            _scrub_mcp_host_paths(str(k), home): _scrub_json_host_paths(v, home)
            for k, v in value.items()
        }
    return value


def _validate_species_db_selectors(
    selectors: list[str],
    home_root: Path,
    profile: ProfileSpec,
) -> str | None:
    """Validate AnalyzeParams.species_db selectors in MCP plans.

    Named catalog selectors ``[LAYER:]NAME`` matching ``^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$``
    without ``..`` are allowed for all profiles. Path-like selectors require a
    privileged ``local-trusted`` D3+ profile and must pass sandbox input path +
    protected ``BACMAP_HOME`` confinement checks.
    """
    from bacmap.agent.sandbox.access import (
        InputPathError,
        reject_protected_home_path,
        validate_input_path,
    )
    from bacmap.core.analysis.species_modes import SINGLE_SPECIES_MODES

    for raw in selectors:
        token = str(raw or "").strip()
        if not token:
            continue
        prefix, sep, rest = token.partition(":")
        target_spec = rest.strip() if (sep and prefix in SINGLE_SPECIES_MODES) else token
        if _SAFE_SPECIES_DB_NAME_RE.fullmatch(target_spec) and ".." not in target_spec:
            continue
        if (
            profile.profile is not McpProfile.LOCAL_TRUSTED
            or not profile.allows(DataClass.D3)
        ):
            return (
                f"rejected species_db host path {token!r}: "
                "custom host paths require a local-trusted D3+ MCP profile"
            )
        if ".." in Path(target_spec).parts or ".." in target_spec:
            return f"rejected species_db path traversal selector: {token!r}"
        try:
            resolved = validate_input_path(target_spec)
            reject_protected_home_path(resolved, home_root)
        except InputPathError as exc:
            detail = (
                str(exc)
                if profile.allows(DataClass.D4)
                else _scrub_mcp_host_paths(str(exc), home_root)
            )
            return f"rejected species_db path: {detail}"
    return None


def _sanitize_analysis_payload(
    record: Any, profile: ProfileSpec, *, home: Path | None = None
) -> dict[str, Any]:
    data: dict[str, Any] = record.model_dump(mode="json")
    if not profile.allows(DataClass.D3):
        data["input_paths"] = []
        raw_hashes = data.get("input_sha256")
        if isinstance(raw_hashes, dict):
            data["input_sha256"] = {
                f"input_{idx}": val
                for idx, val in enumerate(raw_hashes.values(), start=1)
            }
        for key in ("title", "note", "params", "result"):
            if key in data:
                data[key] = _scrub_json_host_paths(data[key], home)
    return data


def _default_profile(home: Path | None = None) -> ProfileSpec:
    from bacmap.config import config_path
    from bacmap.interfaces.mcp.profiles import (
        _ai_max_ceiling,
        _cloud_ceiling,
        _is_debug_allow_cloud_d4,
    )

    cfg_file = config_path(home)
    if cfg_file.is_file():
        ai_ceiling = _ai_max_ceiling(cfg_file)
        try:
            ceiling = min(_cloud_ceiling(cfg_file), ai_ceiling)
        except (ValueError, OSError, tomllib.TOMLDecodeError):
            ceiling = min(DataClass.D1, ai_ceiling)
    elif _is_debug_allow_cloud_d4(home):
        ceiling = DataClass.D4
    else:
        ceiling = DataClass.D1
    return ProfileSpec(
        profile=McpProfile.CLOUD, max_data_class=ceiling, actor="mcp-stdio:cloud:unknown"
    )


DEFAULT_PROFILE = _default_profile()
# 导入期快照：DEFAULT_PROFILE 保持模块级可替换契约（测试 monkeypatch），
# 未被替换时 build_server 按调用期环境重算——import 后再切 debug 配置
# 不应继续吃旧上限（config.toml 的 [debug] 是运行期可读的，ADR-16）。
_BOOT_PROFILE = DEFAULT_PROFILE


def exposed_specs(profile: ProfileSpec) -> list[Any]:
    """该 Profile 下对外可见的注册表工具：read/compute 且数据级别不超上限。"""
    return [
        spec
        for spec in tool_registry.list_specs()
        if spec.effect in (Effect.READ, Effect.COMPUTE) and profile.allows(spec.output_data_class)
    ]


def build_server(
    engine: Any = None,
    profile: ProfileSpec | None = None,
    home: Path | None = None,
) -> MCPServer:
    """构建 bacmap MCP server。

    engine 为 None 时不注册任务提交工具（纯只读模式）；
    传入 DbosTaskEngine 时暴露 bacmap_submit_task / bacmap_task_status。
    ``profile`` 决定工具带的数据级别上限与任务提交者身份（服务端决定）。
    ``home`` 显式指定实例数据目录（``--read-only``/多实例时 skill:// 等资源按它解析，
    缺省回退 ``engine.home``，再回退导入期 ``BACMAP_HOME``）。
    v1.10.24：profile 延迟取默认（原默认参数在 def 时绑定模块级常量，
    测试 monkeypatch DEFAULT_PROFILE 不生效——D4/D1 裁剪随环境漂移）。
    """
    effective_home = (
        Path(home) if home is not None else (Path(engine.home) if engine is not None else None)
    )
    if profile is None:
        profile = (
            DEFAULT_PROFILE
            if DEFAULT_PROFILE is not _BOOT_PROFILE
            else _default_profile(effective_home)
        )
    server = MCPServer(
        name="bacmap",
        instructions=external_operating_rules(profile.profile.value, profile.max_data_class.name),
    )

    for spec in exposed_specs(profile):
        model = spec.input_model
        if model is None:
            logger.warning("MCP tool %s has no typed input model; skipped", spec.name)
            continue
        _register_typed_tool(server, spec, model, profile)

    if engine is not None:
        from bacmap.tasks.notifier import start as start_task_notifier

        start_task_notifier(engine.home)
        _register_task_tools(server, engine, profile)
        _register_database_tool(server, engine, profile)
        _register_task_control_tools(server, engine, profile)
        _register_record_tool(server, engine, profile)
        _register_plan_tools(server, engine, profile)
        _register_research_tools(server, engine, profile)

    _register_capabilities(server, profile, read_only=engine is None)
    _register_gaxis_upstream(server, profile, read_only=engine is None, home=effective_home)
    _register_role_prompts(server)
    _register_trace_tools(server, effective_home, profile)
    _register_skill_resources(server, effective_home)

    return server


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
        from bacmap.interfaces.mcp.upstream.gaxis import build_upstream, is_exposable_spec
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


def _register_typed_tool(server: MCPServer, spec: Any, model: type, profile: ProfileSpec) -> None:
    def _fn(params: Any) -> str:
        # 调用层二次校验（防御纵深）：发现层已按 Profile 过滤，此处再拒一次。
        if not profile.allows(spec.output_data_class):
            return json.dumps(
                {"error": f"{spec.name} exceeds profile data class {profile.max_data_class.name}"},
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
            return json.dumps({"error": f"unknown task_type: {task_type!r}"}, ensure_ascii=False)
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
                return json.dumps({"error": f"invalid sample id(s): {bad!r}"}, ensure_ascii=False)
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


def _serialize_task_status(
    st: Any, profile: ProfileSpec, *, home: Path | None = None
) -> str:
    from bacmap.agent.llm.gateway import classify_text_data_class

    original_message = str(st.message or "")
    data = st.model_dump(mode="json")
    if not profile.allows(DataClass.D2):
        # 任务消息可能含样本 ID、宿主路径等单株信息（D2）：低于 D2 的 Profile 不回传原文，
        # 但给出脱敏的故障类别与处置建议，让智能体能协助排查（v1.8.5）。
        data["message"] = ""
        data["message_withheld"] = True
        data["failure"] = _redacted_failure(original_message)
    elif original_message and profile.max_data_class < DataClass.D4:
        if classify_text_data_class(original_message) > profile.max_data_class:
            data["message"] = ""
            data["message_withheld"] = True
            data["failure"] = _redacted_failure(original_message)
        else:
            data["message"] = _scrub_mcp_host_paths(original_message, home)
    return json.dumps(data, ensure_ascii=False)


def _register_plan_tools(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:  # noqa: C901
    """计划工具（ADR-21）：Harness 创建/修订/查询；确认只在可信界面或服务端预授权策略。"""
    from pathlib import Path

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
                    data["message"] = _scrub_mcp_host_paths(rec.message, Path(engine.home))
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
    def create_plan(tasks: list[PlannableTask], rationale: str = "", callback_url: str = "") -> str:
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
    def revise_plan(plan_id: str, tasks: list[PlannableTask], rationale: str = "") -> str:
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


def _redacted_failure(message: str) -> dict[str, Any] | None:
    """任务失败消息 → 脱敏故障类别/建议（不含样本 ID、路径原文）。"""
    if not message:
        return None
    from bacmap.core.analysis.failure_diagnostics import diagnose

    d = diagnose(message)
    return {
        "kind": d.error_type,
        "suggested_fix": d.suggested_fix,
        "recovery_commands": d.recovery_commands,
    }


def _plan_confirmation_prompt(rec: Any) -> str:
    """本地弹窗展示完整计划内容（人看到什么就确认什么）。"""
    lines = [
        f"计划 {rec.plan_id} v{rec.version}",
        f"hash {rec.plan_hash}",
        f"创建者：{rec.created_by}",
    ]
    if rec.rationale:
        lines.append(f"理由：{rec.rationale}")
    for index, task in enumerate(rec.tasks):
        payload = json.dumps(
            task.model_dump(mode="json", exclude_none=True),
            ensure_ascii=False,
            indent=2,
        )
        lines.append(f"\n任务 [{index}]（{task.task_type}）：\n{payload}")
    if rec.inputs:
        lines.append("\n输入指纹：")
        for path, fingerprint in rec.inputs.items():
            lines.append(f"  {path} → {fingerprint}")
    text = "\n".join(lines)
    max_chars = 12000
    if len(text) > max_chars:
        text = (
            text[:max_chars] + f"\n\n…（内容过长已截断，共 {len(text)} 字符；"
            f"完整内容见 `bacmap plan show {rec.plan_id} --version {rec.version}`）"
        )
    return text + "\n\n确认并提交？"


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
                {"code": "forbidden", "error": "local confirmation is only available over stdio"},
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
                            plan_id, version, rec.plan_hash, confirm_helpers.DIALOG_ACTOR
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
            return json.dumps({"code": "validation_error", "error": str(exc)}, ensure_ascii=False)
        try:
            tid = engine.submit(TaskType.RECORD, payload, profile.actor)
        except ValueError as exc:
            return json.dumps({"code": "validation_error", "error": str(exc)}, ensure_ascii=False)
        return json.dumps(
            {"task_id": tid, "kind": payload["kind"], "state": "running"},
            ensure_ascii=False,
        )


def _read_confined_skill_md(path: Path, skills_root: Path) -> str | None:
    """Read a regular UTF-8 skill markdown file strictly confined under ``skills_root``."""
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(skills_root) or not resolved.is_file():
            return None
        if resolved.stat().st_size > _SKILL_MAX_BYTES:
            return None
        return resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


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


def _skill_reader(text: str) -> Any:
    def _read() -> str:
        return text

    return _read


def _owns_task(engine: Any, task: dict[str, Any], actor: str) -> bool:
    """本主体直接提交的任务，或由本主体创建的计划派生的任务。"""
    by = str(task.get("submitted_by", ""))
    if by == actor:
        return True
    marker = " via plan "
    if marker not in by:
        return False
    plan_ref = by.rsplit(marker, 1)[1]
    plan_id = plan_ref.split("@", 1)[0]
    from pathlib import Path

    from bacmap.application.errors import NotFound
    from bacmap.application.plans import PlanService

    try:
        plan = PlanService(engine, Path(engine.db)).get(plan_id)
    except NotFound:
        return False
    return plan.created_by == actor


def _gate_summary(result: dict[str, Any], profile: ProfileSpec) -> dict[str, Any]:
    raw = result.get("gates") or {}
    verdicts: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, val in raw.items():
            if isinstance(val, dict) and "verdict" in val:
                verdicts[str(key)] = str(val["verdict"])
    if isinstance(result.get("gate"), dict):  # curate：单一发布门
        verdicts["baseline_release"] = str(result["gate"].get("verdict", ""))
    if profile.allows(DataClass.D2):
        return {"gates": verdicts}
    counts: dict[str, int] = {}
    for v in verdicts.values():
        counts[v] = counts.get(v, 0) + 1
    return {"gate_counts": counts}


def _register_database_tool(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:
    """Read-only database preflight for agent planning (D1; no sample paths)."""
    from pathlib import Path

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
            warning_text = "preflight warning (sample details withheld under D1 profile)"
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


def _register_task_control_tools(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:  # noqa: C901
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
            return _err("forbidden", "only tasks submitted by this client can be cancelled")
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
        out: dict[str, Any] = {"task_id": task_id, "state": st.state.value, "finished": False}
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
            return _err("forbidden", "only tasks submitted by this client can be watched")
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
                    return _err("forbidden", "only tasks submitted by this client can be read")
            if plan_id:
                from pathlib import Path

                from bacmap.application.errors import NotFound
                from bacmap.application.plans import PlanService

                try:
                    plan = PlanService(engine, Path(engine.db)).get(plan_id)
                except NotFound:
                    return _err("not_found", f"no such plan: {plan_id}")
                if plan.created_by != profile.actor:
                    return _err("forbidden", "only plans created by this client can be read")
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
        return json.dumps({"notifications": items, "cursor": cursor}, ensure_ascii=False)


def _register_dag_tools(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:  # noqa: C901
    """研究编排层 P1：DAG 节点状态与产物（调用方已完成 D2 门）。"""
    from pathlib import Path as _Path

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

        home = _Path(engine.home)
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
        with DagStore(_Path(engine.home)) as store:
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
        with DagStore(_Path(engine.home)) as store:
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


def _register_research_tools(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:  # noqa: C901
    """P1 Research Workbench 只读工具（D2；cloud D1 不注册）。"""
    from pathlib import Path as _Path

    from bacmap.research.models import ResearchError
    from bacmap.research.service import ResearchService, default_profile

    service = ResearchService(_Path(engine.home))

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

        return int(session_effective_data_class(_Path(engine.home), session))

    def _study_class(study_id: str) -> int | None:
        from bacmap.research.store import ResearchObjectStore

        if not study_id:
            return None
        with ResearchObjectStore(_Path(engine.home)) as store:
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

        home = _Path(engine.home)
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
        return json.dumps(spec.model_dump(mode="json", by_alias=True), ensure_ascii=False)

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
        return json.dumps([recipe.model_dump(mode="json") for recipe in items], ensure_ascii=False)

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
            checklist = reporting.checklist_for_study(_Path(engine.home), study_id)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(checklist.model_dump(mode="json", by_alias=True), ensure_ascii=False)

    _register_dag_tools(server, engine, profile)

    _register_evidence_tools(server, engine, service, profile)
    _register_analysis_tools(server, engine, profile)
    _register_request_tools(server, engine, profile)
    _register_phylo_tools(server, engine, profile)


def _mcp_allows_level(profile: ProfileSpec, level: int) -> bool:
    return profile.allows(DataClass(max(0, min(4, int(level)))))


def _evidence_item_class(
    store: Any,
    home: Path,
    obj_type: str,
    obj_id: str,
    *,
    sessions: Any | None = None,
    conn: Any | None = None,
    cache: dict[tuple[str, str], int | None] | None = None,
) -> int | None:
    """Resolve effective DataClass of a research object referenced in evidence edges."""
    from bacmap.research.claims import claim_max_data_class, session_effective_data_class
    from bacmap.research.store import ResearchStore

    kind = str(obj_type or "").strip().lower()
    cache_key = (kind, obj_id)
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    result: int | None = None
    try:
        if kind == "study":
            result = int(store.get_study(obj_id).data_class)
        elif kind == "session":
            if sessions is not None:
                sess = sessions.get_session(obj_id)
            else:
                with ResearchStore(home, conn=conn) as rstore:
                    sess = rstore.get_session(obj_id)
            result = int(session_effective_data_class(home, sess, conn=conn))
        elif kind == "claim":
            result = int(claim_max_data_class(home, store.get_claim(obj_id), conn=conn))
        elif kind == "analysis":
            rec = store.get_analysis(obj_id)
            study_cls = int(store.get_study(rec.study_id).data_class)
            atype = str(rec.analysis_type or "").strip().lower()
            base = 3 if atype in _D3_ANALYSIS_TYPES else 2
            result = max(study_cls, base)
        elif kind == "request":
            result = int(store.get_request(obj_id).data_class)
        elif kind == "cohort":
            result = int(store.get_study(store.get_cohort(obj_id).study_id).data_class)
        elif kind == "plan":
            result = int(store.get_study(store.get_plan(obj_id).study_id).data_class)
        elif kind == "experiment":
            result = int(store.get_study(store.get_experiment(obj_id).study_id).data_class)
        elif kind == "package":
            result = int(store.get_study(store.get_package(obj_id).study_id).data_class)
        elif kind in {"run", "report"}:
            result = 2
    except KeyError:
        result = None
    if cache is not None:
        cache[cache_key] = result
    return result


def _register_evidence_tools(
    server: MCPServer, engine: Any, service: Any, profile: ProfileSpec
) -> None:
    """D2 evidence edges and figure drafts; read-only."""
    from pathlib import Path as _Path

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
            eff = int(session_effective_data_class(_Path(engine.home), view.session))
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

        home = _Path(engine.home)
        cls_cache: dict[tuple[str, str], int | None] = {}
        with ResearchObjectStore(home) as store, ResearchStore(
            home, conn=store._conn
        ) as rstore:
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


def _register_request_tools(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:
    """D2+ research request drafts; writes only a request, never research objects."""
    from pathlib import Path as _Path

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
            return json.dumps({"error": f"unknown analysis: {analysis!r}"}, ensure_ascii=False)
        try:
            request_obj = ResearchRequestService(_Path(engine.home)).propose_request(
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
            items = ResearchRequestService(_Path(engine.home)).list_requests(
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


def _register_analysis_tools(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:
    """D2 persisted analysis results; read-only."""
    from pathlib import Path as _Path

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
    def research_analyses(study_id: str, analysis_type: str = "", limit: int = 50) -> str:
        from bacmap.research.analyses import ResearchAnalysisService

        home = _Path(engine.home)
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

        home = _Path(engine.home)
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


_RESEARCH_MAX_INPUT_BYTES = 100 * 1024 * 1024
_RESEARCH_PROTECTED_DIRS = frozenset(
    {
        "data",
        "config",
        "imports",
        "uploads",
        "research",
        "backups",
        "workflows",
        "auth",
        "chat",
        "logs",
        "workspaces",
    }
)
_RESEARCH_PROTECTED_FILES = frozenset(
    {
        "personal.json",
        "config.toml",
        "runs.sqlite",
        "tasks.sqlite",
        "gom.sqlite",
        "dbos.sqlite",
        "baseline.sqlite",
        "config.local.yaml",
    }
)


def _reject_traversed_symlinks(
    raw_path: Path,
    root: Path,
    home_abs: Path,
    *,
    is_relative: bool,
    what: str,
) -> None:
    """Walk uncollapsed components step-by-step so `symlink/..` and symlinked homes fail closed."""
    if is_relative:
        probe = root
        walk_parts = raw_path.parts
    elif raw_path.parts[: len(root.parts)] == root.parts:
        probe = root
        walk_parts = raw_path.parts[len(root.parts) :]
    elif raw_path.parts[: len(home_abs.parts)] == home_abs.parts:
        probe = root
        walk_parts = raw_path.parts[len(home_abs.parts) :]
    else:
        probe = Path(raw_path.anchor)
        walk_parts = raw_path.parts[1:]
    for part in walk_parts:
        if part in ("", "."):
            continue
        if part == "..":
            probe = probe.parent
            continue
        probe = probe / part
        if probe.is_symlink():
            raise ValueError(f"{what} path must not traverse a symlink")


def _safe_research_input_path(home: Path, raw: str, what: str) -> Path:
    """Confine local-trusted MCP research inputs inside bacmap home (matches web research)."""
    import stat as _stat

    text = (raw or "").strip()
    if not text:
        raise ValueError(f"{what} path is required")
    home_expanded = Path(home).expanduser()
    home_abs = Path(os.path.abspath(home_expanded))
    root = home_expanded.resolve()
    raw_path = Path(text).expanduser()
    is_relative_input = not raw_path.is_absolute()
    check_path = root / raw_path if is_relative_input else raw_path
    try:
        target = check_path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"invalid {what} path") from exc
    if target != root and root not in target.parents:
        raise ValueError(f"{what} path must be inside the bacmap home directory")
    if check_path.is_symlink():
        raise ValueError(f"{what} path must not be a symlink")
    _reject_traversed_symlinks(
        raw_path, root, home_abs, is_relative=is_relative_input, what=what
    )
    relative = target.relative_to(root) if target != root else Path(".")
    if relative.parts and relative.parts[0] in _RESEARCH_PROTECTED_DIRS:
        raise ValueError(f"{what} path is in a protected bacmap directory")
    if (
        target.name in _RESEARCH_PROTECTED_FILES
        or ".sqlite" in target.name.lower()
        or target.suffix.lower() in {".sqlite", ".sqlite3", ".db"}
    ):
        raise ValueError(f"{what} path is a protected bacmap file")
    if target.exists():
        st = target.lstat()
        if not _stat.S_ISREG(st.st_mode):
            raise ValueError(f"{what} path must be a regular file")
        if st.st_size > _RESEARCH_MAX_INPUT_BYTES:
            raise ValueError(f"{what} file is too large")
    return target


def _register_phylo_tools(server: MCPServer, engine: Any, profile: ProfileSpec) -> None:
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
        return json.dumps(result.model_dump(mode="json", by_alias=True), ensure_ascii=False)

    @server.tool(
        name="bacmap_research_phylo_plan",
        description=(
            "Return a deterministic starting PhyloPlan (IQ-TREE ML or BEAST2 Bayesian) "
            "from an alignment profile. The agent may revise the plan; bacmap validates "
            "it before rendering XML. D3; local-trusted only."
        ),
    )
    def research_phylo_plan(alignment: str, goal: str = "bayesian", dates_file: str = "") -> str:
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
            plan = phylo.recommend_plan(profile_obj, "ml" if goal == "ml" else "bayesian")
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
    def research_logistic(data_path: str, outcome: str, predictors: list[str]) -> str:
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


def _register_trace_tools(
    server: MCPServer,
    home: Path | None,
    profile: ProfileSpec,
) -> None:
    """只读/计算溯源工具：查询已导出的 cgMLST/SKF 交换包、临时比对与本地 SNV 预警/邻近株。

    严格遵守 ADR-16（D2 级别，默认 cloud D1 Profile 不暴露；绝不提供任意宿主路径写盘）。
    """
    if not profile.allows(DataClass.D2):
        return

    def _effective_home() -> Path:
        if home is not None:
            return Path(home)
        from bacmap.config import BACMAP_HOME

        return Path(BACMAP_HOME)

    def _guard() -> str | None:
        if not profile.allows(DataClass.D2):
            return json.dumps(
                {"error": f"trace tool exceeds profile data class {profile.max_data_class.name}"},
                ensure_ascii=False,
            )
        return None

    _register_trace_bundle_tools(server, _effective_home, _guard)
    _register_trace_snv_tools(server, _effective_home, _guard, profile)


def _register_trace_bundle_tools(
    server: MCPServer,
    effective_home: Any,
    guard: Any,
) -> None:
    @server.tool(
        name="bacmap_trace_list_exports",
        description=(
            "List desensitized cross-lab traceability bundles (.bacmap-trace.zip containing "
            "cgMLST allele profiles and/or SKA2 .skf sketches) exported under exports/trace/. "
            "Read-only, D2."
        ),
    )
    def trace_list_exports(limit: int = 50) -> str:
        denied = guard()
        if denied is not None:
            return denied
        from bacmap.workflow.trace_exchange import list_exported_bundles

        items = list_exported_bundles(effective_home(), limit=max(1, min(int(limit), 500)))
        return json.dumps({"items": items, "total": len(items)}, ensure_ascii=False)

    @server.tool(
        name="bacmap_trace_inspect_export",
        description=(
            "Verify SHA256 integrity and inspect one exported traceability bundle by bundle_id "
            "or filename inside exports/trace/, returning cgMLST profile summary (and optional "
            "allele calls) plus SKA2 .skf metadata. Read-only, D2."
        ),
    )
    def trace_inspect_export(
        bundle_id: str,
        include_alleles: bool = False,
        max_alleles: int = 200,
    ) -> str:
        denied = guard()
        if denied is not None:
            return denied
        from bacmap.workflow.trace_exchange import inspect_exported_bundle

        try:
            info = inspect_exported_bundle(
                effective_home(),
                bundle_id,
                include_alleles=bool(include_alleles),
                max_alleles=max(1, min(int(max_alleles), 5000)),
            )
        except (FileNotFoundError, ValueError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(info, ensure_ascii=False)

    @server.tool(
        name="bacmap_trace_compare_export",
        description=(
            "Run an ephemeral read-only dual-modality comparison (cgMLST + SKA2 .skf) of an "
            "exported/staged trace bundle inside exports/trace/ against this lab's local DB "
            "without modifying local records. Supports ST/cgMLST candidate prefiltering "
            "(prefilter='auto'|'cgmlst'|'st'|'none'). Compute-only, D2."
        ),
    )
    def trace_compare_export(
        bundle_id: str,
        max_cgmlst_dist: int = 50,
        max_snps: int = 50,
        top_n: int = 20,
        prefilter: str = "auto",
        prefilter_cgmlst_max: int = 100,
    ) -> str:
        denied = guard()
        if denied is not None:
            return denied
        from bacmap.workflow.trace_exchange import (
            PrefilterMode,
            compare_trace_bundle,
            resolve_exported_bundle,
        )

        pf_map: dict[str, PrefilterMode] = {
            "auto": "auto",
            "cgmlst": "cgmlst",
            "st": "st",
            "none": "none",
        }
        pf_typed = pf_map.get(str(prefilter or "auto").strip().lower())
        if pf_typed is None:
            return json.dumps(
                {"error": f"invalid prefilter: {prefilter!r}; expected auto|cgmlst|st|none"},
                ensure_ascii=False,
            )
        try:
            bpath = resolve_exported_bundle(effective_home(), bundle_id)
            res = compare_trace_bundle(
                effective_home(),
                bpath,
                max_cgmlst_dist=max(0, int(max_cgmlst_dist)),
                max_snps=max(0, int(max_snps)),
                top_n=max(1, min(int(top_n), 200)),
                prefilter=pf_typed,
                prefilter_cgmlst_max=max(0, int(prefilter_cgmlst_max)),
            )
        except (FileNotFoundError, ValueError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(res, ensure_ascii=False)


_SQLITE_MAX_INT64 = (1 << 63) - 1


def _open_snv_ro(db: Path) -> sqlite3.Connection:
    from bacmap.store._sqlite import sqlite_ro_uri

    uri = sqlite_ro_uri(db)
    if not os.access(db.parent, os.W_OK) and not Path(f"{db}-wal").exists():
        uri = f"{uri}&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _snv_profile_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    raw_reasons = out.pop("gate_reasons_json", "[]")
    try:
        parsed = json.loads(str(raw_reasons or "[]"))
    except ValueError:
        parsed = []
    out["gate_reasons"] = parsed if isinstance(parsed, list) else []
    return out


def _list_snv_alerts_ro(
    db: Path,
    *,
    species_code: str | None = None,
    sample_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    args: list[Any] = []
    if species_code:
        clauses.append("species_code = ?")
        args.append(species_code.strip().upper())
    if sample_id:
        clauses.append("(sample_id = ? OR neighbor_id = ?)")
        args.extend([sample_id, sample_id])
    if status:
        clauses.append("status = ?")
        args.append(status.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    args.append(max(1, min(int(limit), 500)))
    try:
        with contextlib.closing(_open_snv_ro(db)) as conn:
            rows = conn.execute(
                f"SELECT * FROM snv_alerts {where} ORDER BY created_at DESC, snps ASC LIMIT ?",  # noqa: S608
                args,
            ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def _get_snv_profile_and_neighbors_ro(
    db: Path,
    sample_id: str,
    *,
    max_snps: int | None = None,
    limit: int = 50,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    if max_snps is not None and isinstance(max_snps, bool):
        raise ValueError("max_snps must be an integer, not bool")
    bounded = max(1, min(int(limit), 500))
    try:
        with contextlib.closing(_open_snv_ro(db)) as conn:
            row = conn.execute(
                "SELECT * FROM snv_profiles WHERE sample_id = ?", (sample_id,)
            ).fetchone()
            if row is None:
                return None, []
            prof = _snv_profile_dict(row)
            if prof.get("gate_status") != "ok" or not prof.get("profile_key"):
                return prof, []
            snp_clause = ""
            snp_bound: int | None = None
            if max_snps is not None:
                capped_snps = int(max_snps)
                if capped_snps < 0:
                    return prof, []
                snp_clause = "AND d.snps <= ?"
                snp_bound = min(capped_snps, _SQLITE_MAX_INT64)
            species_code = prof["species_code"]
            profile_key = prof["profile_key"]
            branch_a: list[Any] = [species_code, profile_key, sample_id]
            branch_b: list[Any] = [species_code, profile_key, sample_id]
            if snp_bound is not None:
                branch_a.append(snp_bound)
                branch_b.append(snp_bound)
            rows = conn.execute(
                f"""
                WITH candidate_edges AS (
                    SELECT
                        d.species_code,
                        d.profile_key,
                        d.sample_b AS neighbor_id,
                        d.snps,
                        d.mismatches,
                        d.shared_fraction,
                        d.computed_at
                    FROM snv_distances d
                    WHERE d.species_code = ?
                      AND d.profile_key = ?
                      AND d.sample_a = ?
                      {snp_clause}
                    UNION ALL
                    SELECT
                        d.species_code,
                        d.profile_key,
                        d.sample_a AS neighbor_id,
                        d.snps,
                        d.mismatches,
                        d.shared_fraction,
                        d.computed_at
                    FROM snv_distances d
                    WHERE d.species_code = ?
                      AND d.profile_key = ?
                      AND d.sample_b = ?
                      AND d.sample_a != d.sample_b
                      {snp_clause}
                )
                SELECT
                    e.neighbor_id,
                    e.snps,
                    e.mismatches,
                    e.shared_fraction,
                    e.computed_at,
                    p.species_code,
                    p.species_name,
                    p.mlst_st,
                    p.snp_address,
                    p.checkm2_completeness,
                    p.checkm2_contamination
                FROM candidate_edges e
                INNER JOIN snv_profiles p
                  ON p.sample_id = e.neighbor_id
                 AND p.gate_status = 'ok'
                 AND p.species_code = e.species_code
                 AND p.profile_key = e.profile_key
                ORDER BY e.snps ASC, e.neighbor_id ASC
                LIMIT ?
                """,  # noqa: S608
                (*branch_a, *branch_b, bounded),
            ).fetchall()
    except sqlite3.Error:
        return None, []
    return prof, [dict(r) for r in rows]


def _register_trace_snv_tools(
    server: MCPServer,
    effective_home: Any,
    guard: Any,
    profile: ProfileSpec,
) -> None:
    @server.tool(
        name="bacmap_trace_snv_alerts",
        description=(
            "Query local CheckM2+gside-gated SKA2 close-SNV surveillance alerts from snv.sqlite. "
            "Read-only, D2."
        ),
    )
    def trace_snv_alerts(
        species_code: str = "",
        sample_id: str = "",
        status: str = "",
        limit: int = 50,
    ) -> str:
        denied = guard()
        if denied is not None:
            return denied

        db = effective_home() / "data" / "snv.sqlite"
        if not db.is_file():
            return json.dumps({"items": [], "total": 0}, ensure_ascii=False)
        items = _list_snv_alerts_ro(
            db,
            species_code=species_code.strip() or None,
            sample_id=sample_id.strip() or None,
            status=status.strip() or None,
            limit=max(1, min(int(limit), 500)),
        )
        return json.dumps({"items": items, "total": len(items)}, ensure_ascii=False)

    @server.tool(
        name="bacmap_trace_snv_neighbors",
        description=(
            "Query one local sample's SKA2 SNV profile (CheckM2/gside gate status, 7-tier SNP "
            "Address) and nearest same-species/same-profile neighbors. Read-only, D2."
        ),
    )
    def trace_snv_neighbors(
        sample_id: str,
        max_snps: int | None = None,
        limit: int = 50,
    ) -> str:
        denied = guard()
        if denied is not None:
            return denied

        db = effective_home() / "data" / "snv.sqlite"
        not_found = json.dumps(
            {"error": f"no SNV profile for sample: {sample_id}"}, ensure_ascii=False
        )
        if not db.is_file():
            return not_found
        try:
            prof, nbs = _get_snv_profile_and_neighbors_ro(
                db,
                sample_id,
                max_snps=max_snps,
                limit=max(1, min(int(limit), 500)),
            )
        except ValueError as exc:
            return json.dumps(
                {"code": "validation_error", "error": str(exc)}, ensure_ascii=False
            )
        if prof is None:
            return not_found
        sanitized_prof = dict(prof)
        sanitized_prof.pop("owner_user_id", None)
        if not profile.allows(DataClass.D3):
            sanitized_prof.pop("skf_path", None)
            raw_reasons = sanitized_prof.get("gate_reasons")
            if isinstance(raw_reasons, list):
                home_dir = effective_home()
                sanitized_prof["gate_reasons"] = [
                    _scrub_mcp_host_paths(str(reason), home_dir)
                    for reason in raw_reasons
                ]
        return json.dumps({"profile": sanitized_prof, "neighbors": nbs}, ensure_ascii=False)
