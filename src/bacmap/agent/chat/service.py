"""对话编排层：会话归属校验、后端解析、AG-UI 事件转发与持久化。

编排层本身不含任何 LLM/协议实现——后端经工厂注入（内置 pydantic-ai
后端在 ``bacmap.agent.llm.chat``，外部协议适配器在 P2 接入）。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError as PydanticValidationError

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
    sanitize_error_message,
)
from bacmap.agent.chat.config import WebChatConfig
from bacmap.agent.chat.external import (
    validate_data_card,
    validate_figure_ref,
    validate_plan_card_ref,
    validate_task_ref,
    validate_ui_action,
)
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
_TOOL_ARGS_PERSIST_LIMIT = 16_000
_CARD_EVENTS = (
    "bacmap.plan_card",
    "bacmap.task_ref",
    "bacmap.figure_ref",
    "bacmap.ui_action",
    "bacmap.data_card",
)
_STREAM_CLOSE_TIMEOUT = 2.0

ActiveRunKey = tuple[str, str] | tuple[str, str, str]

_ACTIVE_RUNS: dict[tuple[str, str], str] = {}
_ACTIVE_RUNS_LOCK = threading.Lock()

BuiltinFactory = Callable[[], ChatBackend]
ExternalFactory = Callable[[str], ChatBackend | None]


class ChatRunConflictError(RuntimeError):
    """同一会话已有运行（交互或自动解读）在进行。"""


def _run_key(home: Path, session_id: str) -> tuple[str, str]:
    try:
        home_key = str(home.resolve())
    except OSError:
        home_key = str(home)
    return home_key, session_id


def _claim_active_run(home: Path, session_id: str) -> tuple[str, str, str]:
    key = _run_key(home, session_id)
    token = uuid.uuid4().hex
    with _ACTIVE_RUNS_LOCK:
        if key in _ACTIVE_RUNS:
            raise ChatRunConflictError("a chat run is already active for this session")
        _ACTIVE_RUNS[key] = token
    return key[0], key[1], token


def _release_active_run(key: ActiveRunKey) -> None:
    pair = (key[0], key[1])
    token = key[2] if len(key) >= 3 else None
    with _ACTIVE_RUNS_LOCK:
        if token is None or _ACTIVE_RUNS.get(pair) == token:
            _ACTIVE_RUNS.pop(pair, None)


def summarize_llm_config_error(exc: Exception) -> str:
    """Return a concise, path-free summary of an LLM config failure."""
    if isinstance(exc, PydanticValidationError):
        errors = exc.errors()
        if errors:
            first = errors[0]
            loc = ".".join(str(part) for part in first.get("loc", ()) if str(part))
            msg = str(first.get("msg") or "").removeprefix("Value error, ").strip()
            raw = f"{loc}: {msg}" if loc and msg else (msg or loc)
            return sanitize_error_message(raw, fallback="config.toml [llm] 配置校验失败")
    return sanitize_error_message(str(exc), fallback=type(exc).__name__)


def _builtin_availability(home: Path, purpose: str) -> tuple[bool, str]:
    """内置后端可用性：purpose（或 interpretation 回退）能解析到启用端点。"""
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.config import config_path

    try:
        config = load_llm_config(config_path(home))
    except Exception as exc:  # 配置损坏不阻断 Web 启动，仅标记不可用
        logger.warning("chat builtin: llm config unreadable: %s", exc)
        return False, f"LLM 配置无效：{summarize_llm_config_error(exc)}"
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
        return False, sanitize_error_message(reason, fallback="LLM 端点凭据未就绪")
    return True, ""


async def _aclose_stream(stream: AsyncIterator[AgUiEvent]) -> None:
    """Close an async generator stream if the backend returned one."""
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        await aclose()


async def _bounded_aclose_stream(stream: AsyncIterator[AgUiEvent]) -> None:
    """Best-effort bounded cleanup; never mask persistence or original error."""
    try:
        await asyncio.wait_for(
            _aclose_stream(stream), timeout=_STREAM_CLOSE_TIMEOUT
        )
    except Exception as exc:
        logger.warning("chat: backend stream cleanup failed: %s", exc)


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
        check_builtin_availability: bool | None = None,
    ) -> None:
        self._home = Path(home)
        self._engine = engine
        self._config = chat_config
        self._builtin_factory = builtin_backend_factory
        self._external_factory = external_backend_factory
        self._check_builtin_availability = (
            (builtin_backend_factory is None)
            if check_builtin_availability is None
            else bool(check_builtin_availability)
        )
        self._db = self._home / "data" / "bacmap.sqlite"
        self._builtin_avail_cache: tuple[int | None, tuple[bool, str]] | None = None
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
                safe = sanitize_error_message(str(exc), fallback=type(exc).__name__)
                result = (
                    False,
                    f"外部后端构造失败: {type(exc).__name__}: {safe}"[:300],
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

    def _default_backend_id(self) -> str:
        configured = (self._config.default_backend or "").strip()
        mode = self._config.mode
        if configured == "builtin":
            if mode in ("builtin", "both"):
                return "builtin"
        elif configured and mode in ("external", "both"):
            ext = next(
                (item for item in self._config.external if item.id == configured),
                None,
            )
            if ext is not None and ext.enabled:
                return configured
        if mode in ("builtin", "both"):
            return "builtin"
        if mode in ("external", "both"):
            for item in self._config.external:
                if item.enabled:
                    return item.id
        return configured or "builtin"

    def _select_default_backend_id(self, permitted: list[BackendInfo]) -> str:
        base = self._default_backend_id()
        permitted_ids = [b.id for b in permitted]
        if base in permitted_ids:
            return base
        if "builtin" in permitted_ids:
            return "builtin"
        return permitted_ids[0] if permitted_ids else ""

    def default_backend_id(self, actor: ChatActor | None = None) -> str:
        if actor is None:
            return self._default_backend_id()
        return self._select_default_backend_id(self.available_backends(actor))

    def effective_backend_id(
        self,
        requested: str | None,
        session_backend_id: str = "",
        *,
        actor: ChatActor | None = None,
    ) -> str:
        chosen = (requested or "").strip() or (session_backend_id or "").strip()
        return chosen or self.default_backend_id(actor)

    def supports_attachments(self, backend_id: str) -> bool:
        return backend_id == "builtin"

    def is_session_active(self, session_id: str) -> bool:
        key = _run_key(self._home, session_id)
        with _ACTIVE_RUNS_LOCK:
            return key in _ACTIVE_RUNS

    def claim_active_run(self, session_id: str) -> tuple[str, str, str]:
        return _claim_active_run(self._home, session_id)

    def release_active_run(self, key: ActiveRunKey) -> None:
        _release_active_run(key)

    def _check_builtin_status(self) -> tuple[bool, str]:
        from bacmap.config import config_path

        cfg_file = config_path(self._home)
        try:
            mtime_ns: int | None = cfg_file.stat().st_mtime_ns
        except OSError:
            mtime_ns = None
        cached = self._builtin_avail_cache
        if cached is not None and cached[0] == mtime_ns and cached[1][0]:
            return cached[1]
        result = _builtin_availability(self._home, self._config.builtin.purpose)
        self._builtin_avail_cache = (mtime_ns, result)
        return result

    def available_backends(self, actor: ChatActor) -> list[BackendInfo]:
        out: list[BackendInfo] = []
        if self._config.mode in ("builtin", "both"):
            if self._check_builtin_availability:
                available, reason = self._check_builtin_status()
            else:
                available, reason = True, ""
            out.append(
                BackendInfo(
                    id="builtin",
                    name="bacmap 内置助手",
                    kind="builtin",
                    protocol="pydantic-ai",
                    available=available,
                    reason=reason,
                    supports_attachments=True,
                )
            )
        if self._config.mode in ("external", "both") and actor.role != "user":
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
                        supports_attachments=False,
                    )
                )
        return out

    def capabilities_payload(self, actor: ChatActor) -> dict[str, Any]:
        reason = self._config.degraded_reason or (
            "" if self._config.enabled else "chat is disabled (web.chat.mode = off)"
        )
        backends = self.available_backends(actor)
        return {
            "enabled": self._config.enabled,
            "available": bool(
                self._config.enabled and not self._config.degraded_reason
            ),
            "mode": self._config.mode,
            "default_backend": self._select_default_backend_id(backends),
            "backends": [b.model_dump(mode="json") for b in backends],
            "can_confirm_plans": actor.can_confirm_plans,
            "reason": reason,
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
            try:
                return self._builtin_factory()
            except RuntimeError:
                raise
            except (PydanticValidationError, ValueError, OSError) as exc:
                logger.warning("chat builtin: backend construction failed: %s", exc)
                raise RuntimeError(
                    f"LLM 配置无效：{summarize_llm_config_error(exc)}"
                ) from exc
        if self._config.mode not in ("external", "both"):
            raise KeyError(f"backend not available for this user: {backend_id}")
        ext = next((item for item in self._config.external if item.id == backend_id), None)
        if (
            ext is None
            or not ext.enabled
            or actor.role == "user"
            or not (actor.is_admin or actor.role in ext.allowed_roles)
        ):
            raise KeyError(f"backend not available for this user: {backend_id}")
        if self._external_factory is not None:
            try:
                backend = self._external_factory(backend_id)
            except Exception as exc:
                logger.exception("chat: external backend factory failed for %s", backend_id)
                safe = sanitize_error_message(str(exc), fallback=type(exc).__name__)
                raise RuntimeError(
                    f"external backend construction failed: {type(exc).__name__}: {safe}"
                ) from exc
            if backend is not None:
                return backend
            raise RuntimeError(f"external backend not available: {backend_id}")
        from bacmap.agent.chat.external import build_external_backend

        return build_external_backend(ext, self._home)

    def resolve_backend(self, backend_id: str | None, actor: ChatActor) -> ChatBackend:
        """解析并校验对操作者可用的后端实例，否则 KeyError/RuntimeError。"""
        return self._resolve_backend(
            backend_id or self.default_backend_id(actor),
            actor,
        )

    def validate_backend(self, backend_id: str | None, actor: ChatActor) -> None:
        """运行前置校验：后端对该操作者可用，否则 KeyError/RuntimeError。"""
        self.resolve_backend(backend_id, actor)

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
        client_context: list[dict[str, str]] | None = None,
        client_state: dict[str, Any] | None = None,
        client_tools: list[dict[str, Any]] | None = None,
        _claimed_key: ActiveRunKey | None = None,
        _resolved_backend: tuple[str, ChatBackend] | None = None,
    ) -> AsyncIterator[AgUiEvent]:
        text = message.strip()
        if not text:
            if _claimed_key is not None:
                _release_active_run(_claimed_key)
            raise ValueError("message must not be empty")
        if len(text) > MAX_MESSAGE_CHARS:
            if _claimed_key is not None:
                _release_active_run(_claimed_key)
            raise ValueError(f"message too long (>{MAX_MESSAGE_CHARS} chars)")

        active_key = (
            _claimed_key
            if _claimed_key is not None
            else _claim_active_run(self._home, session_id)
        )
        try:
            def _prepare_run() -> tuple[str, str, ChatBackend, list[Any]]:
                with ChatStore(self._db) as store:
                    session = store.get_session(session_id, actor.user_id)
                    if session is None:
                        raise KeyError(session_id)
                    previous_backend = (session.backend_id or "").strip()
                    resolved_id = self.effective_backend_id(
                        backend_id, session.backend_id, actor=actor
                    )
                    if (
                        _resolved_backend is not None
                        and _resolved_backend[0] == resolved_id
                    ):
                        resolved_backend = _resolved_backend[1]
                    else:
                        resolved_backend = self._resolve_backend(resolved_id, actor)
                    if attachments and not self.supports_attachments(resolved_id):
                        raise ValueError("chat backend does not support attachments")
                    recent_history = store.list_recent_messages(
                        session_id,
                        actor.user_id,
                        limit=self._config.builtin.max_history_messages,
                    )
                    store.append_message(
                        session_id,
                        actor.user_id,
                        role="user",
                        content=text,
                        backend_id=resolved_id,
                    )
                    if session.backend_id != resolved_id:
                        store.update_session(
                            session_id, actor.user_id, backend_id=resolved_id
                        )
                    return previous_backend, resolved_id, resolved_backend, recent_history

            (
                previous_backend_id,
                resolved_backend_id,
                backend,
                history,
            ) = await asyncio.to_thread(_prepare_run)
            if (
                previous_backend_id
                and previous_backend_id != "builtin"
                and previous_backend_id != resolved_backend_id
            ):
                from bacmap.agent.chat.external import aclose_external_session

                try:
                    await aclose_external_session(session_id)
                except Exception:
                    logger.debug(
                        "chat: external session cleanup on backend switch failed",
                        exc_info=True,
                    )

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
                client_context=client_context or [],
                client_state=client_state or {},
                client_tools=client_tools or [],
            )
            collector = _RunCollector(
                self._db,
                session_id,
                actor.user_id,
                engine=self._engine,
                actor=actor,
                home=self._home,
            )
            stream = backend.run_stream(ctx)
            cancelled = False
            try:
                async for event in stream:
                    projected = await collector.acollect(event)
                    if projected is not None:
                        yield projected
            except (asyncio.CancelledError, GeneratorExit):
                cancelled = True
                raise
            finally:
                try:
                    await asyncio.to_thread(
                        collector.persist,
                        resolved_backend_id,
                        cancelled=cancelled,
                    )
                finally:
                    await _bounded_aclose_stream(stream)
        finally:
            _release_active_run(active_key)


class _RunCollector:
    """累积一次运行的 assistant 产出（文本/思考/工具调用/卡片）并落库。

    CustomEvent 卡片是唯一净化入口：校验/按权威记录重建后才同时进入 SSE
    与持久化；非法或未知事件直接丢弃。
    """

    def __init__(
        self,
        db: Path,
        session_id: str,
        owner_user_id: str,
        *,
        engine: Any = None,
        actor: ChatActor | None = None,
        home: Path | None = None,
    ) -> None:
        self._db = db
        self._session_id = session_id
        self._owner = owner_user_id
        self._engine = engine
        self._actor = actor
        if home is None:
            db_path = Path(db)
            home = db_path.parent.parent if db_path.parent.name == "data" else db_path.parent
        self._home = Path(home)
        self._content: list[str] = []
        self._thinking: list[str] = []
        self._tool_calls: dict[str, dict[str, Any]] = {}
        self._tool_args: dict[str, list[str]] = {}
        self._tool_args_len: dict[str, int] = {}
        self._tool_order: list[str] = []
        self._cards: list[dict[str, Any]] = []
        self._linked: set[str] = set()
        self._errors: list[str] = []
        self._finished = False

    def _collect_tool_event(self, event: AgUiEvent) -> None:
        if isinstance(event, ToolCallStartEvent):
            tid = event.tool_call_id
            if tid not in self._tool_calls:
                self._tool_calls[tid] = {
                    "id": tid,
                    "name": event.tool_call_name,
                    "args": "",
                    "result": "",
                }
                self._tool_args[tid] = []
                self._tool_args_len[tid] = 0
                self._tool_order.append(tid)
            elif (
                event.tool_call_name
                and self._tool_calls[tid]["name"] in ("", "tool")
            ):
                self._tool_calls[tid]["name"] = event.tool_call_name
        elif isinstance(event, ToolCallArgsEvent):
            tid = event.tool_call_id
            if tid in self._tool_calls and event.delta:
                cur_len = self._tool_args_len.get(tid, 0)
                remaining = _TOOL_ARGS_PERSIST_LIMIT - cur_len
                if remaining > 0:
                    piece = event.delta[:remaining]
                    self._tool_args[tid].append(piece)
                    self._tool_args_len[tid] = cur_len + len(piece)
        elif isinstance(event, ToolCallResultEvent):
            entry = self._tool_calls.get(event.tool_call_id)
            if entry is not None:
                entry["result"] = event.content[:4000]

    def collect(self, event: AgUiEvent) -> AgUiEvent | None:
        if isinstance(event, CustomEvent):
            if event.name in _CARD_EVENTS:
                projected = self._project_card(event)
                if projected is None:
                    return None
                card, sse_value = projected
                self._cards.append(card)
                self._link_tasks(card)
                return CustomEvent(name=event.name, value=sse_value)
            if event.name == "bacmap.queue_status":
                raw = event.value if isinstance(event.value, dict) else {}
                queued = raw.get("queued")
                endpoint = raw.get("endpoint", "")
                if not isinstance(queued, bool) or not isinstance(endpoint, str):
                    return None
                return CustomEvent(
                    name=event.name,
                    value={"queued": queued, "endpoint": endpoint[:128]},
                )
            return None
        if isinstance(event, TextMessageContentEvent):
            self._content.append(event.delta)
        elif isinstance(event, ThinkingTextMessageContentEvent):
            self._thinking.append(event.delta)
        elif isinstance(
            event, (ToolCallStartEvent, ToolCallArgsEvent, ToolCallResultEvent)
        ):
            self._collect_tool_event(event)
        elif isinstance(event, RunErrorEvent):
            self._errors.append(event.message)
        elif isinstance(event, RunFinishedEvent):
            self._finished = True
        return event

    async def acollect(self, event: AgUiEvent) -> AgUiEvent | None:
        """Async wrapper offloading card DBOS/SQLite projection off the event loop."""
        if isinstance(event, CustomEvent) and event.name in _CARD_EVENTS:
            return await asyncio.to_thread(self.collect, event)
        return self.collect(event)

    def _task_visible(self, task_id: str) -> bool:
        if self._engine is None or self._actor is None:
            return False
        try:
            task = self._engine.get_task(task_id)
        except Exception:
            logger.debug("chat: task visibility check failed for %s", task_id, exc_info=True)
            return False
        if self._actor.can_read_all:
            return True
        return str(task.get("submitted_by", "")) == self._actor.username

    def _authoritative_plan(
        self, *, plan_id: str, version: int, plan_hash: str
    ) -> Any | None:
        if self._engine is None or self._actor is None:
            return None
        db = getattr(self._engine, "db", None)
        if not db:
            return None
        from bacmap.application.errors import ApplicationError
        from bacmap.application.plans import PlanService

        try:
            rec = PlanService(self._engine, Path(str(db))).get(plan_id, version)
        except (
            ApplicationError,
            sqlite3.Error,
            ValueError,
            KeyError,
            OSError,
            PydanticValidationError,
        ):
            return None
        if rec.plan_hash != plan_hash:
            return None
        if not (
            self._actor.can_read_all or rec.created_by == self._actor.username
        ):
            return None
        return rec

    def _plan_card(self, raw_value: dict[str, Any]) -> dict[str, Any] | None:
        ref = validate_plan_card_ref(raw_value)
        if ref is None:
            return None
        rec = self._authoritative_plan(
            plan_id=ref["plan_id"],
            version=ref["version"],
            plan_hash=ref["plan_hash"],
        )
        if rec is None or self._actor is None:
            return None
        can_confirm = bool(
            self._actor.can_confirm_plans
            and str(getattr(rec.state, "value", rec.state))
            == "awaiting_confirmation"
        )
        return {
            "kind": "bacmap.plan_card",
            "plan_id": rec.plan_id,
            "version": rec.version,
            "state": str(getattr(rec.state, "value", rec.state)),
            "plan_hash": rec.plan_hash,
            "short_hash": rec.plan_hash[:12],
            "rationale": rec.rationale,
            "tasks": [task.model_dump(mode="json") for task in rec.tasks],
            "task_ids": list(rec.task_ids),
            "inputs": dict(rec.inputs),
            "created_by": rec.created_by,
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
            "confirmed_by": rec.confirmed_by,
            "confirmed_at": rec.confirmed_at,
            "message": rec.message,
            "can_confirm": can_confirm,
        }

    def _run_visible(self, run_id: str) -> bool:
        if self._engine is None or self._actor is None:
            return False
        from bacmap.store.runs import read_run

        runs_db = self._home / "runs.sqlite"
        try:
            run = read_run(run_id, runs_db)
        except Exception:
            logger.debug("chat: run lookup failed for %s", run_id, exc_info=True)
            return False
        if run is None or not run.task_id:
            return False
        if self._actor.can_read_all:
            return True
        try:
            task = self._engine.get_task(run.task_id)
        except Exception:
            logger.debug("chat: task lookup for run %s failed", run_id, exc_info=True)
            return False
        return str(task.get("submitted_by", "")) == self._actor.username

    def _chat_figure_exists(self, figure_id: str) -> bool:
        from bacmap.agent.chat.attachments import ChatAttachmentStore

        store = ChatAttachmentStore(self._home)
        for kind in ("png", "pdf"):
            try:
                if store.figure_path(self._session_id, figure_id, kind) is not None:
                    return True
            except Exception:
                logger.debug(
                    "chat: figure lookup failed session=%s figure=%s",
                    self._session_id,
                    figure_id,
                    exc_info=True,
                )
                return False
        return False

    def _figure_card(self, raw_value: dict[str, Any]) -> dict[str, Any] | None:
        value = validate_figure_ref(raw_value)
        if value is None:
            return None
        run_id = str(value.get("run_id") or "")
        storage = value["storage"]
        if storage == "run":
            if not run_id or not self._run_visible(run_id):
                return None
        else:
            if run_id and not self._run_visible(run_id):
                return None
            if not self._chat_figure_exists(value["figure_id"]):
                return None
        return {"kind": "bacmap.figure_ref", **value}

    def _project_card(
        self, event: CustomEvent
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        raw_value = event.value if isinstance(event.value, dict) else {}
        if event.name == "bacmap.plan_card":
            card = self._plan_card(raw_value)
            if card is None:
                return None
            return card, {k: v for k, v in card.items() if k != "kind"}
        if event.name == "bacmap.task_ref":
            value = validate_task_ref(raw_value)
            if value is None or not self._task_visible(value["task_id"]):
                return None
            return {"kind": "bacmap.task_ref", **value}, value
        if event.name == "bacmap.figure_ref":
            card = self._figure_card(raw_value)
            if card is None:
                return None
            return card, {k: v for k, v in card.items() if k != "kind"}
        if event.name == "bacmap.ui_action":
            can_read_all = self._actor.can_read_all if self._actor is not None else False
            value = validate_ui_action(raw_value, can_read_all=can_read_all)
            if value is None:
                return None
            return {"type": "bacmap.ui_action", "kind": "bacmap.ui_action", **value}, value
        if event.name == "bacmap.data_card":
            can_read_all = self._actor.can_read_all if self._actor is not None else False
            value = validate_data_card(raw_value, can_read_all=can_read_all)
            if value is None:
                return None
            persisted: dict[str, Any] = {"type": "bacmap.data_card", **value}
            return persisted, value
        return None

    def _link_tasks(self, card: dict[str, Any]) -> None:
        ids = card.get("task_ids") or []
        single = card.get("task_id")
        if isinstance(single, str) and single:
            ids = [*ids, single]
        if card.get("kind") == "bacmap.plan_card":
            ids = [tid for tid in ids if isinstance(tid, str) and self._task_visible(tid)]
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
        calls = [
            {**self._tool_calls[k], "args": "".join(self._tool_args.get(k, ()))}
            for k in self._tool_order
        ]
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
