"""外部智能体后端的共享助手：卡片提取、提示组装、可用性与工厂。

ACP / Pi RPC 适配器共用此模块，保证无论外部 Harness 用何种协议，
bacmap 计划/任务对象都能提取为原生卡片（``bacmap.plan_card`` /
``bacmap.task_ref``），在控制台内联确认（ADR-21 纪律不变）。
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from bacmap.agent.chat.agui import CustomEvent
from bacmap.agent.chat.config import ExternalAgentConfig
from bacmap.agent.chat.types import ChatBackend, ChatRunContext

TOOL_RESULT_WIRE_LIMIT = 16_000
_SAFE_RESOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
HISTORY_REPLAY_MESSAGES = 40
HISTORY_REPLAY_CHARS = 4000


def _unwrap_json_text(text: str) -> str:
    """MCP 包装 ``{"content":[{"type":"text","text":...}]}`` 拆出内层文本。"""
    try:
        outer = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(outer, dict):
        return text
    content = outer.get("content")
    if not isinstance(content, list):
        return text
    parts = [
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(p for p in parts if p) or text


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """从工具输出中提取首个 JSON 对象（直接 JSON 或混杂文本中的块）。"""
    candidate = _unwrap_json_text(text.strip())
    try:
        data = json.loads(candidate)
        if isinstance(data, dict):
            return data
    except (ValueError, TypeError):
        pass
    # 混杂输出：扫描 {...} 平衡括号块，取首个可解析对象。
    depth = 0
    start = -1
    for i, ch in enumerate(candidate):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                chunk = candidate[start : i + 1]
                try:
                    data = json.loads(chunk)
                except (ValueError, TypeError):
                    start = -1
                    continue
                if isinstance(data, dict):
                    return data
                start = -1
    return None


_BACMAP_CARD_TOOLS = frozenset(
    {
        "bacmap_create_plan",
        "bacmap_revise_plan",
        "bacmap_get_plan",
        "bacmap_submit_task",
        "bacmap_task_status",
        "bacmap_task_result",
        "bacmap_list_tasks",
        "bacmap_my_tasks",
        "bacmap_task_watch",
        "bacmap_task_notifications",
    }
)


class PlanCardRefPayload(BaseModel):
    """最小参考校验：卡片正文必须由服务端 PlanRecord 重建，绝不信任外部文本。"""

    model_config = ConfigDict(extra="ignore")

    plan_id: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1)
    plan_hash: str = Field(min_length=1, max_length=128)

    @field_validator("plan_id", "plan_hash")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("version", mode="before")
    @classmethod
    def _strict_version(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("version must be an integer")
        return value


class FigureRefPayload(BaseModel):
    """Strict whitelist for figure_ref cards (untrusted backend output)."""

    model_config = ConfigDict(extra="ignore")

    figure_id: str = Field(min_length=1, max_length=128)
    storage: Literal["run", "chat"] | None = None
    run_id: str = Field(default="", max_length=128)
    figure_kind: str = Field(default="figure", max_length=64)
    analysis_run_id: str | None = Field(default=None, max_length=128)
    lint_ok: bool | None = None
    panels: list[dict[str, Any]] = Field(default_factory=list, max_length=64)

    @field_validator("figure_id")
    @classmethod
    def _safe_figure_id(cls, value: str) -> str:
        if not _SAFE_RESOURCE_ID.fullmatch(value):
            raise ValueError("invalid figure_id")
        return value

    @field_validator("run_id")
    @classmethod
    def _safe_run_id(cls, value: str) -> str:
        if value and not _SAFE_RESOURCE_ID.fullmatch(value):
            raise ValueError("invalid run_id")
        return value

    @field_validator("figure_kind")
    @classmethod
    def _safe_kind(cls, value: str) -> str:
        if value not in {"figure", "composite"}:
            raise ValueError("invalid figure_kind")
        return value


def validate_plan_card_ref(value: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        data = PlanCardRefPayload.model_validate(dict(value))
    except ValidationError:
        return None
    return {
        "plan_id": data.plan_id,
        "version": data.version,
        "plan_hash": data.plan_hash,
    }


def validate_figure_ref(value: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        data = FigureRefPayload.model_validate(dict(value))
    except ValidationError:
        return None
    try:
        import json

        if len(json.dumps(data.panels, ensure_ascii=False)) > TOOL_RESULT_WIRE_LIMIT:
            return None
    except (TypeError, ValueError, RecursionError):
        return None
    storage = data.storage or ("run" if data.run_id else "chat")
    payload: dict[str, Any] = {
        "figure_id": data.figure_id,
        "storage": storage,
        "figure_kind": data.figure_kind,
        "analysis_run_id": data.analysis_run_id,
        "lint_ok": data.lint_ok,
        "panels": data.panels,
    }
    if data.run_id:
        payload["run_id"] = data.run_id
    return payload


class PlanCardPayload(BaseModel):
    """Strict whitelist for native plan cards extracted from untrusted tool output."""

    model_config = ConfigDict(extra="ignore")

    plan_id: str = Field(min_length=1, max_length=128)
    plan_hash: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1)
    state: str = Field(min_length=1, max_length=64)
    rationale: str = Field(default="", max_length=20_000)
    tasks: list[dict[str, Any]] = Field(default_factory=list)
    task_ids: list[str] = Field(default_factory=list)
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    confirmed_by: str = ""
    confirmed_at: str = ""
    message: str = ""
    inputs: dict[str, str] = Field(default_factory=dict)

    @field_validator("plan_id", "plan_hash", "state")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("version", mode="before")
    @classmethod
    def _strict_version(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("version must be an integer")
        return value

    @field_validator("task_ids", mode="before")
    @classmethod
    def _clean_task_ids(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, str) and item.strip()]


class TaskRefPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    task_id: str = Field(min_length=1, max_length=128)
    state: str = ""
    plan_id: str = ""

    @field_validator("task_id")
    @classmethod
    def _task_id_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("task_id must not be blank")
        return value

    @field_validator("plan_id", mode="before")
    @classmethod
    def _plan_id_text(cls, value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""


def validate_plan_card(
    value: Mapping[str, Any], *, can_confirm: bool
) -> dict[str, Any] | None:
    try:
        data = PlanCardPayload.model_validate(dict(value))
    except ValidationError:
        return None
    payload = data.model_dump(mode="json")
    payload["short_hash"] = data.plan_hash[:12]
    payload["can_confirm"] = can_confirm
    return payload


def validate_task_ref(value: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        data = TaskRefPayload.model_validate(dict(value))
    except ValidationError:
        return None
    payload: dict[str, Any] = {"task_id": data.task_id, "state": data.state}
    if data.plan_id:
        payload["plan_id"] = data.plan_id
    return payload


def extract_bacmap_cards(
    tool_name: str, result_text: str, *, can_confirm: bool
) -> list[CustomEvent]:
    """从工具结果中识别 bacmap 计划/任务对象并生成原生卡片事件。

    仅信任已知 bacmap 计划/任务工具且按严格字段模型白名单解析；
    永不因畸形或非 JSON 输出抛错——无法识别时返回空列表。
    """
    if tool_name not in _BACMAP_CARD_TOOLS:
        return []
    try:
        data = _extract_json_object(result_text)
    except Exception:  # 防御：提取逻辑任何异常都不应炸掉对话流
        logging.getLogger(__name__).debug(
            "chat: extract_bacmap_cards failed for tool=%s", tool_name, exc_info=True
        )
        return []
    if not data:
        return []

    plan = validate_plan_card(data, can_confirm=can_confirm)
    if plan is not None:
        events: list[CustomEvent] = [
            CustomEvent(name="bacmap.plan_card", value=plan)
        ]
        for tid in plan["task_ids"]:
            events.append(
                CustomEvent(
                    name="bacmap.task_ref",
                    value={"task_id": tid, "plan_id": plan["plan_id"]},
                )
            )
        return events

    ref = validate_task_ref(data)
    if ref is not None:
        return [CustomEvent(name="bacmap.task_ref", value=ref)]
    return []


def _effective_history_backends(history: list[Any]) -> list[str]:
    """Infer effective backend_id per message (pairs untagged user turns with reply)."""
    effective = [str(getattr(msg, "backend_id", "") or "").strip() for msg in history]
    for idx, msg in enumerate(history):
        if effective[idx] or getattr(msg, "role", "") != "user":
            continue
        if idx + 1 < len(history) and getattr(history[idx + 1], "role", "") == "assistant":
            next_backend = effective[idx + 1]
            if next_backend:
                effective[idx] = next_backend
    return effective


def format_prompt_with_context(
    ctx: ChatRunContext,
    *,
    include_history: bool = True,
    max_history_messages: int = HISTORY_REPLAY_MESSAGES,
    backend_id: str | None = None,
) -> str:
    """页面上下文与受限持久化历史折叠为头部提示（提示层面，不构成权限依据）。

    外部 Harness 进程/HTTP 会话重建时由适配器传入 ``include_history=True``
    回放最近文本历史；常驻进程复用的轮次传入 False 避免重复喂入。
    为防止内置后端（可能含本地 D4 数据）或其他后端的历史在切换后端时越界
    外泄，仅回放归属同一后端（或无其他后端标记的同会话历史）的消息。
    """
    parts: list[str] = []
    if include_history and ctx.history:
        target_backend = (
            backend_id if backend_id is not None else ctx.backend_id
        ).strip()
        window = list(ctx.history[-max(1, max_history_messages):])
        backends = _effective_history_backends(window)
        lines: list[str] = []
        for msg, msg_backend in zip(window, backends, strict=True):
            if msg.role not in ("user", "assistant"):
                continue
            if msg_backend == "builtin":
                continue
            if msg_backend and target_backend and msg_backend != target_backend:
                continue
            content = msg.content.strip()
            if not content:
                continue
            if len(content) > HISTORY_REPLAY_CHARS:
                content = content[:HISTORY_REPLAY_CHARS] + "…"
            lines.append(f"{msg.role}: {content}")
        if lines:
            parts.append(
                "[对话历史（已持久化，仅供上下文延续）]\n"
                + "\n".join(lines)
                + "\n[/对话历史]"
            )
    page = ctx.page_context
    if page and (page.entity_type or page.route):
        bits = page.entity_type or "page"
        if page.entity_id:
            bits = f"{bits} {page.entity_id}"
        parts.append(f"[bacmap context: {bits} ({page.route})]")
    parts.append(ctx.message)
    return "\n\n".join(parts)


def resolve_external_command(cfg: ExternalAgentConfig) -> list[str]:
    """显式 command 优先；否则按协议取默认启动命令。"""
    if cfg.command:
        return list(cfg.command)
    if cfg.protocol == "dsh":
        if shutil.which("dsh"):
            return ["dsh", "--profile", "acp"]
        return ["npx", "-y", "@deepseek-ai/dsh", "--profile", "acp"]
    if cfg.protocol == "pi-rpc":
        return ["pi", "--mode", "rpc"]
    if cfg.protocol == "opencode":
        return ["opencode", "acp"]
    if cfg.protocol == "hermes":
        if shutil.which("hermes-acp"):
            return ["hermes-acp"]
        return ["hermes", "acp"]
    return []  # acp: 必须显式配置 command 或 url


def check_external_availability(cfg: ExternalAgentConfig) -> tuple[bool, str]:
    """配置面可用性：url 合法即认为可连；否则要求命令存在。"""
    if cfg.url:
        return True, ""
    cmd = resolve_external_command(cfg)
    if not cmd:
        return False, f"外部后端 {cfg.id} 需配置 command 或 url"
    exe = cmd[0]
    if shutil.which(exe) or Path(exe).is_file():
        return True, ""
    return False, f"未找到外部命令 {exe!r}，请先安装或配置绝对路径"


def build_external_backend(cfg: ExternalAgentConfig, home: Path) -> ChatBackend:
    """按协议与传输构造外部后端实例。"""
    if cfg.protocol == "pi-rpc":
        from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend

        return PiRpcExternalBackend(cfg, home)
    if cfg.url:
        from bacmap.agent.chat.acp import AcpHttpBackend

        return AcpHttpBackend(cfg, home)
    from bacmap.agent.chat.acp import AcpStdioBackend

    return AcpStdioBackend(cfg, home)


async def shutdown_chat_runtime(interpreter: Any = None) -> None:
    """Production shutdown hook: stop auto-interpret and reap pooled subprocesses.

    Must be awaited on the Web app's event loop (the loop that created the
    subprocess transports); the FastAPI app should call this from its shutdown
    lifespan / shutdown handler.
    """
    if interpreter is not None:
        interpreter.stop()
    from bacmap.agent.chat.acp import reap_acp_pool
    from bacmap.agent.chat.pi_rpc import reap_pi_pool

    await reap_acp_pool()
    await reap_pi_pool()


async def aclose_external_session(session_id: str) -> None:
    """会话删除时回收其外部后端子进程（kill+wait，best-effort 不抛错）。

    必须在 Web 应用的事件循环内 await——子进程 transport 绑定创建它的循环，
    同步 kill-without-wait 会留下半开传输层（GC 告警/孤儿进程）。
    """
    try:
        from bacmap.agent.chat.acp import aclose_acp_session
        from bacmap.agent.chat.pi_rpc import aclose_pi_session

        await aclose_acp_session(session_id=session_id)
        await aclose_pi_session(session_id=session_id)
    except Exception:  # 清理失败不影响删除操作
        logging.getLogger(__name__).debug("external session cleanup failed", exc_info=True)
