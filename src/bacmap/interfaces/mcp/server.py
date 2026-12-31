"""bacmap MCP server（ADR-12）。

从工具注册表生成：只暴露 effect=read/compute 的工具——写操作一律经
bacmap_submit_task 提交任务（V11④：MCP 通道无直写）；并按实例绑定的
Profile 裁剪 ``output_data_class``（v1.5，ADR-16：默认 ``cloud``，D3/D4 不出）。
每个工具的输入 schema 由注册表中的 pydantic input_model 生成（模型即契约），
经单参数 `params` 传入；返回统一经 ToolResult 处理。
传输：stdio（本机客户端，如 Hermes / Claude / Codex）。

子模块划分（保持同包 ``bacmap.interfaces.mcp``，遵守 ADR-02 合约 8）：
- ``_server_security``：ADR-16 数据分级裁剪、路径限域、宿主路径脱敏与对象级别解析；
- ``_tools_tasks``：任务/计划/本地确认/记录/数据库预检/通知/技能资源与角色提示注册；
- ``_tools_research``：Research Workbench、DAG、证据边、请求、持久化分析与系统发育工具；
- ``_tools_trace``：跨实验室溯源交换包与只读 SKA2 SNV 监测工具。
"""

import logging
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from bacmap.agent.instructions import external_operating_rules
from bacmap.interfaces.mcp._server_security import (
    _D3_ANALYSIS_TYPES,
    _FILE_URI_RE,
    _HOST_PATH_RE,
    _RESEARCH_MAX_INPUT_BYTES,
    _RESEARCH_PROTECTED_DIRS,
    _RESEARCH_PROTECTED_FILES,
    _SAFE_SPECIES_DB_NAME_RE,
    _SKILL_MAX_BYTES,
    _default_profile,
    _evidence_item_class,
    _gate_summary,
    _mcp_allows_level,
    _owns_task,
    _plan_confirmation_prompt,
    _read_confined_skill_md,
    _redacted_failure,
    _reject_traversed_symlinks,
    _safe_research_input_path,
    _sanitize_analysis_payload,
    _scrub_json_host_paths,
    _scrub_mcp_host_paths,
    _serialize_task_status,
    _skill_reader,
    _validate_species_db_selectors,
)
from bacmap.interfaces.mcp._tools_research import (
    _register_analysis_tools,
    _register_dag_tools,
    _register_evidence_tools,
    _register_phylo_tools,
    _register_request_tools,
    _register_research_tools,
)
from bacmap.interfaces.mcp._tools_tasks import (
    _register_capabilities,
    _register_database_tool,
    _register_gaxis_upstream,
    _register_local_confirm,
    _register_plan_tools,
    _register_record_tool,
    _register_role_prompts,
    _register_skill_resources,
    _register_task_control_tools,
    _register_task_tools,
    _register_typed_tool,
)
from bacmap.interfaces.mcp._tools_trace import (
    _SQLITE_MAX_INT64,
    _get_snv_profile_and_neighbors_ro,
    _list_snv_alerts_ro,
    _open_snv_ro,
    _register_trace_bundle_tools,
    _register_trace_snv_tools,
    _register_trace_tools,
    _snv_profile_dict,
)
from bacmap.interfaces.mcp.profiles import ProfileSpec
from bacmap.tools import registry as tool_registry
from bacmap.tools.spec import Effect

logger = logging.getLogger(__name__)

DEFAULT_PROFILE = _default_profile()
# 导入期快照：DEFAULT_PROFILE 保持模块级可替换契约（测试 monkeypatch），
# 未被替换时 build_server 按调用期环境重算——import 后再切 debug 配置
# 不应继续吃旧上限（config.toml 的 [debug] 是运行期可读的，ADR-16）。
_BOOT_PROFILE = DEFAULT_PROFILE

__all__ = [
    "DEFAULT_PROFILE",
    "_BOOT_PROFILE",
    "_D3_ANALYSIS_TYPES",
    "_FILE_URI_RE",
    "_HOST_PATH_RE",
    "_RESEARCH_MAX_INPUT_BYTES",
    "_RESEARCH_PROTECTED_DIRS",
    "_RESEARCH_PROTECTED_FILES",
    "_SAFE_SPECIES_DB_NAME_RE",
    "_SKILL_MAX_BYTES",
    "_SQLITE_MAX_INT64",
    "_default_profile",
    "_evidence_item_class",
    "_gate_summary",
    "_get_snv_profile_and_neighbors_ro",
    "_list_snv_alerts_ro",
    "_mcp_allows_level",
    "_open_snv_ro",
    "_owns_task",
    "_plan_confirmation_prompt",
    "_read_confined_skill_md",
    "_redacted_failure",
    "_register_analysis_tools",
    "_register_capabilities",
    "_register_dag_tools",
    "_register_database_tool",
    "_register_evidence_tools",
    "_register_gaxis_upstream",
    "_register_local_confirm",
    "_register_phylo_tools",
    "_register_plan_tools",
    "_register_record_tool",
    "_register_request_tools",
    "_register_research_tools",
    "_register_role_prompts",
    "_register_skill_resources",
    "_register_task_control_tools",
    "_register_task_tools",
    "_register_trace_bundle_tools",
    "_register_trace_snv_tools",
    "_register_trace_tools",
    "_register_typed_tool",
    "_reject_traversed_symlinks",
    "_safe_research_input_path",
    "_sanitize_analysis_payload",
    "_scrub_json_host_paths",
    "_scrub_mcp_host_paths",
    "_serialize_task_status",
    "_skill_reader",
    "_snv_profile_dict",
    "_validate_species_db_selectors",
    "build_server",
    "exposed_specs",
]


def exposed_specs(profile: ProfileSpec) -> list[Any]:
    """该 Profile 下对外可见的注册表工具：read/compute 且数据级别不超上限。"""
    return [
        spec
        for spec in tool_registry.list_specs()
        if spec.effect in (Effect.READ, Effect.COMPUTE)
        and profile.allows(spec.output_data_class)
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
        Path(home)
        if home is not None
        else (Path(engine.home) if engine is not None else None)
    )
    if profile is None:
        profile = (
            DEFAULT_PROFILE
            if DEFAULT_PROFILE is not _BOOT_PROFILE
            else _default_profile(effective_home)
        )
    server = MCPServer(
        name="bacmap",
        instructions=external_operating_rules(
            profile.profile.value, profile.max_data_class.name
        ),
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
    _register_gaxis_upstream(
        server, profile, read_only=engine is None, home=effective_home
    )
    _register_role_prompts(server)
    _register_trace_tools(server, effective_home, profile)
    _register_skill_resources(server, effective_home)

    return server
