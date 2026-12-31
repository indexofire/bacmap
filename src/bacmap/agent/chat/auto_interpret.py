"""里程碑自动解读：任务成功后，在链接了该任务的会话中自动触发一次简短解读。

设计边界（v1.10.60 增补）：

- 仅服务 **builtin** 后端的会话——external 后端对应用户本机的第三方 Agent 进程
  （拥有 shell/文件等通用能力），不在无人值守时由服务端代为唤起；
- 触发点为 ``task.state`` 事件中 ``state == "succeeded"``（终态一次性），
  不在 prelim 阶段重复触发，避免 token 双倍消耗；
- 去重持久化在 ``chat_auto_interpretations`` 表，**先记账后执行**——失败
  不重试（事件是观察性的，重试循环会在无人值守时持续烧 token）；
- 执行顺序串行（里程碑频率低），单次运行经 ``ChatOrchestrator.stream_run``
  耗尽异步迭代器即可——编排层的 ``_RunCollector`` 负责持久化，无需前端在线。
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import inspect
import logging
import sqlite3
import threading
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bacmap.agent.chat.types import ChatActor
from bacmap.store.chat import ChatStore
from bacmap.store.users import Role, UserService
from bacmap.tasks.events import EventLog, EventType
from bacmap.tools.spec import DataClass

if TYPE_CHECKING:
    from bacmap.agent.chat.service import ChatOrchestrator

log = logging.getLogger(__name__)

_ACTIVE_INTERPRETERS: weakref.WeakSet[AutoInterpreter] = weakref.WeakSet()


def _stop_active_interpreters() -> None:
    for interpreter in list(_ACTIVE_INTERPRETERS):
        interpreter.stop()


atexit.register(_stop_active_interpreters)

MILESTONE_SUCCEEDED = "succeeded"

PROMPT_TEMPLATE = (
    "任务 {task_id}（{task_type}）已成功完成。请使用可用工具查看该任务的分析结果，"
    "并用中文简要解读关键发现：物种鉴定与分型、重要的耐药/毒力命中、"
    "以及任何值得用户注意的质控问题。控制在 300 字以内，"
    "不要重复罗列全部原始数据，重点突出结论。"
)


def _legacy_actor() -> ChatActor:
    return ChatActor(
        user_id="local",
        username="web",
        role="admin",
        can_read_all=True,
        can_confirm_plans=True,
        is_admin=True,
        internal_role="",
    )


def actor_for_owner(db_path: Path, owner_user_id: str) -> ChatActor | None:
    """按会话属主构建操作者。

    ``local`` 是免登录/个人模式的哨兵属主，沿用服务端全权（与 Web 路由一致）；
    accounts 模式下查 users 表，用户被禁用或不存在则跳过（绝不升格为管理员）。
    """
    if owner_user_id == "local":
        return _legacy_actor()
    try:
        with UserService(db_path) as users:
            user = users.get(owner_user_id)
    except Exception:
        log.warning("auto-interpret: user lookup failed for %s", owner_user_id)
        return None
    if user is None or user.disabled:
        return None
    from bacmap.interfaces.web.auth import Principal
    from bacmap.interfaces.web.rbac import Permission, has_permission

    principal = Principal(
        user_id=user.user_id,
        username=user.username,
        role=user.role,
    )
    return ChatActor(
        user_id=user.user_id,
        username=user.username,
        role=user.role.value,
        can_read_all=has_permission(principal, Permission.DATA_READ_ALL),
        can_confirm_plans=has_permission(principal, Permission.PLAN_CONFIRM),
        is_admin=user.role == Role.ADMIN,
        internal_role="",
    )


def _lookup_task_type(events_db: Path, task_id: str) -> str:
    """Resolve actual task_type from tasks.sqlite when omitted from event payload."""
    if not task_id or not events_db.is_file():
        return ""
    try:
        with contextlib.closing(sqlite3.connect(events_db, timeout=30)) as conn:
            row = conn.execute(
                "SELECT task_type FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return str(row[0] or "") if row else ""
    except (sqlite3.Error, OSError) as exc:
        log.debug("auto-interpret: task_type lookup failed for %s: %s", task_id, exc)
        return ""


def scan_pending(
    db_path: Path,
    events_db: Path,
    *,
    after: int,
    task_types: Callable[[str], str] | None = None,
    default_backend: str = "builtin",
) -> tuple[list[tuple[str, str, str, str]], int]:
    """扫描 succeeded 事件，返回 ``(session_id, task_id, task_type, owner)`` 待办与游标。

    过滤规则：会话后端为 builtin（空值按默认后端计）、未去过重。
    游标对所有事件照常推进（跳过的不回头重扫，与事件 API 语义一致）。
    """
    log_events = EventLog(events_db)
    events = log_events.list(after=after, limit=200)
    cursor = after
    pending: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    with ChatStore(db_path) as store:
        for event in events:
            cursor = max(cursor, event.seq)
            if event.type is not EventType.TASK_STATE or not event.task_id:
                continue
            if str(event.payload.get("state", "")) != MILESTONE_SUCCEEDED:
                continue
            sessions = store.sessions_for_task(event.task_id)
            if not sessions:
                continue
            eligible: list[tuple[str, str]] = []
            for session in sessions:
                dedup_key = (session.session_id, event.task_id)
                if dedup_key in seen:
                    continue
                backend = session.backend_id or default_backend
                if backend != "builtin":
                    continue
                if store.has_auto_interpretation(
                    session.session_id, event.task_id, MILESTONE_SUCCEEDED,
                ):
                    continue
                seen.add(dedup_key)
                eligible.append((session.session_id, session.owner_user_id))
            if not eligible:
                continue
            task_type = str(event.payload.get("task_type", ""))
            if not task_type:
                task_type = (
                    task_types(event.task_id)
                    if task_types is not None
                    else _lookup_task_type(events_db, event.task_id)
                )
            for session_id, owner_user_id in eligible:
                pending.append(
                    (session_id, event.task_id, task_type, owner_user_id),
                )
    return pending, cursor


class AutoInterpreter:
    """后台线程：轮询事件表，对 builtin 会话执行一次性里程碑解读。"""

    def __init__(
        self,
        home: Path,
        orchestrator_factory: Callable[[], ChatOrchestrator],
        *,
        poll_seconds: float = 5.0,
    ) -> None:
        self._home = Path(home)
        self._factory = orchestrator_factory
        self._poll = max(1.0, poll_seconds)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._run_lock = threading.Lock()
        self._active_loop: asyncio.AbstractEventLoop | None = None
        self._active_task: asyncio.Task[bool] | None = None
        self._db = self._home / "data" / "bacmap.sqlite"
        self._events_db = self._home / "tasks.sqlite"

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run_loop, name="chat-auto-interpret", daemon=True,
        )
        _ACTIVE_INTERPRETERS.add(self)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        _ACTIVE_INTERPRETERS.discard(self)
        with self._run_lock:
            loop = self._active_loop
            task = self._active_task
        if loop is not None and task is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ---- 内部 -----------------------------------------------------------------

    def _run_loop(self) -> None:
        # 启动时把游标推到最新：只解读服务启动后新完成的任务，历史任务不补账。
        # 事件库暂缺/未建表时 cursor 保持 None，等它可用再取当前最大 seq（绝不从 0 补账）。
        cursor = self._latest_seq()
        while not self._stop.wait(self._poll):
            if cursor is None:
                cursor = self._latest_seq()
                continue
            try:
                cursor = self._scan_once(cursor)
            except Exception:
                log.exception("auto-interpret scan failed")

    def _latest_seq(self) -> int | None:
        if not self._events_db.is_file():
            log.debug("auto-interpret: events db not ready: %s", self._events_db)
            return None
        try:
            with contextlib.closing(
                sqlite3.connect(self._events_db, timeout=30)
            ) as conn:
                row = conn.execute("SELECT MAX(seq) FROM events").fetchone()
            return int(row[0] or 0) if row else 0
        except (sqlite3.Error, OSError, ValueError) as exc:
            log.warning(
                "auto-interpret: events db not ready (%s): %s", self._events_db, exc
            )
            return None

    def _scan_once(self, cursor: int) -> int:
        if not self._db.is_file() or not self._events_db.is_file():
            return cursor
        pending, cursor = scan_pending(
            self._db,
            self._events_db,
            after=cursor,
            task_types=lambda tid: _lookup_task_type(self._events_db, tid),
        )
        for session_id, task_id, task_type, owner in pending:
            if self._stop.is_set():
                break
            self._interpret(session_id, task_id, task_type, owner)
        return cursor

    @staticmethod
    def _callable_accepts(fn: Callable[..., Any], name: str) -> bool:
        params = inspect.signature(fn).parameters
        return name in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    def _claim_session(
        self, orchestrator: ChatOrchestrator, session_id: str
    ) -> tuple[bool, Any]:
        """Atomically claim active run before dedup recording when supported."""
        claim_fn = getattr(orchestrator, "claim_active_run", None)
        if callable(claim_fn) and self._callable_accepts(
            orchestrator.stream_run, "_claimed_key"
        ):
            from bacmap.agent.chat.service import ChatRunConflictError

            try:
                return True, claim_fn(session_id)
            except ChatRunConflictError:
                return False, None
        is_active = getattr(orchestrator, "is_session_active", None)
        if callable(is_active) and is_active(session_id):
            return False, None
        return True, None

    @staticmethod
    def _release_session(orchestrator: ChatOrchestrator, claimed_key: Any) -> None:
        if claimed_key is None:
            return
        release_fn = getattr(orchestrator, "release_active_run", None)
        if callable(release_fn):
            release_fn(claimed_key)

    def _resolve_effective_backend(
        self, orchestrator: ChatOrchestrator, session_backend_id: str, actor: ChatActor
    ) -> str:
        resolve_backend = getattr(orchestrator, "effective_backend_id", None)
        if not callable(resolve_backend):
            return session_backend_id or "builtin"
        if self._callable_accepts(resolve_backend, "actor"):
            return str(resolve_backend(None, session_backend_id, actor=actor))
        return str(resolve_backend(None, session_backend_id))

    def _record_if_eligible(
        self,
        orchestrator: ChatOrchestrator,
        session_id: str,
        task_id: str,
        owner: str,
        actor: ChatActor,
    ) -> bool:
        with ChatStore(self._db) as store:
            session = store.get_session(session_id, owner)
            if session is None:
                log.info("auto-interpret: skip session %s (not found)", session_id)
                return False
            effective_backend = self._resolve_effective_backend(
                orchestrator, session.backend_id, actor
            )
            if effective_backend != "builtin":
                log.info(
                    "auto-interpret: skip session %s (backend=%s is not builtin)",
                    session_id,
                    effective_backend,
                )
                return False
            if store.has_auto_interpretation(session_id, task_id, MILESTONE_SUCCEEDED):
                log.info(
                    "auto-interpret: skip session %s task %s (already recorded)",
                    session_id,
                    task_id,
                )
                return False
            # 先记账：无论成败只尝试一次，避免无人值守的 token 重试循环。
            store.record_auto_interpretation(session_id, task_id, MILESTONE_SUCCEEDED)
        return True

    def _interpret(self, session_id: str, task_id: str, task_type: str, owner: str) -> None:
        actor = actor_for_owner(self._db, owner)
        if actor is None:
            log.info("auto-interpret: skip session %s (owner unavailable)", session_id)
            return
        try:
            orchestrator = self._factory()
        except Exception:
            log.exception("auto-interpret: orchestrator factory failed")
            return
        chat_config = getattr(orchestrator, "_config", None)
        mode = getattr(chat_config, "mode", None)
        if mode is not None and mode not in ("builtin", "both"):
            log.info(
                "auto-interpret: skip session %s (mode=%s has no builtin)",
                session_id,
                mode,
            )
            return
        claimed, claimed_key = self._claim_session(orchestrator, session_id)
        if not claimed:
            log.info("auto-interpret: skip session %s (active run)", session_id)
            return
        try:
            if self._stop.is_set():
                return
            if not self._record_if_eligible(
                orchestrator, session_id, task_id, owner, actor
            ):
                return
            prompt = PROMPT_TEMPLATE.format(
                task_id=task_id, task_type=task_type or "analyze"
            )
            try:
                succeeded = asyncio.run(
                    self._run_drain(
                        orchestrator,
                        session_id,
                        prompt,
                        actor,
                        claimed_key=claimed_key,
                    )
                )
            except asyncio.CancelledError:
                log.info("auto-interpret cancelled for session %s", session_id)
                return
            except Exception:
                log.exception("auto-interpret run failed for session %s", session_id)
                return
            if succeeded:
                self._emit_chat_message_event(session_id, task_id, owner)
        finally:
            self._release_session(orchestrator, claimed_key)

    async def _run_drain(
        self,
        orchestrator: ChatOrchestrator,
        session_id: str,
        prompt: str,
        actor: ChatActor,
        *,
        claimed_key: Any = None,
    ) -> bool:
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(
            self._drain(
                orchestrator,
                session_id,
                prompt,
                actor,
                claimed_key=claimed_key,
            )
        )
        with self._run_lock:
            self._active_loop = loop
            self._active_task = task
            should_cancel = self._stop.is_set()
        if should_cancel:
            task.cancel()
        try:
            return await task
        finally:
            with self._run_lock:
                self._active_loop = None
                self._active_task = None

    def _emit_chat_message_event(
        self, session_id: str, task_id: str, owner_user_id: str
    ) -> None:
        try:
            EventLog(self._events_db).append(
                EventType.CHAT_MESSAGE,
                task_id=task_id,
                actor="auto_interpret",
                data_class=DataClass.D2,
                payload={
                    "session_id": session_id,
                    "task_id": task_id,
                    "owner_user_id": owner_user_id,
                    "role": "assistant",
                },
            )
        except Exception:
            log.warning(
                "auto-interpret: failed to emit chat.message event for session %s",
                session_id,
                exc_info=True,
            )

    @staticmethod
    async def _drain(
        orchestrator: ChatOrchestrator,
        session_id: str,
        prompt: str,
        actor: ChatActor,
        *,
        claimed_key: Any = None,
    ) -> bool:
        errored = False
        kwargs: dict[str, Any] = {}
        if AutoInterpreter._callable_accepts(orchestrator.stream_run, "backend_id"):
            kwargs["backend_id"] = "builtin"
        if claimed_key is not None and AutoInterpreter._callable_accepts(
            orchestrator.stream_run, "_claimed_key"
        ):
            kwargs["_claimed_key"] = claimed_key
        stream = orchestrator.stream_run(session_id, prompt, actor, **kwargs)
        try:
            async for event in stream:
                if getattr(event, "type", "") == "RUN_ERROR":
                    errored = True
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(Exception):
                    await aclose()
        return not errored


def start_auto_interpreter(
    home: Path,
    orchestrator_factory: Callable[[], ChatOrchestrator],
    *,
    poll_seconds: float = 5.0,
) -> AutoInterpreter:
    """启动后台自动解读线程（Web 进程内；chat 关闭或开关关闭时不调用）。"""
    interpreter = AutoInterpreter(home, orchestrator_factory, poll_seconds=poll_seconds)
    interpreter.start()
    return interpreter


__all__ = [
    "MILESTONE_SUCCEEDED",
    "PROMPT_TEMPLATE",
    "AutoInterpreter",
    "actor_for_owner",
    "scan_pending",
    "start_auto_interpreter",
]
