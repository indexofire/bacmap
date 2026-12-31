"""内置 pydantic-ai 对话后端（ADR-02：本文件是 agent.chat 唯一 LLM 实现）。

职责：
- 端点解析与 ADR-16 数据分级上限（cloud fail-closed，运行时复核 debug 开关）；
- 端点并发信号量（排队时向前端发 bacmap.queue_status 自定义事件）；
- 工具面按角色分层：admin/analyst/legacy 全库只读+计算工具（按数据级别过滤），
  Role.USER 仅 D0 公共工具 + 本人样本/任务（严格 owner 隔离）；
- 计划工具严格遵守 ADR-21：模型只能创建/修订计划，确认永远发生在
  bacmap 自有界面（Web 计划卡片按钮 / CLI）；服务端 auto_confirm 策略
  仅对可确认角色生效；
- 经 ``agent.iter`` 逐节点流式产出 AG-UI 事件。

子模块划分（保持同包 ``bacmap.agent.llm``，遵守 ADR-02）：
- ``_chat_context.py``：ADR-16 上下文脱敏、附件分级与角色映射；
- ``_chat_task_tools.py``：任务与版本化计划工具面（``_TaskTooling`` / ``_PlanTooling``）；
- ``_chat_gaxis_tools.py``：Gaxis 绘图与 AMR 图形工具面（``_GaxisChatTooling``）；
- ``_chat_ui_tools.py``：生成式 UI 动作、数据卡片与 curate 预览工具面。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_ai import (
    Agent,
    CallToolsNode,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    ModelRequestNode,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    Tool,
)
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    UserPromptPart,
)

from bacmap.agent.chat.agui import (
    AgUiEvent,
    CustomEvent,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ThinkingTextMessageContentEvent,
    ThinkingTextMessageEndEvent,
    ThinkingTextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    new_id,
)
from bacmap.agent.chat.config import BuiltinChatConfig
from bacmap.agent.chat.types import ChatRunContext
from bacmap.agent.llm._chat_context import (
    _ATTACHMENT_SAMPLE_BYTES,
    _ATTACHMENT_SAMPLE_LINES,
    _CONTROL_CHARS_RE,
    _CSV_D3_HEADER_RE,
    _CSV_D4_HEADER_RE,
    _CURATE_FEATURE_FIELDS,
    _CURATE_REP_REASONS,
    _CURATE_REQUIRED_METADATA,
    _D1_SAFE_FILTER_KEYS,
    _DATA_CLASS_BY_NAME,
    _HOST_PATH_SCRUB_RE,
    _SAFE_SPECIES_DB_NAME_RE,
    _TOOL_RESULT_WIRE_LIMIT,
    _WEB_RBAC_ROLES,
    _actor_role_def,
    _attachment_content_class,
    _attachment_metadata_class,
    _debug_mode_for,
    _dump,
    _filter_client_context,
    _filter_page_context,
    _filter_page_filters,
    _filter_page_summary,
    _filter_turn_context,
    _FilteredTurnContext,
    _guard_tool_output_for_ceiling,
    _guard_tool_result,
    _history_payload_class,
    _page_context_class,
    _parse_data_class,
    _resolve_internal_role,
    _safe_error,
    _sanitize_context_value,
    _sanitize_prompt_field,
    _scrub_host_paths,
    _scrub_route_for_ceiling,
    _SideEventBuffer,
    _tool_error,
    logger,
)
from bacmap.agent.llm._chat_gaxis_tools import _GaxisChatTooling
from bacmap.agent.llm._chat_task_tools import _PlanTooling, _TaskTooling
from bacmap.agent.llm._chat_ui_tools import (
    _build_curate_preview_view,
    _DataCardTooling,
    _UiActionTooling,
)
from bacmap.agent.llm.concurrency import endpoint_limiter
from bacmap.agent.llm.endpoints import (
    LlmConfig,
    LlmEndpoint,
    _debug_allow_cloud_d4_for,
    resolve_effective_ceiling,
)
from bacmap.agent.llm.gateway import (
    DataClassViolationError,
    _enforce_policy_ceiling,
    _model_settings,
    audit_llm_event,
    classify_text_data_class,
    validate_endpoint_for_role,
)
from bacmap.tools.spec import DataClass, Effect, ToolContext

if TYPE_CHECKING:
    from bacmap.store.chat import ChatMessage

__all__ = [
    "_ATTACHMENT_SAMPLE_BYTES",
    "_ATTACHMENT_SAMPLE_LINES",
    "_CONTROL_CHARS_RE",
    "_CSV_D3_HEADER_RE",
    "_CSV_D4_HEADER_RE",
    "_CURATE_FEATURE_FIELDS",
    "_CURATE_REP_REASONS",
    "_CURATE_REQUIRED_METADATA",
    "_D1_SAFE_FILTER_KEYS",
    "_DATA_CLASS_BY_NAME",
    "_HOST_PATH_SCRUB_RE",
    "_SAFE_SPECIES_DB_NAME_RE",
    "_TOOL_RESULT_WIRE_LIMIT",
    "_WEB_RBAC_ROLES",
    "BuiltinChatBackend",
    "_DataCardTooling",
    "_FilteredTurnContext",
    "_GaxisChatTooling",
    "_PlanTooling",
    "_SideEventBuffer",
    "_TaskTooling",
    "_UiActionTooling",
    "_actor_role_def",
    "_attachment_content_class",
    "_attachment_metadata_class",
    "_build_curate_preview_view",
    "_debug_mode_for",
    "_dump",
    "_filter_client_context",
    "_filter_page_context",
    "_filter_page_filters",
    "_filter_page_summary",
    "_filter_turn_context",
    "_guard_tool_output_for_ceiling",
    "_guard_tool_result",
    "_history_payload_class",
    "_page_context_class",
    "_parse_data_class",
    "_resolve_internal_role",
    "_safe_error",
    "_sanitize_context_value",
    "_sanitize_prompt_field",
    "_scrub_host_paths",
    "_scrub_route_for_ceiling",
    "_tool_error",
    "logger",
]

class BuiltinChatBackend:
    """内置对话后端：pydantic-ai 流式智能体 + bacmap 工具面。"""

    def __init__(
        self,
        home: Path,
        engine: Any,
        llm_config: LlmConfig,
        chat_config: BuiltinChatConfig,
        model_override: Any = None,
        *,
        web_auth_enabled: bool | None = None,
    ) -> None:
        self._home = Path(home)
        self._engine = engine
        self._llm_config = llm_config
        self._chat_config = chat_config
        self._model_override = model_override
        self._web_auth_enabled = web_auth_enabled

    # ---- 端点与数据级别 ---------------------------------------------------------

    @staticmethod
    def _policy_role(actor_or_role: Any) -> str | None:
        """Resolve an internal role.yaml name; Web RBAC roles return None."""
        return _resolve_internal_role(actor_or_role)

    def resolve_chat_endpoint(
        self, role: str | None = None
    ) -> tuple[LlmEndpoint, DataClass]:
        endpoint = self._llm_config.resolve(self._chat_config.purpose)
        if endpoint is None and self._chat_config.purpose != "interpretation":
            endpoint = self._llm_config.resolve("interpretation")
        if endpoint is None:
            raise RuntimeError(
                "no enabled LLM endpoint for chat purpose "
                f"{self._chat_config.purpose!r} (or 'interpretation')"
            )
        if role:
            validate_endpoint_for_role(endpoint, role)
        ceiling = resolve_effective_ceiling(
            endpoint, self._llm_config.policy, role, home=self._home
        )
        return endpoint, ceiling

    # ---- 说明书 -----------------------------------------------------------------

    @staticmethod
    def _format_context_instructions(filtered: _FilteredTurnContext) -> list[str]:
        sections: list[str] = []
        if filtered.page:
            page_bits: list[str] = []
            etype = filtered.page.get("entity_type", "")
            eid = filtered.page.get("entity_id", "")
            route = filtered.page.get("route", "")
            title = filtered.page.get("title", "")
            head = " ".join(x for x in (etype, eid) if x)
            if route:
                head = f"{head} ({route})".strip()
            if title:
                head = f"{head} {title}".strip()
            if head:
                page_bits.append(f"当前用户正在浏览: {head}")
            if filtered.page.get("filters"):
                page_bits.append(f"页面过滤条件: {_dump(filtered.page['filters'])}")
            if filtered.page.get("selected_ids"):
                page_bits.append(f"已选实体: {_dump(filtered.page['selected_ids'])}")
            if filtered.page.get("summary"):
                page_bits.append(f"页面统计摘要: {_dump(filtered.page['summary'])}")
            if page_bits:
                sections.append("\n".join(page_bits))
        if filtered.client_context:
            ctx_lines = ["页面补充上下文:"]
            for item in filtered.client_context:
                desc = item.get("description", "")
                val = item.get("value", "")
                ctx_lines.append(f"- {desc}: {val}" if desc and val else f"- {desc or val}")
            sections.append("\n".join(ctx_lines))
        return sections

    def _instructions(
        self, ctx: ChatRunContext, *, ceiling: DataClass | None = None
    ) -> str:
        from bacmap.agent.instructions import external_operating_rules

        effective_ceiling = DataClass.D4 if ceiling is None else ceiling
        base = external_operating_rules()
        web_rules = (
            "你运行在 bacmap Web 控制台的对话面板中，而不是外部 MCP 客户端。"
            "计划确认由用户在控制台里点击计划卡片的确认按钮完成（或 CLI）；"
            "你**绝不能**声称自己已确认计划，也不能要求用户跳过确认。"
            "当用户说明输入数据预处理状态或工具参数偏好（如“已是 clean data 不跑 fastp”、"
            "“Nanopore 已过滤 1kb 以下片段、--min-overlap 用默认”、“跳过注释”等）时，"
            "在 bacmap_create_plan 的 analyze 任务中准确填入 skip_steps、tool_params 与 "
            "input_assumptions，并在 rationale 中明确列出省略步骤与参数调整，方便用户确认。"
            "提交 mine 计划后：用 bacmap_get_plan 查看是否已确认，确认后用 "
            "bacmap_task_status 轮询到终态（succeeded/failed/awaiting_approval/"
            "cancelled）；失败时读取 message 中的错误，分析原因并给出修正后的脚本"
            "（新计划），不要原样重复提交。"
            "回答时引用具体的样本/run/task 标识；用户角色为 "
            f"{ctx.actor.role}，严格遵守当前数据级别上限，不要输出超出权限的数据。"
        )
        gaxis_rules = (
            "若工具列表中存在 bacmap_chart_*（gaxis 上游）：它们用于发表级图，"
            "先 describe_data_schema，再用 render_chart_from_data / render_figure_recipe；"
            "对已有 bacmap run 的 AMR 总结图优先调用 bacmap_chart_amr_summary，"
            "不要重新计算 AMR。没有数据时只能给 plan，禁止伪造表格；"
            "必须把 lint 结论转述给用户，不能只报成功。"
        )
        parts = [base, web_rules, gaxis_rules]
        role = self._policy_role(ctx.actor)
        if role:
            try:
                from bacmap.agent import roledef

                parts.append(roledef.build_system_prompt(role))
            except (OSError, ValueError) as exc:
                logger.debug("chat: roledef prompt skipped for %s: %s", role, exc)
        if ctx.attachments and effective_ceiling >= DataClass.D2:
            lines = [
                "用户已上传以下附件；调用 gaxis 工具时 data_path 只能写 "
                "attachment:<id>。"
            ]
            for item in ctx.attachments[:20]:
                meta_class = _attachment_metadata_class(item)
                attachment_id = _sanitize_prompt_field(item.attachment_id, 80)
                if meta_class > effective_ceiling:
                    lines.append(
                        f"- attachment:{attachment_id}（附件，{item.bytes} bytes；"
                        "文件名已隐藏）"
                    )
                else:
                    filename = _sanitize_prompt_field(item.filename, 120)
                    lines.append(
                        f"- attachment:{attachment_id}（{filename}，{item.bytes} bytes）"
                    )
            parts.append("\n".join(lines))
        extra = self._chat_config.system_prompt_extra.strip()
        if extra:
            parts.append(extra)
        parts.extend(
            self._format_context_instructions(
                _filter_turn_context(ctx, effective_ceiling)
            )
        )
        return "\n".join(parts)

    # ---- 工具面 -----------------------------------------------------------------

    def _registry_tools(
        self,
        ceiling: DataClass,
        read_all: bool,
        actor: Any = "",
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        from bacmap.tools import registry

        internal_role = _resolve_internal_role(actor)
        role_def = _actor_role_def(actor)
        actor_name = (
            str(getattr(actor, "username", "") or "").strip()
            if not isinstance(actor, str)
            else ""
        ) or "chat"
        purpose = self._chat_config.purpose or "chat"
        tools: list[Tool] = []
        for spec in registry.list_specs():
            if spec.effect not in (Effect.READ, Effect.COMPUTE):
                continue
            if spec.input_model is None or spec.typed_handler is None:
                continue
            if role_def is not None and not role_def.allows_tool(spec.name):
                continue
            if read_all:
                if spec.output_data_class > ceiling:
                    continue
            elif spec.output_data_class != DataClass.D0:
                continue
            tools.append(
                self._wrap_legacy(
                    spec.name,
                    spec.description,
                    spec,
                    role=internal_role or "",
                    actor=actor_name,
                    ceiling=ceiling,
                    endpoint=endpoint,
                    purpose=purpose,
                )
            )
        return tools

    @staticmethod
    def _wrap_legacy(
        name: str,
        description: str,
        spec: Any,
        *,
        role: str = "",
        actor: str = "chat",
        ceiling: DataClass = DataClass.D4,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
    ) -> Tool:
        def run(**kwargs: Any) -> str:
            try:
                if role:
                    from bacmap.agent import roledef

                    roledef.check_tool_allowed(role, name)
                if (
                    getattr(spec, "input_model", None) is not None
                    and getattr(spec, "typed_handler", None) is not None
                ):
                    payload = {k: v for k, v in kwargs.items() if v is not None}
                    result = spec.call(
                        payload,
                        ToolContext(role=role, actor=actor or "chat", profile="chat"),
                    )
                    out = json.dumps(result.wire_payload(), ensure_ascii=False)
                else:
                    out = str(
                        spec.legacy_handler(
                            {k: v for k, v in kwargs.items() if v is not None}
                        )
                    )
            except Exception as exc:
                return _tool_error(exc, "tool_error")
            return _guard_tool_output_for_ceiling(
                out,
                ceiling,
                tool_name=name,
                endpoint=endpoint,
                purpose=purpose,
                role=role or None,
            )

        if hasattr(spec, "input_json_schema"):
            schema = dict(spec.input_json_schema())
        else:
            schema = dict(spec.legacy_schema.get("parameters") or {"type": "object"})
        return Tool.from_schema(run, name=name, description=description, json_schema=schema)

    def _allow_arbitrary_paths(self, ctx: ChatRunContext, location: str) -> bool:
        if not self._chat_config.allow_arbitrary_paths or not ctx.actor.can_read_all:
            return False
        if location == "cloud":
            return _debug_allow_cloud_d4_for(self._home)
        if _debug_mode_for(self._home):
            return True
        if self._web_auth_enabled is not None:
            return not self._web_auth_enabled
        try:
            from bacmap.interfaces.web.auth import WebAuthConfig

            return not WebAuthConfig.from_env(os.environ.get("BACMAP_WEB_TOKEN")).enabled
        except Exception as exc:
            logger.debug("chat: web auth check failed: %s", exc)
            return False

    def _gaxis_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        location: str,
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        """Optional gaxis tools; absent without BACMAP_GAXIS_URL (behaviour unchanged)."""
        try:
            tooling = _GaxisChatTooling(
                self._home,
                self._engine,
                ctx.actor,
                ceiling,
                side,
                ctx.attachments,
                session_id=ctx.session_id,
                allow_arbitrary_paths=self._allow_arbitrary_paths(ctx, location),
                endpoint=endpoint,
                purpose=self._chat_config.purpose or "chat",
                role=self._policy_role(ctx.actor),
            )
            return tooling.tools()
        except Exception as exc:
            logger.warning("gaxis chat tools skipped: %s", exc)
            return []

    def _task_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        tooling = _TaskTooling(
            self._engine,
            self._home,
            ctx.actor,
            ceiling,
            side,
            endpoint=endpoint,
            purpose=self._chat_config.purpose or "chat",
            role=self._policy_role(ctx.actor),
        )
        return tooling.tools()

    def _plan_tools(
        self,
        ctx: ChatRunContext,
        side: Any,
        *,
        ceiling: DataClass = DataClass.D4,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        from bacmap.application.plans import PlanService

        service = PlanService(self._engine, Path(self._engine.db))
        tooling = _PlanTooling(
            service,
            self._engine,
            ctx.actor,
            side,
            ceiling=ceiling,
            endpoint=endpoint,
            purpose=self._chat_config.purpose or "chat",
            role=self._policy_role(ctx.actor),
        )
        return [
            Tool(
                tooling.create_plan,
                name="bacmap_create_plan",
                description=(
                    "Create an analysis plan with typed parameters. Nothing runs until "
                    "the user confirms this exact version in the bacmap Web console or CLI."
                ),
            ),
            Tool(
                tooling.revise_plan,
                name="bacmap_revise_plan",
                description="Replace the tasks of an unconfirmed or rejected plan (new version).",
            ),
            Tool(
                tooling.get_plan,
                name="bacmap_get_plan",
                description="Get a plan's state, parameters, hash and task_ids after confirmation.",
            ),
        ]

    def _ui_action_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        tooling = _UiActionTooling(
            ctx.actor,
            ceiling,
            side,
            endpoint=endpoint,
            purpose=self._chat_config.purpose or "chat",
            role=self._policy_role(ctx.actor),
        )
        return tooling.tools()

    def _data_card_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        tooling = _DataCardTooling(
            self._home,
            ctx.actor,
            ceiling,
            side,
            endpoint=endpoint,
            purpose=self._chat_config.purpose or "chat",
            role=self._policy_role(ctx.actor),
        )
        return tooling.tools()

    def _build_tools(
        self,
        ctx: ChatRunContext,
        ceiling: DataClass,
        side: Any,
        location: str = "local",
        *,
        endpoint: LlmEndpoint | None = None,
    ) -> list[Tool]:
        role_def = _actor_role_def(ctx.actor)
        tools = self._registry_tools(
            ceiling, ctx.actor.can_read_all, ctx.actor, endpoint=endpoint
        )
        if role_def is None or any(
            allowed.startswith("bacmap_chart_")
            for allowed in role_def.tools
        ):
            tools.extend(
                self._gaxis_tools(ctx, ceiling, side, location, endpoint=endpoint)
            )
        tools.extend(self._task_tools(ctx, ceiling, side, endpoint=endpoint))
        tools.extend(
            self._plan_tools(ctx, side, ceiling=ceiling, endpoint=endpoint)
        )
        tools.extend(self._ui_action_tools(ctx, ceiling, side, endpoint=endpoint))
        tools.extend(self._data_card_tools(ctx, ceiling, side, endpoint=endpoint))
        return tools

    # ---- 历史转换 -----------------------------------------------------------------

    def _model_history(
        self,
        history: list[ChatMessage],
        *,
        ceiling: DataClass | None = None,
    ) -> list[Any]:
        # 持久化的聊天历史没有逐条数据级别标注，可能含早先本地轮次的
        # D2–D4 工具结果/用户输入。仅当当前策略允许无限制 D4 时才回放历史；
        # 任何收紧到 D2/D1 的端点（含默认 cloud，除非 debug 双开关）都不
        # 重放历史，避免把旧轮次内容越级发送给模型。
        if ceiling is not None and ceiling < DataClass.D4:
            return []
        bound = max(2, self._chat_config.max_history_messages)
        messages: list[Any] = []
        for msg in history[-bound:]:
            if msg.role == "user" and msg.content.strip():
                messages.append(ModelRequest([UserPromptPart(content=msg.content)]))
            elif msg.role == "assistant" and msg.content.strip():
                messages.append(ModelResponse([TextPart(content=msg.content)]))
        return messages

    # ---- 发送前数据分级门禁 -------------------------------------------------------

    def _enforce_turn_policy(
        self,
        endpoint: LlmEndpoint,
        ceiling: DataClass,
        ctx: ChatRunContext,
        history: list[Any],
        *,
        role: str | None = None,
    ) -> bool:
        """Classify the exact current-turn payload before any model call.

        The user message and replayed history must fit the effective ceiling;
        rich page context / client context / attachment metadata are filtered
        down to fields within the ceiling (fail-closed omission, never sent).
        Returns True when any page-context or client-context field was redacted.
        """
        purpose = self._chat_config.purpose or "chat"
        message_class = classify_text_data_class(ctx.message)
        included_classes: list[DataClass] = [message_class]
        filtered = _filter_turn_context(ctx, ceiling)
        if filtered.redacted:
            audit_llm_event(
                "llm.redact",
                purpose=purpose,
                endpoint=endpoint.name,
                location=endpoint.location,
                data_class=filtered.max_redacted_class,
                ceiling=ceiling,
                role=role,
                reason="page_context",
            )
        if filtered.included_class > DataClass.D0:
            included_classes.append(filtered.included_class)
        for item in ctx.attachments:
            metadata_class = _attachment_metadata_class(item)
            if ceiling < DataClass.D2 or metadata_class > ceiling:
                audit_llm_event(
                    "llm.redact",
                    purpose=purpose,
                    endpoint=endpoint.name,
                    location=endpoint.location,
                    data_class=metadata_class,
                    ceiling=ceiling,
                    role=role,
                    reason="attachment_metadata",
                )
            else:
                included_classes.append(metadata_class)
            if ceiling < DataClass.D4:
                content_class = _attachment_content_class(item, stop_above=ceiling)
                if content_class > ceiling:
                    audit_llm_event(
                        "llm.block",
                        purpose=purpose,
                        endpoint=endpoint.name,
                        location=endpoint.location,
                        data_class=content_class,
                        ceiling=ceiling,
                        role=role,
                        reason="attachment_content_exceeds_effective_ceiling",
                    )
                    raise DataClassViolationError(
                        f"attachment content {content_class.name} exceeds "
                        f"effective ceiling {ceiling.name}"
                    )
        history_class = _history_payload_class(history)
        if history_class > DataClass.D0:
            included_classes.append(history_class)
            audit_llm_event(
                "llm.history_replay",
                purpose=purpose,
                endpoint=endpoint.name,
                location=endpoint.location,
                data_class=history_class,
                ceiling=ceiling,
                role=role,
            )
        payload_class = max(included_classes, default=DataClass.D0)
        if payload_class > ceiling:
            audit_llm_event(
                "llm.block",
                purpose=purpose,
                endpoint=endpoint.name,
                location=endpoint.location,
                data_class=payload_class,
                ceiling=ceiling,
                role=role,
                reason="chat_payload_exceeds_effective_ceiling",
            )
            raise DataClassViolationError(
                f"chat payload {payload_class.name} exceeds effective ceiling "
                f"{ceiling.name}"
            )
        _enforce_policy_ceiling(
            purpose,
            endpoint,
            payload_class,
            self._llm_config.policy,
            role=role,
            home=self._home,
        )
        return filtered.redacted

    # ---- 流式运行 -----------------------------------------------------------------

    def _build_model(self, endpoint: LlmEndpoint) -> Any:
        if self._model_override is not None:
            return self._model_override
        from bacmap.agent.llm.endpoints import build_openai_model

        return build_openai_model(endpoint)

    @staticmethod
    async def _close_model_client(model: Any) -> None:
        provider = getattr(model, "_provider", None) or getattr(model, "provider", None)
        client = getattr(provider, "client", None) if provider is not None else None
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                res = close_fn()
                if inspect.isawaitable(res):
                    await res
        http_client = getattr(client, "_client", None) if client is not None else None
        aclose_fn = getattr(http_client, "aclose", None)
        if callable(aclose_fn):
            with contextlib.suppress(Exception):
                res = aclose_fn()
                if inspect.isawaitable(res):
                    await res

    async def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]:
        yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
        role = self._policy_role(ctx.actor)
        try:
            endpoint, ceiling = self.resolve_chat_endpoint(role=role)
        except Exception as exc:
            logger.warning("chat endpoint policy rejected: %s", exc)
            yield RunErrorEvent(message=_safe_error(exc))
            return
        preview_context = _filter_turn_context(ctx, ceiling)
        yield StateSnapshotEvent(
            snapshot={
                "session_id": ctx.session_id,
                "backend": "builtin",
                "role": ctx.actor.role,
                "endpoint": endpoint.name,
                "location": endpoint.location,
                "data_class_ceiling": ceiling.name,
                "context_redacted": False,
                "active_route": preview_context.active_route,
                "phase": "policy",
                "queue_waiting": False,
            }
        )
        yield StepStartedEvent(stepName="policy_check")
        history = self._model_history(ctx.history, ceiling=ceiling)
        try:
            context_redacted = await asyncio.to_thread(
                self._enforce_turn_policy,
                endpoint,
                ceiling,
                ctx,
                history,
                role=role,
            )
        except DataClassViolationError as exc:
            yield StepFinishedEvent(stepName="policy_check")
            logger.warning("chat data policy blocked: %s", exc)
            yield RunErrorEvent(message=str(exc), code="data_policy")
            return
        yield StepFinishedEvent(stepName="policy_check")
        limiter = endpoint_limiter(endpoint)
        was_queued = limiter.is_full()
        if was_queued:
            yield StateDeltaEvent(
                delta=[
                    {"op": "replace", "path": "/context_redacted", "value": context_redacted},
                    {"op": "replace", "path": "/phase", "value": "queued"},
                    {"op": "replace", "path": "/queue_waiting", "value": True},
                ]
            )
            yield CustomEvent(
                name="bacmap.queue_status",
                value={"queued": True, "endpoint": endpoint.name},
            )
        else:
            yield StateDeltaEvent(
                delta=[
                    {"op": "replace", "path": "/context_redacted", "value": context_redacted},
                    {"op": "replace", "path": "/phase", "value": "running"},
                ]
            )
        queue_cleared = not was_queued
        try:
            async with limiter.async_slot(
                acquire_timeout=float(endpoint.request_timeout_s)
            ):
                if was_queued:
                    queue_cleared = True
                    yield CustomEvent(
                        name="bacmap.queue_status",
                        value={"queued": False, "endpoint": endpoint.name},
                    )
                    yield StateDeltaEvent(
                        delta=[
                            {"op": "replace", "path": "/queue_waiting", "value": False},
                            {"op": "replace", "path": "/phase", "value": "running"},
                        ]
                    )
                side = _SideEventBuffer()
                built_model = self._build_model(endpoint)
                owns_model = self._model_override is None
                try:
                    agent = Agent(
                        built_model,
                        instructions=self._instructions(ctx, ceiling=ceiling),
                        tools=self._build_tools(
                            ctx, ceiling, side, endpoint.location, endpoint=endpoint
                        ),
                        model_settings=_model_settings(endpoint),
                        retries=0,
                    )
                    async for event in self._stream_agent(
                        agent, ctx, side, ceiling, history=history
                    ):
                        yield event
                finally:
                    if owns_model:
                        await self._close_model_client(built_model)
        except Exception as exc:
            logger.warning("chat builtin run failed: %s", exc, exc_info=True)
            if not queue_cleared:
                yield CustomEvent(
                    name="bacmap.queue_status",
                    value={"queued": False, "endpoint": endpoint.name},
                )
                yield StateDeltaEvent(
                    delta=[{"op": "replace", "path": "/queue_waiting", "value": False}]
                )
            yield RunErrorEvent(message=_safe_error(exc))
            return

    async def _stream_agent(  # noqa: C901 — AG-UI 模型/工具节点状态机
        self,
        agent: Any,
        ctx: ChatRunContext,
        side: Any,
        ceiling: DataClass = DataClass.D4,
        *,
        history: list[Any] | None = None,
    ) -> AsyncIterator[AgUiEvent]:
        if history is None:
            history = self._model_history(ctx.history, ceiling=ceiling)
        phase = "running"
        pending_interrupt: dict[str, Any] | None = None
        async with agent.iter(ctx.message, message_history=history) as run:
            async for node in run:
                if isinstance(node, ModelRequestNode):
                    if phase != "running":
                        phase = "running"
                        yield StateDeltaEvent(
                            delta=[{"op": "replace", "path": "/phase", "value": "running"}]
                        )
                    yield StepStartedEvent(stepName="model_turn")
                    try:
                        async with node.stream(run.ctx) as req_stream:
                            async for event in self._stream_model_events(req_stream, ctx):
                                yield event
                    except Exception:
                        yield StepFinishedEvent(stepName="model_turn")
                        raise
                    yield StepFinishedEvent(stepName="model_turn")
                elif isinstance(node, CallToolsNode):
                    tool_step_open = False
                    try:
                        async with node.stream(run.ctx) as handle_stream:
                            async for event in self._stream_tool_events(handle_stream, side):
                                if not tool_step_open:
                                    tool_step_open = True
                                    if phase != "tools":
                                        phase = "tools"
                                        yield StateDeltaEvent(
                                            delta=[
                                                {
                                                    "op": "replace",
                                                    "path": "/phase",
                                                    "value": "tools",
                                                }
                                            ]
                                        )
                                    yield StepStartedEvent(stepName="tool_execution")
                                if (
                                    isinstance(event, CustomEvent)
                                    and event.name == "bacmap.plan_card"
                                    and isinstance(event.value, dict)
                                    and event.value.get("state") == "awaiting_confirmation"
                                ):
                                    pending_interrupt = {
                                        "type": "plan_confirmation",
                                        "plan_id": str(event.value.get("plan_id") or ""),
                                        "version": event.value.get("version"),
                                        "plan_hash": str(event.value.get("plan_hash") or ""),
                                    }
                                yield event
                    except Exception:
                        if tool_step_open:
                            yield StepFinishedEvent(stepName="tool_execution")
                        raise
                    if tool_step_open:
                        yield StepFinishedEvent(stepName="tool_execution")
        yield StateDeltaEvent(
            delta=[{"op": "replace", "path": "/phase", "value": "done"}]
        )
        if pending_interrupt is not None:
            yield RunFinishedEvent(
                threadId=ctx.thread_id,
                runId=ctx.run_id,
                outcome="interrupt",
                interrupt=pending_interrupt,
            )
        else:
            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    async def _stream_model_events(  # noqa: C901 — 流式思考/文本段闭合处理
        self, req_stream: Any, ctx: ChatRunContext
    ) -> AsyncIterator[AgUiEvent]:
        text_ids: dict[int, str] = {}
        thinking_open: dict[int, bool] = {}
        try:
            async for event in req_stream:
                if isinstance(event, PartStartEvent):
                    async for out in self._part_start_events(event, text_ids, thinking_open):
                        yield out
                elif isinstance(event, PartDeltaEvent):
                    delta = event.delta
                    if isinstance(delta, ThinkingPartDelta) and delta.content_delta:
                        if not thinking_open.get(event.index):
                            # 部分实现在 delta 前不发 PartStart——懒开思考段，避免前端悬空。
                            thinking_open[event.index] = True
                            yield ThinkingStartEvent()
                            yield ThinkingTextMessageStartEvent()
                        yield ThinkingTextMessageContentEvent(delta=delta.content_delta)
                    elif isinstance(delta, TextPartDelta) and delta.content_delta:
                        mid = text_ids.get(event.index)
                        if mid is None:
                            # 部分实现在 delta 前不发 PartStart——懒开文本段，避免丢字。
                            mid = new_id("cm_msg_")
                            text_ids[event.index] = mid
                            yield TextMessageStartEvent(messageId=mid)
                        yield TextMessageContentEvent(messageId=mid, delta=delta.content_delta)
                elif isinstance(event, PartEndEvent):
                    part = event.part
                    if isinstance(part, ThinkingPart) and thinking_open.pop(event.index, False):
                        yield ThinkingTextMessageEndEvent()
                        yield ThinkingEndEvent()
                    elif isinstance(part, TextPart) and event.index in text_ids:
                        yield TextMessageEndEvent(messageId=text_ids.pop(event.index))
        except Exception:
            for _index in sorted(thinking_open):
                yield ThinkingTextMessageEndEvent()
                yield ThinkingEndEvent()
            thinking_open.clear()
            for index in sorted(text_ids):
                yield TextMessageEndEvent(messageId=text_ids[index])
            text_ids.clear()
            raise
        # 流中断/上游缺 PartEnd：关闭仍开放的思考段与文本消息，前端不得悬停。
        for _index in sorted(thinking_open):
            yield ThinkingTextMessageEndEvent()
            yield ThinkingEndEvent()
        for index in sorted(text_ids):
            yield TextMessageEndEvent(messageId=text_ids[index])

    @staticmethod
    async def _part_start_events(
        event: Any,
        text_ids: dict[int, str],
        thinking_open: dict[int, bool],
    ) -> AsyncIterator[AgUiEvent]:
        part = event.part
        if isinstance(part, ThinkingPart):
            thinking_open[event.index] = True
            yield ThinkingStartEvent()
            yield ThinkingTextMessageStartEvent()
            if part.content:
                yield ThinkingTextMessageContentEvent(delta=part.content)
        elif isinstance(part, TextPart):
            message_id = new_id("cm_msg_")
            text_ids[event.index] = message_id
            yield TextMessageStartEvent(messageId=message_id)
            if part.content:
                yield TextMessageContentEvent(messageId=message_id, delta=part.content)

    async def _stream_tool_events(
        self, handle_stream: Any, side: Any
    ) -> AsyncIterator[AgUiEvent]:
        async for event in handle_stream:
            if isinstance(event, FunctionToolCallEvent):
                part = event.part
                args = part.args
                if not isinstance(args, str):
                    args = _dump(args) if args else ""
                yield ToolCallStartEvent(
                    toolCallId=part.tool_call_id,
                    toolCallName=part.tool_name,
                )
                if args:
                    yield ToolCallArgsEvent(toolCallId=part.tool_call_id, delta=args)
                yield ToolCallEndEvent(toolCallId=part.tool_call_id)
            elif isinstance(event, FunctionToolResultEvent):
                raw = event.part.content
                text = raw if isinstance(raw, str) else _dump(raw)
                yield ToolCallResultEvent(
                    messageId=new_id("cm_tool_"),
                    toolCallId=event.part.tool_call_id,
                    content=text[:_TOOL_RESULT_WIRE_LIMIT],
                )
                if isinstance(side, _SideEventBuffer):
                    for side_event in side.drain():
                        yield side_event
                else:
                    while side:
                        yield side.pop(0)
