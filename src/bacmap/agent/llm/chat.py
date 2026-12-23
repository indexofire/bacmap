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
"""

from __future__ import annotations

import functools
import json
import logging
import re
import threading
from collections import deque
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
    StateSnapshotEvent,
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
from bacmap.agent.llm.concurrency import endpoint_limiter
from bacmap.agent.llm.endpoints import (
    LlmConfig,
    LlmEndpoint,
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
from bacmap.tasks.params import PlannableTask
from bacmap.tools.spec import DataClass, Effect, ToolContext

if TYPE_CHECKING:
    from bacmap.store.chat import ChatMessage

logger = logging.getLogger(__name__)

_TOOL_RESULT_WIRE_LIMIT = 16_000
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WEB_RBAC_ROLES = frozenset({"admin", "analyst", "researcher", "user"})
_ATTACHMENT_SAMPLE_BYTES = 32 * 1024
_ATTACHMENT_SAMPLE_LINES = 50
_HOST_PATH_SCRUB_RE = re.compile(
    r"(?:(?:/(?:home|Users|tmp|var|opt|etc|root|usr|data|mnt|srv|proc)/[^\s'\"()\[\]{},;:]+)"
    r"|(?:[A-Za-z]:\\[^\s'\"()\[\]{},;:]+))"
)
_CSV_D4_HEADER_RE = re.compile(
    r"(?:^|[,\t;\"'\s])(?:patient(?:[_ -]?(?:id|name|phone|age|gender|address))?"
    r"|full[_ -]?name|phone|mobile|tel|telephone|id[_ -]?card|national[_ -]?id"
    r"|ssn|mrn|dob|birth[_ -]?date|email|e-mail|address|home[_ -]?address"
    r"|患者|病人|姓名|电话|手机号|身份证|住址|邮箱)(?:$|[,\t;\"'\s])",
    re.IGNORECASE,
)
_CSV_D3_HEADER_RE = re.compile(
    r"(?:^|[,\t;\"'\s])(?:sequence|dna[_ -]?seq|fasta|contig[_ -]?seq|nuc[_ -]?seq"
    r"|核苷酸序列|基因序列)(?:$|[,\t;\"'\s])",
    re.IGNORECASE,
)


class _SideEventBuffer:
    """Thread-safe buffer for side-channel AG-UI events produced by sync/async tools."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque[AgUiEvent] = deque()

    def append(self, event: AgUiEvent) -> None:
        with self._lock:
            self._items.append(event)

    def drain(self) -> list[AgUiEvent]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return items


def _scrub_host_paths(value: Any) -> Any:
    """Recursively replace absolute host paths in structured payloads."""
    if isinstance(value, str):
        return _HOST_PATH_SCRUB_RE.sub("[redacted-path]", value)
    if isinstance(value, dict):
        return {k: _scrub_host_paths(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_host_paths(item) for item in value]
    return value


def _guard_tool_output_for_ceiling(
    text: str,
    ceiling: DataClass,
    *,
    tool_name: str = "",
    endpoint: LlmEndpoint | None = None,
    purpose: str = "chat",
    role: str | None = None,
) -> str:
    """Send-time ADR-16 gate on tool return text before feeding it back to the LLM."""
    if ceiling >= DataClass.D4 or not text:
        return text
    classified = classify_text_data_class(text)
    if classified <= ceiling:
        return text
    audit_llm_event(
        "llm.tool_redact",
        purpose=purpose,
        endpoint=endpoint.name if endpoint is not None else "unknown",
        location=endpoint.location if endpoint is not None else "unknown",
        tool=tool_name,
        data_class=classified,
        ceiling=ceiling,
        role=role,
        reason="tool_output_exceeds_effective_ceiling",
    )
    return _dump(
        {
            "withheld": True,
            "tool": tool_name,
            "reason": (
                f"tool output classified as {classified.name} exceeds "
                f"effective data ceiling {ceiling.name}"
            ),
        }
    )


def _attachment_content_class(item: Any) -> DataClass:
    """Inspect a bounded sample of a CSV/TSV attachment for D2-D4 content/headers."""
    raw_path = str(getattr(item, "path", "") or "")
    if not raw_path:
        return DataClass.D0
    path = Path(raw_path)
    if not path.is_file():
        return DataClass.D0
    try:
        with path.open("rb") as fh:
            chunk = fh.read(_ATTACHMENT_SAMPLE_BYTES)
    except OSError as exc:
        logger.debug("chat: failed reading attachment sample %s: %s", raw_path, exc)
        return DataClass.D4
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()[:_ATTACHMENT_SAMPLE_LINES]
    sample = "\n".join(lines)
    classified = classify_text_data_class(sample)
    if lines:
        header = lines[0]
        if _CSV_D4_HEADER_RE.search(header):
            classified = max(classified, DataClass.D4)
        elif _CSV_D3_HEADER_RE.search(header):
            classified = max(classified, DataClass.D3)
    return classified


def _sanitize_prompt_field(text: str, limit: int) -> str:
    """Collapse control characters/newlines and bound prompt-injected fields."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(text or "")).strip()
    return cleaned[:limit]


def _safe_error(exc: BaseException) -> str:
    # 异常 message 可能含本机绝对路径/样本信息；对外只给类型名，细节仅本地日志。
    return type(exc).__name__


def _tool_error(exc: BaseException, code: str = "tool_error") -> str:
    logger.warning(
        "chat tool failed code=%s error_type=%s: %s",
        code,
        type(exc).__name__,
        exc,
        exc_info=True,
    )
    return _dump({"error": code, "error_type": type(exc).__name__})


def _guard_tool_result(fn: Any) -> Any:
    """Convert unexpected tool exceptions into a path-free error envelope."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            return _tool_error(exc, f"{fn.__name__}_error")

    return wrapper


def _page_context_class(page: Any) -> DataClass:
    parts = [
        str(getattr(page, "entity_type", "") or ""),
        str(getattr(page, "entity_id", "") or ""),
        str(getattr(page, "route", "") or ""),
        str(getattr(page, "title", "") or ""),
    ]
    classified = classify_text_data_class("\n".join(parts))
    if getattr(page, "entity_id", ""):
        classified = max(classified, DataClass.D2)
    return classified


def _attachment_metadata_class(item: Any) -> DataClass:
    filename = str(getattr(item, "filename", "") or "")
    # Attachment existence/name is at least local file metadata (D2); names can
    # themselves embed patient/sample identifiers and escalate further.
    return max(classify_text_data_class(filename), DataClass.D2)


def _history_payload_class(messages: list[Any]) -> DataClass:
    highest = DataClass.D0
    for message in messages:
        for part in getattr(message, "parts", []) or []:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                highest = max(highest, classify_text_data_class(content))
    return highest


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _resolve_internal_role(actor_or_role: Any) -> str | None:
    """Resolve an internal ADR-10 role.yaml name, never colliding with Web RBAC roles.

    Web RBAC operators (``admin``, ``analyst``, ``researcher``, ``user``) have
    permissions governed by ``interfaces.web.rbac`` and endpoint policy, NOT
    internal ``roles/<name>.role.yaml`` manifests. Internal ADR-10 roles are
    resolved only when:
    - ``actor.internal_role`` is explicitly set to a non-empty role name; or
    - ``role`` names a non-Web internal role (e.g. ``curator``, ``miner``, ``writer``); or
    - a synthetic internal-agent ``ChatActor`` passes ``role="analyst"`` with
      ``can_confirm_plans=False`` and ``internal_role=None`` (ADR-21 internal agents
      cannot confirm plans, whereas Web ``Role.ANALYST`` always has ``PLAN_CONFIRM``).
    """
    from bacmap.agent import roledef

    try:
        known_roles = roledef.list_roles()
    except (OSError, ValueError) as exc:
        logger.debug("chat: roledef catalog unavailable: %s", exc)
        return None

    if isinstance(actor_or_role, str):
        role = actor_or_role.strip()
        if not role or role in _WEB_RBAC_ROLES:
            return None
        return role if role in known_roles else None

    explicit = getattr(actor_or_role, "internal_role", None)
    if explicit is not None:
        cleaned = str(explicit).strip()
        return cleaned if cleaned and cleaned in known_roles else None

    role = str(getattr(actor_or_role, "role", "") or "").strip()
    if not role:
        return None
    if role in _WEB_RBAC_ROLES:
        if (
            role == "analyst"
            and not bool(getattr(actor_or_role, "can_confirm_plans", False))
            and "analyst" in known_roles
        ):
            return "analyst"
        return None
    return role if role in known_roles else None


def _actor_role_def(actor_or_role: Any) -> Any:
    """Return the role.yaml policy when the actor explicitly names an internal role."""
    from bacmap.agent import roledef

    resolved = _resolve_internal_role(actor_or_role)
    if not resolved:
        return None
    return roledef.load_role_def(resolved)


class _TaskTooling:
    """任务查询工具面（按角色分层；D2 以下脱敏，D4 以下经发送前门禁）。"""

    def __init__(
        self,
        engine: Any,
        home: Path,
        actor: Any,
        ceiling: DataClass,
        side: Any,
        *,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._engine = engine
        self._home = home
        self._actor = actor
        self._ceiling = ceiling
        self._side = side
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role

    def _redact(self, data: dict[str, Any]) -> dict[str, Any]:
        out = dict(data)
        if self._ceiling < DataClass.D2:
            if out.get("message"):
                out["message"] = ""
                out["message_withheld"] = True
            for key in ("params", "params_json", "workspace_path"):
                out.pop(key, None)
            return _scrub_host_paths(out)
        if self._ceiling < DataClass.D4:
            out = _scrub_host_paths(out)
            msg = str(out.get("message") or "")
            if msg and classify_text_data_class(msg) > self._ceiling:
                out["message"] = ""
                out["message_withheld"] = True
        return out

    @_guard_tool_result
    def task_status(self, task_id: str) -> str:
        """查询任务状态（state/step/message）。普通用户仅能查询本人任务。"""
        if not self._actor.can_read_all:
            try:
                task = self._engine.get_task(task_id)
            except KeyError:
                return _dump({"error": "task not found"})
            if task.get("submitted_by") != self._actor.username:
                return _dump({"error": "task not found"})
        try:
            st = self._engine.status(task_id)
        except KeyError:
            return _dump({"error": "task not found"})
        data = self._redact(st.model_dump(mode="json"))
        self._side.append(
            CustomEvent(
                name="bacmap.task_ref",
                value={"task_id": task_id, "state": data.get("state", "")},
            )
        )
        return _dump(data)

    @_guard_tool_result
    def list_tasks(self, limit: int = 20, task_type: str = "") -> str:
        """列出最近的任务（可按类型过滤）。"""
        rows = self._engine.list_tasks(limit, task_type=task_type or "")
        return _dump({"items": [self._redact(dict(r)) for r in rows]})

    @_guard_tool_result
    def task_result(self, task_id: str) -> str:
        """已完成任务的结果摘要（run_id 与门结论）。"""
        try:
            st = self._engine.status(task_id)
            result = self._engine.workflow_result(task_id)
        except KeyError:
            return _dump({"error": "task not found"})
        out: dict[str, Any] = {
            "task_id": task_id,
            "state": st.state.value,
            "finished": result is not None,
        }
        if result is not None:
            if self._ceiling < DataClass.D2:
                out["result_withheld"] = True
            elif self._ceiling < DataClass.D4:
                out["run_id"] = result.get("run_id")
                scrubbed = _scrub_host_paths(result)
                serialized = _dump(scrubbed)
                classified = classify_text_data_class(serialized)
                if classified > self._ceiling:
                    audit_llm_event(
                        "llm.tool_redact",
                        purpose=self._purpose,
                        endpoint=(
                            self._endpoint.name if self._endpoint is not None else "unknown"
                        ),
                        location=(
                            self._endpoint.location
                            if self._endpoint is not None
                            else "unknown"
                        ),
                        tool="bacmap_task_result",
                        data_class=classified,
                        ceiling=self._ceiling,
                        role=self._role,
                        reason="workflow_result_exceeds_effective_ceiling",
                    )
                    out["result_withheld"] = True
                    out["withheld_reason"] = (
                        f"result classified as {classified.name} exceeds "
                        f"effective ceiling {self._ceiling.name}"
                    )
                else:
                    out["result"] = scrubbed
            else:
                out["run_id"] = result.get("run_id")
                out["result"] = result
        return _dump(out)

    @_guard_tool_result
    def my_samples(self, query: str = "", limit: int = 20) -> str:
        """列出当前用户自己的样本（严格 owner 隔离）。"""
        if self._ceiling < DataClass.D2:
            return _dump({"withheld": True, "reason": "data ceiling below D2"})
        from bacmap.store.strain_index import StrainGenotypeIndex

        gom_db = self._home / "gom.sqlite"
        if not gom_db.is_file():
            return _dump({"items": [], "total": 0})
        with StrainGenotypeIndex(gom_db) as index:
            items, total = index.sample_page(
                query=query,
                owner_user_id=self._actor.username,
                limit=max(1, min(limit, 100)),
            )
        raw = _dump({"items": items, "total": total})
        return _guard_tool_output_for_ceiling(
            raw,
            self._ceiling,
            tool_name="bacmap_my_samples",
            endpoint=self._endpoint,
            purpose=self._purpose,
            role=self._role,
        )

    @_guard_tool_result
    def my_tasks(self, limit: int = 20, task_type: str = "") -> str:
        """列出当前用户自己提交的任务。"""
        rows = self._engine.list_tasks(
            limit, task_type=task_type or "", submitted_by=self._actor.username
        )
        return _dump({"items": [self._redact(dict(r)) for r in rows]})

    def tools(self) -> list[Tool]:
        tools = [
            Tool(
                self.task_status,
                name="bacmap_task_status",
                description=(
                    "查询任务状态（state: running/succeeded/failed/awaiting_approval/cancelled）。"
                ),
            )
        ]
        if self._actor.can_read_all:
            tools.extend(
                [
                    Tool(
                        self.list_tasks,
                        name="bacmap_list_tasks",
                        description="列出最近的分析/策展/挖掘任务及其状态。",
                    ),
                    Tool(
                        self.task_result,
                        name="bacmap_task_result",
                        description="已完成任务的结果摘要；大文件与报告请在控制台查看。",
                    ),
                ]
            )
        else:
            tools.extend(
                [
                    Tool(
                        self.my_samples,
                        name="bacmap_my_samples",
                        description="列出你自己名下的样本（不含其他用户的数据）。",
                    ),
                    Tool(
                        self.my_tasks,
                        name="bacmap_my_tasks",
                        description="列出你自己提交的任务及状态。",
                    ),
                ]
            )
        return tools


class _PlanTooling:
    """计划工具（ADR-21：模型只能创建/修订/查询；确认只在可信界面）。"""

    def __init__(
        self,
        service: Any,
        engine: Any,
        actor: Any,
        side: Any,
        *,
        ceiling: DataClass = DataClass.D4,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._service = service
        self._engine = engine
        self._actor = actor
        self._side = side
        self._ceiling = ceiling
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role

    def _card(self, rec: Any) -> dict[str, Any]:
        return {
            "plan_id": rec.plan_id,
            "version": rec.version,
            "state": rec.state.value,
            "plan_hash": rec.plan_hash,
            "short_hash": rec.short_hash,
            "rationale": rec.rationale,
            "tasks": [t.model_dump(mode="json") for t in rec.tasks],
            "task_ids": list(rec.task_ids),
            "created_by": rec.created_by,
            "can_confirm": self._actor.can_confirm_plans,
        }

    def _summary_card(self, rec: Any) -> dict[str, Any]:
        """D0/D1-safe plan summary without D2+ paths, samples, scripts, or rationale."""
        return {
            "plan_id": rec.plan_id,
            "version": rec.version,
            "state": rec.state.value,
            "plan_hash": rec.plan_hash,
            "short_hash": rec.short_hash,
            "task_count": len(rec.tasks),
            "task_types": [str(getattr(t, "task_type", "")) for t in rec.tasks],
            "task_ids": list(rec.task_ids),
            "can_confirm": self._actor.can_confirm_plans,
            "details_withheld": True,
        }

    def _model_card(self, rec: Any) -> dict[str, Any]:
        if self._ceiling < DataClass.D2:
            return self._summary_card(rec)
        card = self._card(rec)
        if self._ceiling < DataClass.D4:
            scrubbed = _scrub_host_paths(card)
            classified = classify_text_data_class(_dump(scrubbed))
            if classified > self._ceiling:
                audit_llm_event(
                    "llm.tool_redact",
                    purpose=self._purpose,
                    endpoint=(
                        self._endpoint.name if self._endpoint is not None else "unknown"
                    ),
                    location=(
                        self._endpoint.location
                        if self._endpoint is not None
                        else "unknown"
                    ),
                    tool="bacmap_plan",
                    data_class=classified,
                    ceiling=self._ceiling,
                    role=self._role,
                    reason="plan_card_exceeds_effective_ceiling",
                )
                return self._summary_card(rec)
            return scrubbed
        return card

    def _emit(self, rec: Any) -> None:
        card = self._card(rec)
        self._side.append(CustomEvent(name="bacmap.plan_card", value=card))
        for tid in rec.task_ids:
            self._side.append(
                CustomEvent(
                    name="bacmap.task_ref",
                    value={"task_id": tid, "plan_id": rec.plan_id},
                )
            )

    def _maybe_auto_confirm(self, rec: Any) -> Any:
        if not self._actor.can_confirm_plans:
            return rec
        from bacmap.interfaces.mcp.confirm import auto_confirm_allows

        if auto_confirm_allows(Path(self._engine.home), rec.tasks):
            return self._service.confirm(
                rec.plan_id, rec.version, rec.plan_hash, "policy:auto-confirm"
            )
        return rec

    def _check_user_tasks(self, tasks: list[Any]) -> str | None:
        role_def = _actor_role_def(self._actor)
        if role_def is not None:
            for t in tasks:
                task_type = str(getattr(t, "task_type", ""))
                try:
                    role_def.ensure_task_type_allowed(task_type)
                except PermissionError as exc:
                    return _dump({"error": str(exc)})
        if self._actor.can_confirm_plans:
            return None
        for t in tasks:
            if str(getattr(t, "task_type", "")) not in ("analyze", "reanalyze"):
                return _dump(
                    {
                        "error": "你的角色只能创建 analyze/reanalyze 类型的计划；"
                        "其他类型请由 analyst/admin 创建"
                    }
                )
        return None

    def _run_guarded(self, fn: Any) -> str:
        from bacmap.application.errors import ApplicationError

        try:
            rec = fn()
        except ApplicationError as exc:
            return _dump(exc.to_dict())
        except Exception as exc:
            return _tool_error(exc, "plan_tool_error")
        self._emit(rec)
        return _dump(self._model_card(rec))

    @_guard_tool_result
    def create_plan(self, tasks: list[PlannableTask], rationale: str = "") -> str:
        """创建分析计划。计划创建后必须由用户在控制台确认才会执行；
        你不能自行确认。"""
        rejected = self._check_user_tasks(tasks)
        if rejected is not None:
            return rejected

        def _do() -> Any:
            rec = self._service.create(tasks, rationale, self._actor.username)
            return self._maybe_auto_confirm(rec)

        return self._run_guarded(_do)

    @_guard_tool_result
    def revise_plan(self, plan_id: str, tasks: list[PlannableTask], rationale: str = "") -> str:
        """修订未确认/已拒绝的计划（产生新版本，旧版本作废）。"""
        rejected = self._check_user_tasks(tasks)
        if rejected is not None:
            return rejected
        from bacmap.application.errors import ApplicationError

        try:
            existing = self._service.get(plan_id)
        except ApplicationError as exc:
            return _dump(exc.to_dict())
        if not self._actor.can_confirm_plans and existing.created_by != self._actor.username:
            return _dump({"error": "只能修订自己创建的计划"})

        def _do() -> Any:
            rec = self._service.revise(plan_id, tasks, rationale, self._actor.username)
            return self._maybe_auto_confirm(rec)

        return self._run_guarded(_do)

    @_guard_tool_result
    def get_plan(self, plan_id: str, version: int | None = None) -> str:
        """查询计划状态；确认后返回 task_ids 供 bacmap_task_status 跟踪。"""
        from bacmap.application.errors import ApplicationError

        try:
            rec = self._service.get(plan_id, version)
        except ApplicationError as exc:
            return _dump(exc.to_dict())
        if not self._actor.can_read_all and rec.created_by != self._actor.username:
            return _dump({"error": "plan not found"})
        self._emit(rec)
        return _dump(self._model_card(rec))


class _GaxisChatTooling:
    """把可选的 gaxis 上游工具接入 Web 对话（与 MCP 适配器同一套数据级别门控）。

    gaxis 仍是独立进程；这里只做工具注册、JSON 调用和 run 归属校验，不 import 渲染器。
    未设置 ``BACMAP_GAXIS_URL`` 时返回空列表，对话行为完全不变。

    论文 ingest 和代码复现是长任务（网络/沙箱），不在同步聊天里直接开放；
    它们应走 plan/task 审批，避免一轮对话被数分钟的任务阻塞。
    """

    _DEFERRED = frozenset({"ingest_paper", "reproduce_chart_code"})

    def __init__(
        self,
        home: Path,
        engine: Any,
        actor: Any,
        ceiling: DataClass,
        side: Any,
        attachments: list[Any] | None = None,
        *,
        session_id: str = "",
        allow_arbitrary_paths: bool = False,
        endpoint: LlmEndpoint | None = None,
        purpose: str = "chat",
        role: str | None = None,
    ) -> None:
        self._home = Path(home)
        self._engine = engine
        self._actor = actor
        self._ceiling = ceiling
        self._side = side
        self._attachments = {str(item.attachment_id): item for item in (attachments or [])}
        self._allow_arbitrary_paths = allow_arbitrary_paths
        self._session = session_id
        self._endpoint = endpoint
        self._purpose = purpose
        self._role = role
        self._upstream: Any | None = None

    def _build(self) -> Any:
        if self._upstream is not None:
            return self._upstream
        from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
        from bacmap.interfaces.mcp.upstream.gaxis import build_upstream

        profile = ProfileSpec(
            profile=(
                McpProfile.LOCAL_TRUSTED if self._ceiling >= DataClass.D3 else McpProfile.CLOUD
            ),
            max_data_class=self._ceiling,
            actor=self._actor.username,
        )
        self._upstream = build_upstream(profile)
        return self._upstream

    def _resolve_file_arg(self, key: str, raw: str) -> str:
        if raw.startswith("attachment:"):
            attachment = self._attachments.get(raw.removeprefix("attachment:"))
            if attachment is None:
                raise ValueError(f"unknown attachment: {raw}")
            if self._ceiling < DataClass.D4:
                content_class = _attachment_content_class(attachment)
                if content_class > self._ceiling:
                    raise ValueError(
                        f"attachment content {content_class.name} exceeds "
                        f"effective ceiling {self._ceiling.name}"
                    )
            return attachment.path
        if not self._allow_arbitrary_paths:
            raise ValueError(f"{key} must be attachment:<id> in chat")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{key} must be an absolute path")
        return str(path)

    def _resolve_paths(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Only uploaded attachments may be used as gaxis table paths in chat."""
        resolved = dict(arguments)
        for key in ("data_path", "schema_path", "query_image_path"):
            raw = resolved.get(key)
            if not isinstance(raw, str) or not raw:
                continue
            resolved[key] = self._resolve_file_arg(key, raw)
        inputs = resolved.get("inputs")
        if inputs:
            if not self._allow_arbitrary_paths:
                raise ValueError("input paths are not available in chat; use data_path")
            if not isinstance(inputs, dict) or not all(
                isinstance(value, str) and Path(value).expanduser().is_absolute()
                for value in inputs.values()
            ):
                raise ValueError("all input paths must be absolute")
            resolved["inputs"] = {
                key: str(Path(value).expanduser()) for key, value in inputs.items()
            }
        return resolved

    def _resolve_amr_paths(
        self, tree_edges_path: str | None, out_dir: str | None
    ) -> tuple[str | None, str | None]:
        tree_edges = (
            self._resolve_file_arg("tree_edges_path", tree_edges_path)
            if tree_edges_path is not None
            else None
        )
        resolved_out: str | None = None
        if out_dir is not None:
            path = Path(out_dir).expanduser()
            if not path.is_absolute():
                raise ValueError("out_dir must be an absolute path")
            target = path.resolve()
            home = self._home.resolve()
            if target != home and home not in target.parents:
                raise ValueError("out_dir must be inside BACMAP_HOME")
            resolved_out = str(target)
        return tree_edges, resolved_out

    def _card_from_payload(
        self,
        payload: dict[str, Any],
        *,
        storage: str,
        run_id: str | None = None,
    ) -> None:
        figure_id = str(payload.get("figure_id") or "")
        if not figure_id:
            return
        paths: dict[str, str] = {}
        if storage == "chat":
            from bacmap.agent.chat.attachments import ChatAttachmentStore

            outputs = payload.get("outputs") or []
            if isinstance(outputs, list):
                paths = ChatAttachmentStore(self._home).save_figure(
                    self._session_id(),
                    figure_id,
                    [item for item in outputs if isinstance(item, dict)],
                )
            if not paths:
                return
        value: dict[str, Any] = {
            "figure_id": figure_id,
            "storage": storage,
            "figure_kind": str(payload.get("kind") or "figure"),
            "analysis_run_id": payload.get("analysis_run_id"),
            "lint_ok": payload.get("lint_ok"),
            "panels": payload.get("panels") or [],
        }
        if run_id:
            value["run_id"] = run_id
        self._side.append(CustomEvent(name="bacmap.figure_ref", value=value))

    def _session_id(self) -> str:
        # The attachment root is session-scoped; the tooling is built per run.
        return self._session

    def _run_visible(self, run_id: str) -> bool:
        """A normal user may only ask for a run from one of their own tasks."""
        if self._actor.can_read_all:
            return True
        from bacmap.store.runs import read_run

        try:
            run = read_run(run_id, self._home / "runs.sqlite")
        except Exception:
            logger.debug("chat gaxis: run lookup failed for %s", run_id, exc_info=True)
            return False
        if run is None or not run.task_id:
            return False
        try:
            task = self._engine.get_task(run.task_id)
        except Exception:
            logger.debug("chat gaxis: task lookup for run %s failed", run_id, exc_info=True)
            return False
        return str(task.get("submitted_by", "")) == self._actor.username

    def _amr_tool(self) -> Tool | None:
        from bacmap.interfaces.mcp.upstream.amr_figure import _render

        async def run(
            run_id: str,
            min_prevalence: float = 0.3,
            min_support: int = 2,
            tree_edges_path: str | None = None,
            tree_annotation: str = "auto",
            out_dir: str | None = None,
        ) -> str:
            if not self._run_visible(run_id):
                return _dump({"error": "run not found"})
            try:
                resolved_tree, resolved_out = self._resolve_amr_paths(
                    tree_edges_path, out_dir
                )
            except ValueError as exc:
                return _dump({"error": str(exc)})
            try:
                text = await _render(
                    {
                        "run_id": run_id,
                        "min_prevalence": min_prevalence,
                        "min_support": min_support,
                        "tree_edges_path": resolved_tree,
                        "tree_annotation": tree_annotation,
                        "out_dir": resolved_out,
                    },
                    home=self._home,
                )
            except Exception as exc:
                return _tool_error(exc, "amr_render_error")
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                return _guard_tool_output_for_ceiling(
                    text,
                    self._ceiling,
                    tool_name="bacmap_chart_amr_summary",
                    endpoint=self._endpoint,
                    purpose=self._purpose,
                    role=self._role,
                )
            if isinstance(payload, dict):
                self._card_from_payload(payload, storage="run", run_id=run_id)
            return _guard_tool_output_for_ceiling(
                text,
                self._ceiling,
                tool_name="bacmap_chart_amr_summary",
                endpoint=self._endpoint,
                purpose=self._purpose,
                role=self._role,
            )

        schema = {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "bacmap results run id",
                },
                "min_prevalence": {
                    "type": "number",
                    "default": 0.3,
                    "description": "drop genes below this sample prevalence",
                },
                "min_support": {
                    "type": "integer",
                    "default": 2,
                    "description": "minimum co-occurrence support",
                },
                "tree_edges_path": {
                    "type": "string",
                    "description": "optional tree_edges.csv (otherwise auto-detect cgMLST)",
                },
                "tree_annotation": {
                    "type": "string",
                    "enum": ["auto", "source", "st", "species", "none"],
                    "default": "auto",
                    "description": "tree colour column for an auto-detected cgMLST tree",
                },
                "out_dir": {
                    "type": "string",
                    "description": "optional output root (defaults under BACMAP_HOME)",
                },
            },
            "required": ["run_id"],
        }
        return Tool.from_schema(
            run,
            name="bacmap_chart_amr_summary",
            description=(
                "[gaxis/D3] Export AMR calls from a bacmap run and render the gaxis "
                "AMR summary composite (network + tree + prevalence)."
            ),
            json_schema=schema,
        )

    def tools(self) -> list[Tool]:
        upstream = self._build()
        if upstream is None:
            return []
        from bacmap.interfaces.mcp.upstream.gaxis import is_exposable_spec

        tools: list[Tool] = []
        for spec in upstream.visible_specs():
            if not is_exposable_spec(spec):
                continue
            if spec.name in self._DEFERRED:
                continue
            data_class = str(spec.data_class)
            if data_class != "D1" and not self._actor.can_read_all:
                continue
            name = f"{upstream.prefix}{spec.name}"

            async def run(_name: str = name, **kwargs: Any) -> str:
                try:
                    resolved = self._resolve_paths(kwargs)
                except ValueError as exc:
                    return _dump({"error": str(exc)})
                try:
                    text = await upstream.call(_name, resolved)
                except Exception as exc:
                    return _tool_error(exc, "gaxis_tool_error")
                try:
                    payload = json.loads(text)
                except (TypeError, ValueError):
                    return _guard_tool_output_for_ceiling(
                        text,
                        self._ceiling,
                        tool_name=_name,
                        endpoint=self._endpoint,
                        purpose=self._purpose,
                        role=self._role,
                    )
                if isinstance(payload, dict) and payload.get("figure_id"):
                    self._card_from_payload(payload, storage="chat")
                return _guard_tool_output_for_ceiling(
                    text,
                    self._ceiling,
                    tool_name=_name,
                    endpoint=self._endpoint,
                    purpose=self._purpose,
                    role=self._role,
                )

            tools.append(
                Tool.from_schema(
                    run,
                    name=name,
                    description=f"[gaxis/{data_class}] {spec.summary}",
                    json_schema=dict(spec.input_schema),
                )
            )
        if self._actor.can_read_all and self._ceiling >= DataClass.D3:
            amr = self._amr_tool()
            if amr is not None:
                tools.append(amr)
        return tools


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
        ceiling = resolve_effective_ceiling(endpoint, self._llm_config.policy, role)
        return endpoint, ceiling

    # ---- 说明书 -----------------------------------------------------------------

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
        page = ctx.page_context
        if (
            page is not None
            and effective_ceiling >= DataClass.D2
            and _page_context_class(page) <= effective_ceiling
            and (page.entity_type or page.route)
        ):
            entity_type = _sanitize_prompt_field(page.entity_type, 40)
            entity_id = _sanitize_prompt_field(page.entity_id, 120)
            route = _sanitize_prompt_field(page.route, 200)
            parts.append(
                f"当前用户正在浏览: {entity_type} {entity_id} ({route})".strip()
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
        from bacmap.config import debug_allow_cloud_d4, debug_mode

        if location == "cloud":
            return debug_allow_cloud_d4()
        if debug_mode():
            return True
        if self._web_auth_enabled is not None:
            return not self._web_auth_enabled
        try:
            from bacmap.interfaces.web.auth import WebAuthConfig

            return not WebAuthConfig.from_env(None).enabled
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
    ) -> None:
        """Classify the exact current-turn payload before any model call.

        The user message and replayed history must fit the effective ceiling;
        page context / attachment metadata are auxiliary and are stripped when
        they exceed it (fail-closed omission, never sent).
        """
        purpose = self._chat_config.purpose or "chat"
        message_class = classify_text_data_class(ctx.message)
        included_classes: list[DataClass] = [message_class]
        page = ctx.page_context
        if page is not None:
            page_class = _page_context_class(page)
            if ceiling < DataClass.D2 or page_class > ceiling:
                audit_llm_event(
                    "llm.redact",
                    purpose=purpose,
                    endpoint=endpoint.name,
                    location=endpoint.location,
                    data_class=page_class,
                    ceiling=ceiling,
                    role=role,
                    reason="page_context",
                )
            else:
                included_classes.append(page_class)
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
                content_class = _attachment_content_class(item)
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
        )

    # ---- 流式运行 -----------------------------------------------------------------

    def _build_model(self, endpoint: LlmEndpoint) -> Any:
        if self._model_override is not None:
            return self._model_override
        from bacmap.agent.llm.endpoints import build_openai_model

        return build_openai_model(endpoint)

    async def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]:
        yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
        role = self._policy_role(ctx.actor)
        try:
            endpoint, ceiling = self.resolve_chat_endpoint(role=role)
        except Exception as exc:
            logger.warning("chat endpoint policy rejected: %s", exc)
            yield RunErrorEvent(message=_safe_error(exc))
            return
        yield StateSnapshotEvent(
            snapshot={
                "session_id": ctx.session_id,
                "backend": "builtin",
                "role": ctx.actor.role,
                "endpoint": endpoint.name,
                "location": endpoint.location,
                "data_class_ceiling": ceiling.name,
            }
        )
        history = self._model_history(ctx.history, ceiling=ceiling)
        try:
            self._enforce_turn_policy(
                endpoint, ceiling, ctx, history, role=role
            )
        except DataClassViolationError as exc:
            logger.warning("chat data policy blocked: %s", exc)
            yield RunErrorEvent(message=str(exc), code="data_policy")
            return
        limiter = endpoint_limiter(endpoint)
        was_queued = limiter.is_full()
        if was_queued:
            yield CustomEvent(
                name="bacmap.queue_status",
                value={"queued": True, "endpoint": endpoint.name},
            )
        try:
            async with limiter.async_slot(
                acquire_timeout=float(endpoint.request_timeout_s)
            ):
                if was_queued:
                    yield CustomEvent(
                        name="bacmap.queue_status",
                        value={"queued": False, "endpoint": endpoint.name},
                    )
                side = _SideEventBuffer()
                agent = Agent(
                    self._build_model(endpoint),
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
        except Exception as exc:
            logger.warning("chat builtin run failed: %s", exc, exc_info=True)
            yield RunErrorEvent(message=_safe_error(exc))
            return

    async def _stream_agent(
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
        async with agent.iter(ctx.message, message_history=history) as run:
            async for node in run:
                if isinstance(node, ModelRequestNode):
                    async with node.stream(run.ctx) as req_stream:
                        async for event in self._stream_model_events(req_stream, ctx):
                            yield event
                elif isinstance(node, CallToolsNode):
                    async with node.stream(run.ctx) as handle_stream:
                        async for event in self._stream_tool_events(handle_stream, side):
                            yield event
        yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    async def _stream_model_events(
        self, req_stream: Any, ctx: ChatRunContext
    ) -> AsyncIterator[AgUiEvent]:
        text_ids: dict[int, str] = {}
        thinking_open: dict[int, bool] = {}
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
