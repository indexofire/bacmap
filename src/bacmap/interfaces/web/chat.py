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
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from bacmap.agent.chat.agui import encode_sse
from bacmap.agent.chat.attachments import ChatAttachmentError, ChatAttachmentStore
from bacmap.agent.chat.config import load_chat_config
from bacmap.agent.chat.service import ChatOrchestrator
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
        )
    return ChatActor(
        user_id="local",
        username="web",
        role="admin",
        can_read_all=True,
        can_confirm_plans=True,
        is_admin=True,
    )


def _orchestrator(request: Request, engine: DbosTaskEngine) -> ChatOrchestrator:
    override = getattr(request.app.state, "chat_orchestrator", None)
    if override is not None:
        return override
    config = getattr(request.app.state, "chat_config", None)
    if config is None:
        from bacmap.config import config_path as _active_config_path

        config = load_chat_config(_active_config_path(engine.home))
    return ChatOrchestrator(
        Path(engine.home),
        engine,
        config,
        builtin_backend_factory=lambda: _builtin_backend(engine, config),
    )


def _builtin_backend(engine: DbosTaskEngine, config: Any) -> Any:
    from bacmap.agent.llm.chat import BuiltinChatBackend
    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.config import config_path as _active_config_path

    return BuiltinChatBackend(
        Path(engine.home),
        engine,
        load_llm_config(_active_config_path(engine.home)),
        config.builtin,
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
    message: str = ""
    backend_id: str | None = None
    page_context: PageContext | None = None
    thread_id: str | None = None
    run_id: str | None = None
    # AG-UI RunAgentInput 兼容形状：messages 末条 user 消息作为输入。
    messages: list[dict[str, Any]] | None = None
    attachment_ids: list[str] = Field(default_factory=list)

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
        with _store(engine) as store:
            items = store.list_sessions(actor.user_id, limit=limit, offset=offset)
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


def _validate_backend_or_http(
    orch: ChatOrchestrator, backend_id: str, actor: ChatActor
) -> None:
    try:
        orch.validate_backend(backend_id, actor)
    except KeyError:
        raise HTTPException(
            404, "chat backend not available for this user"
        ) from None
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from None


def _session_write_routes(router: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901
    @router.post("/chat/sessions")
    def chat_create_session(request: Request, body: SessionCreateBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        orch = _orchestrator(request, engine)
        backend_id = orch.effective_backend_id(body.backend_id, "")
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
        orch = _orchestrator(request, engine)
        target_backend = (body.backend_id or "").strip() or None
        if target_backend is not None:
            _validate_backend_or_http(orch, target_backend, actor)
        changed_backend = False
        with _store(engine) as store:
            before = store.get_session(session_id, actor.user_id)
            if before is None:
                raise HTTPException(404, "chat session not found")
            changed_backend = (
                target_backend is not None
                and target_backend != before.backend_id
            )
            session = store.update_session(
                session_id,
                actor.user_id,
                title=body.title,
                backend_id=target_backend,
            )
        if session is None:
            raise HTTPException(404, "chat session not found")
        if changed_backend:
            from bacmap.agent.chat.external import aclose_external_session

            try:
                await aclose_external_session(session_id)
            except Exception:
                logger.debug("chat: backend switch cleanup failed", exc_info=True)
        return session.model_dump(mode="json")

    @router.delete("/chat/sessions/{session_id}")
    async def chat_delete_session(session_id: str, request: Request) -> dict[str, Any]:
        # 必须 async：外部后端子进程绑定主事件循环，同步 def 会落到线程池，
        # 跨循环无法正确收割 transport（kill+wait 失效，半开传输层泄漏）。
        _require_csrf(request)
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        orch = _orchestrator(request, engine)
        if orch.is_session_active(session_id):
            raise HTTPException(409, "会话仍有运行中的对话请求，请先取消或等待完成")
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
            return deleted_row

        deleted = await asyncio.to_thread(_delete_rows)
        if not deleted:
            raise HTTPException(404, "chat session not found")
        return {"deleted": True, "session_id": session_id}


def _run_route(router: APIRouter, engine: DbosTaskEngine) -> None:
    @router.post("/chat/sessions/{session_id}/run")
    async def chat_run(session_id: str, request: Request, body: RunBody) -> StreamingResponse:
        _require_csrf(request)
        require_permission(request, Permission.DATA_READ)
        actor = _chat_actor(request)
        orch = _orchestrator(request, engine)
        if not orch.capabilities_payload(actor)["enabled"]:
            raise HTTPException(400, "chat is disabled (web.chat.mode = off)")
        with _store(engine) as store:
            session = store.get_session(session_id, actor.user_id)
            if session is None:
                raise HTTPException(404, "chat session not found")
        message = body.effective_message()
        if not message.strip():
            raise HTTPException(400, "message must not be empty")
        attachment_store = ChatAttachmentStore(engine.home)
        attachments = []
        for attachment_id in body.attachment_ids:
            attachment = attachment_store.get(session_id, attachment_id)
            if attachment is None:
                raise HTTPException(404, "chat attachment not found")
            attachments.append(attachment)
        effective_backend = orch.effective_backend_id(
            body.backend_id, session.backend_id
        )
        _validate_backend_or_http(orch, effective_backend, actor)
        if attachments and not orch.supports_attachments(effective_backend):
            raise HTTPException(400, "该聊天后端不支持附件（仅内置助手支持 CSV/TSV 附件）")
        if orch.is_session_active(session_id):
            raise HTTPException(409, "该会话已有运行中的对话请求")

        async def events() -> Any:
            try:
                async for event in orch.stream_run(
                    session_id,
                    message,
                    actor,
                    backend_id=body.backend_id,
                    page_context=body.page_context,
                    thread_id=body.thread_id,
                    run_id=body.run_id,
                    attachments=attachments,
                ):
                    yield encode_sse(event)
            except Exception as exc:  # SSE 已开始，错误只能进流
                from bacmap.agent.chat.agui import RunErrorEvent

                logger.warning("chat run failed: %s", exc, exc_info=True)
                yield encode_sse(RunErrorEvent(message=f"{type(exc).__name__}: {exc}"[:300]))

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


def _run_readable(engine: DbosTaskEngine, actor: ChatActor, run_id: str) -> bool:
    """Chat figure URLs obey the same run ownership rule as the AMR tool."""
    if actor.can_read_all:
        return True
    from bacmap.store.runs import read_run

    try:
        run = read_run(run_id, Path(engine.home) / "runs.sqlite")
    except Exception:
        return False
    if run is None or not run.task_id:
        return False
    try:
        from bacmap.tools.spec import TaskId

        task = engine.get_task(TaskId(run.task_id))
    except Exception:
        return False
    return str(task.get("submitted_by", "")) == actor.username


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
        base = Path(engine.home) / "results" / "figures" / run_id
        if not base.is_dir():
            raise HTTPException(404, "figure not found")
        root = base.resolve()
        candidates = [
            path
            for path in base.rglob(f"{figure_id}.{kind}")
            if path.is_file() and path.resolve().is_relative_to(root)
        ]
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
