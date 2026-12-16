"""对话编排层：会话归属校验、后端解析、AG-UI 事件转发与持久化。

编排层本身不含任何 LLM/协议实现——后端经工厂注入（内置 pydantic-ai
后端在 ``bacmap.agent.llm.chat``，外部协议适配器在 P2 接入）。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from bacmap.agent.chat.agui import (
    AgUiEvent,
    CustomEvent,
    RunErrorEvent,
    RunFinishedEvent,
    TextMessageContentEvent,
    ThinkingTextMessageContentEvent,
    ToolCallArgsEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    new_id,
)
from bacmap.agent.chat.config import WebChatConfig
from bacmap.agent.chat.external import validate_plan_card, validate_task_ref
from bacmap.agent.chat.types import (
    BackendInfo,
    ChatActor,
    ChatAttachment,
    ChatBackend,
    ChatRunContext,
    PageContext,
)
from bacmap.store.chat import ChatStore

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 16_000
_CARD_EVENTS = ("bacmap.plan_card", "bacmap.task_ref", "bacmap.figure_ref")

BuiltinFactory = Callable[[], ChatBackend]
ExternalFactory = Callable[[str], ChatBackend | None]


def _builtin_availability(home: Path, purpose: str) -> tuple[bool, str]:
    """内置后端可用性：purpose（或 interpretation 回退）能解析到启用端点。"""
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.config import config_path

    try:
        config = load_llm_config(config_path(home))
    except Exception as exc:  # 配置损坏不阻断 Web 启动，仅标记不可用
        logger.warning("chat builtin: llm config unreadable: %s", exc)
        return False, "LLM 配置不可读，内置对话不可用"
    endpoint = config.resolve(purpose)
    if endpoint is None and purpose != "interpretation":
        endpoint = config.resolve("interpretation")
    if endpoint is None:
        return False, (
            "未配置可用的 LLM 端点：请在 config.toml 的 [llm.endpoints] 配置端点，"
            "并在 [llm.routing] 指派 chat 或 interpretation 用途"
        )
    from bacmap.agent.llm.endpoints import credential_status

    ready, reason = credential_status(endpoint)
    if not ready:
        return False, reason
    return True, ""


async def _aclose_stream(stream: AsyncIterator[AgUiEvent]) -> None:
    """Close an async generator stream if the backend returned one."""
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        await aclose()


class ChatOrchestrator:
    """会话/后端/事件流的编排（Web API 层与后端实现之间）。"""

    def __init__(
        self,
        home: Path,
        engine: Any,
        chat_config: WebChatConfig,
        *,
        builtin_backend_factory: BuiltinFactory | None = None,
        external_backend_factory: ExternalFactory | None = None,
    ) -> None:
        self._home = Path(home)
        self._engine = engine
        self._config = chat_config
        self._builtin_factory = builtin_backend_factory
        self._external_factory = external_backend_factory
        self._db = self._home / "data" / "bacmap.sqlite"
        self._builtin_avail_cache: tuple[bool, str] | None = None
        self._external_avail_cache: dict[str, tuple[bool, str]] = {}

    # ---- 能力面 ---------------------------------------------------------------

    def _external_availability(self, ext: Any) -> tuple[bool, str]:
        cached = self._external_avail_cache.get(ext.id)
        if cached is not None:
            return cached
        if self._external_factory is not None:
            try:
                backend = self._external_factory(ext.id)
            except Exception as exc:
                logger.exception("chat: external backend factory failed for %s", ext.id)
                result = (
                    False,
                    f"外部后端构造失败: {type(exc).__name__}: {exc}"[:300],
                )
            else:
                result = (
                    (backend is not None),
                    "" if backend is not None else "外部后端构造失败",
                )
        else:
            from bacmap.agent.chat.external import check_external_availability

            result = check_external_availability(ext)
        self._external_avail_cache[ext.id] = result
        return result

    def available_backends(self, actor: ChatActor) -> list[BackendInfo]:
        out: list[BackendInfo] = []
        if self._config.mode in ("builtin", "both"):
            if self._builtin_factory is not None:
                available, reason = True, ""
            else:
                if self._builtin_avail_cache is None:
                    self._builtin_avail_cache = _builtin_availability(
                        self._home, self._config.builtin.purpose
                    )
                available, reason = self._builtin_avail_cache
            out.append(
                BackendInfo(
                    id="builtin",
                    name="bacmap 内置助手",
                    kind="builtin",
                    protocol="pydantic-ai",
                    available=available,
                    reason=reason,
                )
            )
        if self._config.mode in ("external", "both"):
            for ext in self._config.external:
                if not ext.enabled:
                    continue
                if not (actor.is_admin or actor.role in ext.allowed_roles):
                    continue
                available, reason = self._external_availability(ext)
                out.append(
                    BackendInfo(
                        id=ext.id,
                        name=ext.name,
                        kind="external",
                        protocol=ext.protocol,
                        available=available,
                        reason=reason,
                    )
                )
        return out

    def capabilities_payload(self, actor: ChatActor) -> dict[str, Any]:
        return {
            "enabled": self._config.enabled,
            "mode": self._config.mode,
            "default_backend": self._config.default_backend,
            "backends": [b.model_dump(mode="json") for b in self.available_backends(actor)],
            "can_confirm_plans": actor.can_confirm_plans,
        }

    # ---- 后端解析 ---------------------------------------------------------------

    def _resolve_backend(self, backend_id: str, actor: ChatActor) -> ChatBackend:
        if not self._config.enabled:
            raise RuntimeError("chat is disabled (web.chat.mode = off)")
        if backend_id == "builtin":
            if self._config.mode not in ("builtin", "both"):
                raise KeyError(f"backend not available for this user: {backend_id}")
            if self._builtin_factory is None:
                raise RuntimeError("builtin chat backend is not configured")
            return self._builtin_factory()
        if self._config.mode not in ("external", "both"):
            raise KeyError(f"backend not available for this user: {backend_id}")
        ext = next((item for item in self._config.external if item.id == backend_id), None)
        if (
            ext is None
            or not ext.enabled
            or not (actor.is_admin or actor.role in ext.allowed_roles)
        ):
            raise KeyError(f"backend not available for this user: {backend_id}")
        if self._external_factory is not None:
            try:
                backend = self._external_factory(backend_id)
            except Exception as exc:
                logger.exception("chat: external backend factory failed for %s", backend_id)
                raise RuntimeError(
                    f"external backend construction failed: {type(exc).__name__}: {exc}"
                ) from exc
            if backend is not None:
                return backend
            raise RuntimeError(f"external backend not available: {backend_id}")
        from bacmap.agent.chat.external import build_external_backend

        return build_external_backend(ext, self._home)

    def validate_backend(self, backend_id: str | None, actor: ChatActor) -> None:
        """运行前置校验：后端对该操作者可用，否则 KeyError/RuntimeError。"""
        self._resolve_backend(
            backend_id or self._config.default_backend,
            actor,
        )

    # ---- 运行与持久化 -------------------------------------------------------------

    async def stream_run(
        self,
        session_id: str,
        message: str,
        actor: ChatActor,
        *,
        backend_id: str | None = None,
        page_context: PageContext | None = None,
        thread_id: str | None = None,
        run_id: str | None = None,
        attachments: list[ChatAttachment] | None = None,
    ) -> AsyncIterator[AgUiEvent]:
        text = message.strip()
        if not text:
            raise ValueError("message must not be empty")
        if len(text) > MAX_MESSAGE_CHARS:
            raise ValueError(f"message too long (>{MAX_MESSAGE_CHARS} chars)")

        with ChatStore(self._db) as store:
            session = store.get_session(session_id, actor.user_id)
            if session is None:
                raise KeyError(session_id)
            resolved_backend_id = (
                backend_id or session.backend_id or self._config.default_backend
            )
            backend = self._resolve_backend(resolved_backend_id, actor)
            history = store.list_recent_messages(
                session_id,
                actor.user_id,
                limit=self._config.builtin.max_history_messages,
            )
            store.append_message(session_id, actor.user_id, role="user", content=text)

        ctx = ChatRunContext(
            session_id=session_id,
            thread_id=thread_id or session_id,
            run_id=run_id or new_id("run_"),
            message=text,
            history=history,
            actor=actor,
            page_context=page_context,
            attachments=attachments or [],
            backend_id=resolved_backend_id,
        )
        collector = _RunCollector(
            self._db,
            session_id,
            actor.user_id,
            engine=self._engine,
            actor=actor,
        )
        stream = backend.run_stream(ctx)
        cancelled = False
        try:
            async for event in stream:
                collector.collect(event)
                yield event
        except (asyncio.CancelledError, GeneratorExit):
            cancelled = True
            raise
        finally:
            try:
                await _aclose_stream(stream)
            finally:
                collector.persist(resolved_backend_id, cancelled=cancelled)


class _RunCollector:
    """累积一次运行的 assistant 产出（文本/思考/工具调用/卡片）并落库。"""

    def __init__(
        self,
        db: Path,
        session_id: str,
        owner_user_id: str,
        *,
        engine: Any = None,
        actor: ChatActor | None = None,
    ) -> None:
        self._db = db
        self._session_id = session_id
        self._owner = owner_user_id
        self._engine = engine
        self._actor = actor
        self._content: list[str] = []
        self._thinking: list[str] = []
        self._tool_calls: dict[str, dict[str, Any]] = {}
        self._tool_order: list[str] = []
        self._cards: list[dict[str, Any]] = []
        self._linked: set[str] = set()
        self._errors: list[str] = []
        self._finished = False

    def collect(self, event: AgUiEvent) -> None:
        if isinstance(event, TextMessageContentEvent):
            self._content.append(event.delta)
        elif isinstance(event, ThinkingTextMessageContentEvent):
            self._thinking.append(event.delta)
        elif isinstance(event, ToolCallStartEvent):
            self._tool_calls[event.tool_call_id] = {
                "id": event.tool_call_id,
                "name": event.tool_call_name,
                "args": "",
                "result": "",
            }
            self._tool_order.append(event.tool_call_id)
        elif isinstance(event, ToolCallArgsEvent):
            entry = self._tool_calls.get(event.tool_call_id)
            if entry is not None:
                entry["args"] += event.delta
        elif isinstance(event, ToolCallResultEvent):
            entry = self._tool_calls.get(event.tool_call_id)
            if entry is not None:
                entry["result"] = event.content[:4000]
        elif isinstance(event, RunErrorEvent):
            self._errors.append(event.message)
        elif isinstance(event, RunFinishedEvent):
            self._finished = True
        elif isinstance(event, CustomEvent) and event.name in _CARD_EVENTS:
            self._collect_card(event)

    def _task_visible(self, task_id: str) -> bool:
        if self._engine is None or self._actor is None:
            return False
        try:
            task = self._engine.get_task(task_id)
        except KeyError:
            return False
        if self._actor.can_read_all:
            return True
        return str(task.get("submitted_by", "")) == self._actor.username

    def _plan_visible(self, *, plan_id: str, version: int, plan_hash: str) -> bool:
        if self._engine is None or self._actor is None:
            return False
        db = getattr(self._engine, "db", None)
        if not db:
            return False
        from bacmap.application.errors import ApplicationError
        from bacmap.application.plans import PlanService

        try:
            rec = PlanService(self._engine, Path(str(db))).get(plan_id, version)
        except (ApplicationError, sqlite3.Error, ValueError):
            return False
        if rec.plan_hash != plan_hash:
            return False
        return bool(self._actor.can_read_all or rec.created_by == self._actor.username)

    def _collect_card(self, event: CustomEvent) -> None:
        raw_value = event.value if isinstance(event.value, dict) else {"value": event.value}
        if event.name == "bacmap.plan_card":
            can_confirm = bool(raw_value.get("can_confirm", False))
            value = validate_plan_card(raw_value, can_confirm=can_confirm)
            if value is None:
                return
            if not self._plan_visible(
                plan_id=value["plan_id"],
                version=int(value["version"]),
                plan_hash=value["plan_hash"],
            ):
                return
            visible_ids = [
                tid for tid in value.get("task_ids", []) if self._task_visible(tid)
            ]
            value["task_ids"] = visible_ids
        elif event.name == "bacmap.task_ref":
            value = validate_task_ref(raw_value)
            if value is None or not self._task_visible(value["task_id"]):
                return
        elif event.name == "bacmap.figure_ref":
            value = dict(raw_value)
        else:
            return
        card = {"kind": event.name, **value}
        self._cards.append(card)
        ids = value.get("task_ids") or []
        single = value.get("task_id")
        if isinstance(single, str) and single:
            ids = [*ids, single]
        for tid in ids:
            if isinstance(tid, str) and tid and tid not in self._linked:
                self._linked.add(tid)
                try:
                    with ChatStore(self._db) as store:
                        store.link_task(self._session_id, self._owner, tid)
                except KeyError:
                    logger.warning(
                        "chat: cannot link task %s to session %s (session missing)",
                        tid,
                        self._session_id,
                    )

    def persist(self, backend_id: str, *, cancelled: bool = False) -> None:
        content = "".join(self._content)
        thinking = "".join(self._thinking)
        calls = [self._tool_calls[k] for k in self._tool_order]
        annotations: list[str] = []
        if self._errors:
            annotations.extend(f"[运行错误] {message}" for message in self._errors)
        if cancelled:
            annotations.append("[已取消，输出可能不完整]")
        elif (
            not self._finished
            and not self._errors
            and (content or thinking or calls or self._cards)
        ):
            annotations.append("[输出不完整]")
        if annotations:
            marker = "\n\n".join(annotations)
            content = f"{content}\n\n{marker}" if content else marker
        if not (content or thinking or calls or self._cards):
            return
        try:
            with ChatStore(self._db) as store:
                store.append_message(
                    self._session_id,
                    self._owner,
                    role="assistant",
                    content=content,
                    thinking=thinking,
                    tool_calls=calls,
                    cards=self._cards,
                    backend_id=backend_id,
                )
        except Exception:
            logger.exception(
                "chat: failed to persist assistant message session=%s",
                self._session_id,
            )
            raise
