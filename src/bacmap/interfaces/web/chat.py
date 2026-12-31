"""Web 控制台对话 API（/api/v1/chat/*，v1.10.x P1）。

- 会话/消息持久化在 ``store.chat``（严格 owner 隔离，跨用户一律 404）；
- 运行入口 ``POST /chat/sessions/{id}/run`` 以 SSE（AG-UI 事件）流式返回；
  同步路由纪律的例外：本路由为 async（SSE 流式本质），DBOS 同步面只在
  后端工具的 worker 线程内触达；
- 写操作一律过 CSRF；鉴权按 ``Permission.DATA_READ``（USER 可对话，但工具
  面/计划类型在后端按角色收敛）。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import anyio
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask
from starlette.types import Receive, Scope, Send

from bacmap.agent.chat.agui import encode_sse, sanitize_error_message
from bacmap.agent.chat.attachments import ChatAttachmentError, ChatAttachmentStore
from bacmap.agent.chat.config import load_chat_config
from bacmap.agent.chat.isolation import cleanup_external_workspace
from bacmap.agent.chat.service import (
    MAX_MESSAGE_CHARS,
    ChatOrchestrator,
    ChatRunConflictError,
    summarize_llm_config_error,
)
from bacmap.agent.chat.types import ChatActor, PageContext
from bacmap.interfaces.web.auth import principal_of, require_csrf
from bacmap.interfaces.web.rbac import (
    Permission,
    has_permission,
    require_permission,
)
from bacmap.store.chat import ChatStore
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

logger = logging.getLogger(__name__)

_SSE_KEEPALIVE_SECONDS = 15.0
_CONTROL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return _CONTROL_WS_RE.sub(" ", value).strip()[:limit]


def _sanitize_client_context(raw: list[dict[str, str]] | None) -> list[dict[str, str]]:
    if not raw:
        return []
    out: list[dict[str, str]] = []
    for item in raw[:20]:
        if not isinstance(item, dict):
            continue
        desc = _clean_text(item.get("description"), 200)
        val = _clean_text(item.get("value"), 1000)
        if desc or val:
            out.append({"description": desc, "value": val})
    return out


def _sanitize_client_tools(raw: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:20]:
        if not isinstance(item, dict):
            continue
        name = _clean_text(item.get("name"), 100)
        if not name:
            continue
        entry: dict[str, Any] = {"name": name}
        desc = _clean_text(item.get("description"), 300)
        if desc:
            entry["description"] = desc
        params = item.get("parameters")
        if isinstance(params, dict):
            try:
                if (
                    len(json.dumps(params, ensure_ascii=False, allow_nan=False))
                    <= 4000
                ):
                    entry["parameters"] = params
            except (TypeError, ValueError):
                pass
        out.append(entry)
    return out


def _sanitize_client_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw:
        return {}
    trimmed = dict(list(raw.items())[:50])
    try:
        if (
            len(
                json.dumps(
                    trimmed, ensure_ascii=False, allow_nan=False, default=str
                )
            )
            > 8000
        ):
            return {}
    except (TypeError, ValueError):
        return {}
    return trimmed


def _require_csrf(request: Request) -> None:
    require_csrf(request)


def _chat_actor(request: Request) -> ChatActor:
    principal = principal_of(request)
    if principal is not None:
        return ChatActor(
            user_id=principal.user_id,
            username=principal.username,
            role=principal.role.value,
            can_read_all=has_permission(principal, Permission.DATA_READ_ALL),
            can_confirm_plans=has_permission(principal, Permission.PLAN_CONFIRM),
            is_admin=principal.is_admin,
            internal_role="",
        )
    return ChatActor(
        user_id="local",
        username="web",
        role="admin",
        can_read_all=True,
        can_confirm_plans=True,
        is_admin=True,
        internal_role="",
    )


def _orchestrator(request: Request, engine: DbosTaskEngine) -> ChatOrchestrator:
    override = getattr(request.app.state, "chat_orchestrator", None)
    if override is not None:
        return override
    config = getattr(request.app.state, "chat_config", None)
    if config is None:
        from bacmap.config import config_path as _active_config_path

        config = load_chat_config(_active_config_path(engine.home))
    web_auth = getattr(request.app.state, "web_auth", None)
    web_auth_enabled = (
        bool(getattr(web_auth, "enabled", False)) if web_auth is not None else None
    )
    cache_key = (id(engine), id(config))
    cached = getattr(request.app.state, "_chat_orchestrator_cache", None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == cache_key:
        return cached[1]
    orch = ChatOrchestrator(
        Path(engine.home),
        engine,
        config,
        builtin_backend_factory=lambda: _builtin_backend(
            engine, config, web_auth_enabled=web_auth_enabled
        ),
        check_builtin_availability=True,
    )
    request.app.state._chat_orchestrator_cache = (cache_key, orch)
    return orch


def _builtin_backend(
    engine: DbosTaskEngine,
    config: Any,
    *,
    web_auth_enabled: bool | None = None,
) -> Any:
    from bacmap.agent.llm.chat import BuiltinChatBackend
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.config import config_path as _active_config_path

    try:
        llm_config = load_llm_config(_active_config_path(engine.home))
    except (ValueError, KeyError, OSError) as exc:
        logger.warning("chat builtin: llm config unreadable: %s", exc)
        raise RuntimeError(
            f"LLM 配置无效：{summarize_llm_config_error(exc)}"
        ) from exc
    return BuiltinChatBackend(
        Path(engine.home),
        engine,
        llm_config,
        config.builtin,
        web_auth_enabled=web_auth_enabled,
    )


def chat_capabilities_for_request(request: Request, engine: DbosTaskEngine) -> dict[str, Any]:
    orch = _orchestrator(request, engine)
    return orch.capabilities_payload(_chat_actor(request))


class SessionCreateBody(BaseModel):
    title: str = Field(default="", max_length=200)
    backend_id: str | None = Field(default=None, max_length=64)


class SessionPatchBody(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    backend_id: str | None = Field(default=None, max_length=64)


class RunBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    message: str = ""
    backend_id: str | None = None
    page_context: PageContext | None = None
    thread_id: str | None = Field(default=None, alias="threadId")
    run_id: str | None = Field(default=None, alias="runId")
    # AG-UI RunAgentInput 兼容形状：messages 末条 user 消息作为输入。
    messages: list[dict[str, Any]] | None = None
    context: list[dict[str, str]] | None = None
    state: dict[str, Any] | None = None
    tools: list[dict[str, Any]] | None = None
    attachment_ids: list[str] = Field(default_factory=list, max_length=20)

    def effective_message(self) -> str:
        if self.message.strip():
            return self.message
        for item in reversed(self.messages or []):
            if item.get("role") == "user":
                content = item.get("content")
                if isinstance(content, str) and content.strip():
                    return content
                if isinstance(content, list):
                    text = "".join(
                        str(p.get("text", ""))
                        for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    )
                    if text.strip():
                        return text
        return ""


def _store(engine: DbosTaskEngine) -> ChatStore:
    return ChatStore(Path(engine.home) / "data" / "bacmap.sqlite")


def build_chat_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    _session_read_routes(router, engine)
    _session_write_routes(router, engine)
    _attachment_routes(router, engine)
    _run_route(router, engine)
    _figure_routes(router, engine)


def _session_read_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    @router.get("/chat/config")
    def chat_config_endpoint(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        orch = _orchestrator(request, engine)
        return orch.capabilities_payload(_chat_actor(request))

    @router.get("/chat/sessions")
    def chat_sessions(request: Request, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        eff_limit = max(1, min(int(limit), 200))
        eff_offset = max(0, min(int(offset), (1 << 63) - 1))
        with _store(engine) as store:
            items = store.list_sessions(actor.user_id, limit=eff_limit, offset=eff_offset)
        return {"items": [s.model_dump(mode="json") for s in items]}

    @router.get("/chat/sessions/{session_id}")
    def chat_get_session(session_id: str, request: Request) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        with _store(engine) as store:
            session = store.get_session(session_id, actor.user_id)
            if session is None:
                raise HTTPException(404, "chat session not found")
            messages = store.list_messages(session_id, actor.user_id)
        return {
            "session": session.model_dump(mode="json"),
            "messages": [m.model_dump(mode="json") for m in messages],
        }


def _resolve_backend_or_http(
    orch: ChatOrchestrator, backend_id: str, actor: ChatActor
) -> Any | None:
    try:
        resolve_fn = getattr(orch, "resolve_backend", None)
        if callable(resolve_fn):
            return resolve_fn(backend_id, actor)
        orch.validate_backend(backend_id, actor)
        return None
    except KeyError:
        raise HTTPException(
            404, "chat backend not available for this user"
        ) from None
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(
            400,
            sanitize_error_message(str(exc), fallback="聊天后端配置无效"),
        ) from None


def _validate_backend_or_http(
    orch: ChatOrchestrator, backend_id: str, actor: ChatActor
) -> None:
    _resolve_backend_or_http(orch, backend_id, actor)


def _session_write_routes(router: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901
    @router.post("/chat/sessions")
    def chat_create_session(request: Request, body: SessionCreateBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        orch = _orchestrator(request, engine)
        backend_id = orch.effective_backend_id(body.backend_id, "", actor=actor)
        if orch.capabilities_payload(actor)["enabled"]:
            _validate_backend_or_http(orch, backend_id, actor)
        with _store(engine) as store:
            session = store.create_session(
                actor.user_id, title=body.title, backend_id=backend_id
            )
        return session.model_dump(mode="json")

    @router.patch("/chat/sessions/{session_id}")
    async def chat_patch_session(
        session_id: str, request: Request, body: SessionPatchBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        orch = await asyncio.to_thread(_orchestrator, request, engine)
        target_backend = (body.backend_id or "").strip() or None
        if target_backend is not None:
            await asyncio.to_thread(
                _validate_backend_or_http, orch, target_backend, actor
            )

        def _get_before() -> Any:
            with _store(engine) as store:
                return store.get_session(session_id, actor.user_id)

        before = await asyncio.to_thread(_get_before)
        if before is None:
            raise HTTPException(404, "chat session not found")
        changed_backend = (
            target_backend is not None and target_backend != before.backend_id
        )
        claimed_key = None
        if changed_backend:
            try:
                claimed_key = orch.claim_active_run(session_id)
            except ChatRunConflictError as exc:
                raise HTTPException(
                    409, "会话仍有运行中的对话请求，无法切换后端，请先取消或等待完成"
                ) from exc
        try:
            def _do_update() -> Any:
                with _store(engine) as store:
                    return store.update_session(
                        session_id,
                        actor.user_id,
                        title=body.title,
                        backend_id=target_backend,
                    )

            session = await asyncio.to_thread(_do_update)
            if session is None:
                raise HTTPException(404, "chat session not found")
            if changed_backend:
                from bacmap.agent.chat.external import aclose_external_session

                try:
                    await aclose_external_session(session_id)
                except Exception:
                    logger.debug("chat: backend switch cleanup failed", exc_info=True)
            return session.model_dump(mode="json")
        finally:
            if claimed_key is not None:
                orch.release_active_run(claimed_key)

    @router.delete("/chat/sessions/{session_id}")
    async def chat_delete_session(session_id: str, request: Request) -> dict[str, Any]:
        # 必须 async：外部后端子进程绑定主事件循环，同步 def 会落到线程池，
        # 跨循环无法正确收割 transport（kill+wait 失效，半开传输层泄漏）。
        _require_csrf(request)
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        orch = await asyncio.to_thread(_orchestrator, request, engine)

        # 先校验会话归属（防跨用户存在性探测与跨用户强杀外部子进程）。
        def _is_owned() -> bool:
            with _store(engine) as store:
                return store.get_session(session_id, actor.user_id) is not None

        if not await asyncio.to_thread(_is_owned):
            raise HTTPException(404, "chat session not found")
        try:
            claimed_key = orch.claim_active_run(session_id)
        except ChatRunConflictError as exc:
            raise HTTPException(
                409, "会话仍有运行中的对话请求，请先取消或等待完成"
            ) from exc
        try:
            try:
                from bacmap.agent.chat.external import aclose_external_session

                await aclose_external_session(session_id)
            except Exception:  # 子进程清理失败不影响删除
                logger.debug("chat: external session cleanup failed", exc_info=True)

            def _delete_rows() -> bool:
                with _store(engine) as store:
                    deleted_row = store.delete_session(session_id, actor.user_id)
                if deleted_row:
                    try:
                        ChatAttachmentStore(engine.home).delete_session(session_id)
                    except Exception:
                        logger.debug("chat: attachment cleanup failed", exc_info=True)
                    try:
                        cleanup_external_workspace(Path(engine.home), session_id)
                    except Exception:
                        logger.debug("chat: workspace cleanup failed", exc_info=True)
                return deleted_row

            deleted = await asyncio.to_thread(_delete_rows)
            if not deleted:
                raise HTTPException(404, "chat session not found")
            return {"deleted": True, "session_id": session_id}
        finally:
            orch.release_active_run(claimed_key)


async def _pump_sse_events(
    stream: Any,
    queue: asyncio.Queue[Any],
    sentinel: object,
) -> None:
    """Drain upstream AG-UI events into queue without evicting unread frames."""
    sentinel_sent = False
    try:
        async for event in stream:
            await queue.put(event)
        await queue.put(sentinel)
        sentinel_sent = True
    except Exception as exc:  # SSE 已开始，错误只能进流（脱敏不透出路径）
        from bacmap.agent.chat.agui import RunErrorEvent

        logger.warning("chat run failed: %s", exc, exc_info=True)
        await queue.put(
            RunErrorEvent(message=f"对话运行异常（{type(exc).__name__}）")
        )
        await queue.put(sentinel)
        sentinel_sent = True
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            with contextlib.suppress(Exception):
                await aclose()
        if not sentinel_sent:
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(sentinel)


def _make_sse_stream(
    stream: Any,
    *,
    release_cb: Callable[[], None],
) -> tuple[AsyncIterator[str], Callable[[], Awaitable[None]]]:
    """Build an SSE async generator paired with an idempotent shielded finalizer.

    The upstream async generator is consumed inside a single dedicated task so
    anyio cancel scopes and pydantic-ai ContextVars always enter and exit in
    the exact same Task/Context while keepalive timeouts safely wait on a queue.
    """
    sentinel = object()
    queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=256)
    producer: asyncio.Task[None] | None = None
    finalize_task: asyncio.Task[None] | None = None

    async def _do_finalize() -> None:
        try:
            if producer is not None:
                if not producer.done():
                    producer.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await producer
            else:
                aclose = getattr(stream, "aclose", None)
                if callable(aclose):
                    with contextlib.suppress(Exception):
                        await aclose()
        finally:
            release_cb()

    async def _finalize() -> None:
        nonlocal finalize_task
        with anyio.CancelScope(shield=True):
            if finalize_task is None:
                finalize_task = asyncio.create_task(_do_finalize())
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(finalize_task)

    async def _generate() -> AsyncIterator[str]:
        nonlocal producer
        producer = asyncio.create_task(_pump_sse_events(stream, queue, sentinel))
        try:
            while True:
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=_SSE_KEEPALIVE_SECONDS
                    )
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is sentinel:
                    break
                yield encode_sse(item)
        finally:
            await _finalize()

    return _generate(), _finalize


class _FinalizingStreamingResponse(StreamingResponse):
    """StreamingResponse that guarantees SSE finalization even on send() errors.

    Starlette's ``StreamingResponse.__call__`` skips ``background`` and leaves
    ``body_iterator`` open when ``send()`` raises ``OSError`` (ASGI 2.3 broken
    pipe) or ``ClientDisconnect`` (ASGI 2.4+). Closing the iterator and
    awaiting the shielded finalizer in ``finally`` ensures the producer task is
    cancelled, partial output is persisted, and ``_ACTIVE_RUNS`` is released.
    """

    def __init__(
        self,
        content: AsyncIterator[str],
        *,
        finalize: Callable[[], Awaitable[None]],
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        background: BackgroundTask | None = None,
    ) -> None:
        super().__init__(
            content,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
            background=background,
        )
        self._finalize = finalize

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                with (
                    anyio.CancelScope(shield=True),
                    contextlib.suppress(asyncio.CancelledError, Exception),
                ):
                    await aclose()
            await self._finalize()


def _sse_with_keepalive(
    stream: Any,
    *,
    release_cb: Any,
) -> AsyncIterator[str]:
    """Forward AG-UI events as SSE frames with periodic keepalive comments."""
    sse_stream, _finalize = _make_sse_stream(stream, release_cb=release_cb)
    return sse_stream


def _claim_session_run(
    orch: ChatOrchestrator, session_id: str
) -> tuple[str, str] | tuple[str, str, str] | None:
    if hasattr(orch, "claim_active_run"):
        try:
            return orch.claim_active_run(session_id)
        except ChatRunConflictError:
            raise HTTPException(409, "该会话已有运行中的对话请求") from None
    if orch.is_session_active(session_id):
        raise HTTPException(409, "该会话已有运行中的对话请求")
    return None


def _build_stream_kwargs(
    orch: ChatOrchestrator,
    body: RunBody,
    attachments: list[Any],
    claimed_key: tuple[str, str] | tuple[str, str, str] | None,
    *,
    resolved_backend: tuple[str, Any] | None = None,
) -> dict[str, Any]:
    stream_kwargs: dict[str, Any] = {
        "backend_id": body.backend_id,
        "page_context": body.page_context,
        "thread_id": body.thread_id,
        "run_id": body.run_id,
        "attachments": attachments,
    }
    sig_params = inspect.signature(orch.stream_run).parameters
    if "client_context" in sig_params and body.context:
        stream_kwargs["client_context"] = _sanitize_client_context(body.context)
    if "client_state" in sig_params and body.state:
        stream_kwargs["client_state"] = _sanitize_client_state(body.state)
    if "client_tools" in sig_params and body.tools:
        stream_kwargs["client_tools"] = _sanitize_client_tools(body.tools)
    if claimed_key is not None and "_claimed_key" in sig_params:
        stream_kwargs["_claimed_key"] = claimed_key
    if resolved_backend is not None and "_resolved_backend" in sig_params:
        stream_kwargs["_resolved_backend"] = resolved_backend
    return stream_kwargs


def _load_session_with_attachments(
    engine: DbosTaskEngine,
    session_id: str,
    user_id: str,
    attachment_ids: list[str],
) -> tuple[Any, list[Any]]:
    with _store(engine) as store:
        sess = store.get_session(session_id, user_id)
    if sess is None:
        return None, []
    attachment_store = ChatAttachmentStore(engine.home)
    loaded: list[Any] = []
    for attachment_id in dict.fromkeys(attachment_ids):
        attachment = attachment_store.get(session_id, attachment_id)
        if attachment is None:
            raise HTTPException(404, "chat attachment not found")
        loaded.append(attachment)
    return sess, loaded


def _run_route(router: APIRouter, engine: DbosTaskEngine) -> None:
    @router.post("/chat/sessions/{session_id}/run")
    async def chat_run(session_id: str, request: Request, body: RunBody) -> StreamingResponse:
        _require_csrf(request)
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)

        def _load_orch_and_caps() -> tuple[ChatOrchestrator, bool]:
            o = _orchestrator(request, engine)
            return o, bool(o.capabilities_payload(actor)["enabled"])

        orch, chat_enabled = await asyncio.to_thread(_load_orch_and_caps)
        if not chat_enabled:
            raise HTTPException(400, "chat is disabled (web.chat.mode = off)")

        session, attachments = await asyncio.to_thread(
            _load_session_with_attachments,
            engine,
            session_id,
            actor.user_id,
            body.attachment_ids,
        )
        if session is None:
            raise HTTPException(404, "chat session not found")
        message = body.effective_message()
        if not message.strip():
            raise HTTPException(400, "message must not be empty")
        if len(message.strip()) > MAX_MESSAGE_CHARS:
            raise HTTPException(
                400, f"message too long (>{MAX_MESSAGE_CHARS} chars)"
            )

        def _prepare_backend() -> tuple[str, Any | None]:
            eff = orch.effective_backend_id(
                body.backend_id, session.backend_id, actor=actor
            )
            backend_obj = _resolve_backend_or_http(orch, eff, actor)
            return eff, backend_obj

        effective_backend, backend_obj = await asyncio.to_thread(_prepare_backend)
        if attachments and not orch.supports_attachments(effective_backend):
            raise HTTPException(400, "该聊天后端不支持附件（仅内置助手支持 CSV/TSV 附件）")

        claimed_key = _claim_session_run(orch, session_id)

        def _release_claimed() -> None:
            if claimed_key is not None and hasattr(orch, "release_active_run"):
                orch.release_active_run(claimed_key)

        try:
            stream_kwargs = _build_stream_kwargs(
                orch,
                body,
                attachments,
                claimed_key,
                resolved_backend=(
                    (effective_backend, backend_obj)
                    if backend_obj is not None
                    else None
                ),
            )
            stream = orch.stream_run(session_id, message, actor, **stream_kwargs)
            sse_stream, finalize_sse = _make_sse_stream(
                stream, release_cb=_release_claimed
            )
            return _FinalizingStreamingResponse(
                sse_stream,
                finalize=finalize_sse,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                background=BackgroundTask(finalize_sse),
            )
        except BaseException:
            _release_claimed()
            raise


def _run_readable(engine: DbosTaskEngine, actor: ChatActor, run_id: str) -> bool:
    """Chat figure URLs obey the same run ownership rule as the AMR tool."""
    if actor.can_read_all:
        return True
    from bacmap.store.runs import read_run

    try:
        run = read_run(run_id, Path(engine.home) / "runs.sqlite")
    except Exception:
        logger.debug("chat figure: run lookup failed for %s", run_id, exc_info=True)
        return False
    if run is None or not run.task_id:
        return False
    try:
        from bacmap.tools.spec import TaskId

        task = engine.get_task(TaskId(run.task_id))
    except Exception:
        logger.debug("chat figure: task lookup failed for run %s", run_id, exc_info=True)
        return False
    return str(task.get("submitted_by", "")) == actor.username


def _has_symlink_relative_to(path: Path, base: Path) -> bool:
    try:
        rel = path.relative_to(base)
    except ValueError:
        return True
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _find_safe_run_figures(
    home: Path, run_id: str, figure_id: str, kind: str
) -> list[Path]:
    figures_root = (home / "results" / "figures").resolve()
    base = home / "results" / "figures" / run_id
    if base.is_symlink() or not base.is_dir():
        return []
    root = base.resolve()
    if not root.is_relative_to(figures_root):
        return []
    candidates: list[Path] = []
    for path in base.rglob(f"{figure_id}.{kind}"):
        if path.is_symlink() or not path.is_file():
            continue
        if _has_symlink_relative_to(path, base):
            continue
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_relative_to(root):
            candidates.append(resolved)
    return candidates


def _figure_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """Read-only preview/download for figures produced in a chat.

    The URL is scoped by session + run so a guessed figure id cannot escape the
    session owner's runs; files are searched only below that run's figure root.
    """
    import re

    from bacmap.interfaces.web.rbac import Permission, require_permission

    safe_id = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

    @router.get("/chat/sessions/{session_id}/figures/{run_id}/{figure_id}/{kind}")
    def chat_figure(
        session_id: str,
        run_id: str,
        figure_id: str,
        kind: str,
        request: Request,
    ) -> FileResponse:
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        with _store(engine) as store:
            if store.get_session(session_id, actor.user_id) is None:
                raise HTTPException(404, "chat session not found")
        if kind not in {"png", "pdf"}:
            raise HTTPException(404, "figure not found")
        if not (safe_id.fullmatch(run_id) and safe_id.fullmatch(figure_id)):
            raise HTTPException(404, "figure not found")
        if not _run_readable(engine, actor, run_id):
            raise HTTPException(404, "figure not found")
        candidates = _find_safe_run_figures(Path(engine.home), run_id, figure_id, kind)
        if not candidates:
            raise HTTPException(404, "figure not found")
        path = max(candidates, key=lambda item: item.stat().st_mtime)
        media = "image/png" if kind == "png" else "application/pdf"
        return FileResponse(
            path,
            media_type=media,
            filename=f"{figure_id}.{kind}",
            content_disposition_type="inline",
        )


def _attachment_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    @router.post("/chat/sessions/{session_id}/attachments")
    def chat_upload_attachment(
        session_id: str,
        request: Request,
        file: UploadFile = File(...),  # noqa: B008 — FastAPI dependency signature
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        orch = _orchestrator(request, engine)
        if not orch.capabilities_payload(actor)["enabled"]:
            raise HTTPException(403, "chat is disabled (web.chat.mode = off)")
        with _store(engine) as store:
            if store.get_session(session_id, actor.user_id) is None:
                raise HTTPException(404, "chat session not found")
        data = file.file.read(20 * 1024 * 1024 + 1)
        try:
            attachment = ChatAttachmentStore(engine.home).save(
                session_id, file.filename or "", data
            )
        except ChatAttachmentError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "attachment_id": attachment.attachment_id,
            "filename": attachment.filename,
            "bytes": attachment.bytes,
        }

    @router.get("/chat/sessions/{session_id}/artifacts/{figure_id}/{kind}")
    def chat_artifact(session_id: str, figure_id: str, kind: str, request: Request) -> FileResponse:
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        with _store(engine) as store:
            if store.get_session(session_id, actor.user_id) is None:
                raise HTTPException(404, "chat session not found")
        path = ChatAttachmentStore(engine.home).figure_path(session_id, figure_id, kind)
        if path is None:
            raise HTTPException(404, "figure not found")
        media = "image/png" if kind == "png" else "application/pdf"
        return FileResponse(
            path,
            media_type=media,
            filename=f"{figure_id}.{kind}",
            content_disposition_type="inline",
        )
