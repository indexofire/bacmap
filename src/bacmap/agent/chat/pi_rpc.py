"""Pi RPC 适配器（``pi --mode rpc``）：JSONL stdin/stdout 协议。

Pi 的 RPC 模式以 LF 分隔 JSON 记录通信：客户端发送
``{"id": N, "type": "prompt", "message": ...}``，代理流式产出
``message_update`` / ``tool_execution_*`` / ``agent_end`` / ``agent_settled``。
子进程按会话持久复用（多轮对话同一进程），中止时写入 ``{"type": "abort"}``。
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import logging
import os
import signal
import time
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any

from bacmap.agent.chat.agui import (
    AgUiEvent,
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
    sanitize_error_message,
)
from bacmap.agent.chat.config import ExternalAgentConfig
from bacmap.agent.chat.external import (
    TOOL_RESULT_WIRE_LIMIT,
    DataClassViolationError,
    enforce_external_policy,
    extract_bacmap_cards,
    format_prompt_with_context,
    resolve_external_command,
)
from bacmap.agent.chat.isolation import build_external_env, resolve_external_workdir
from bacmap.agent.chat.types import ChatRunContext

logger = logging.getLogger(__name__)

_AGENT_SETTLE_GRACE_S = 0.15
_PROMPT_TIMEOUT = 300.0
_CLEANUP_TIMEOUT = 2.0
_SUBPROCESS_STREAM_LIMIT = 16 * 1024 * 1024
_DRAIN_TIMEOUT = 5.0
_CANCEL_DRAIN_TIMEOUT = 0.5
_QUEUE_MAXSIZE = 2048
_POOL_MAX_SIZE = 32
_POOL_IDLE_TTL_S = 1800.0


def _result_text(result: Any) -> str:
    """Pi 工具结果提取可读文本（content 文本块数组或 JSON 回退）。"""
    if isinstance(result, str):
        return result
    if not isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False) if result else ""
    content = result.get("content")
    if isinstance(content, list):
        parts = [
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        text = "\n".join(p for p in parts if p)
        if text:
            return text
    return json.dumps(result, ensure_ascii=False)


def _proc_dead(proc: Any) -> bool:
    """Detect exited/zombie processes even before asyncio updates returncode."""
    if proc is None or proc.returncode is not None:
        return True
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False
    try:
        stat = (proc_root / str(proc.pid) / "stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        state = stat.rsplit(")", 1)[1].split()[0]
    except (IndexError, ValueError):
        return False
    return state == "Z"


class PiRpcEventTranslator:
    """单次运行内把 Pi JSONL 记录翻译为 AG-UI 事件（有状态）。"""

    def __init__(self, *, can_confirm: bool) -> None:
        self._can_confirm = can_confirm
        self._thinking_open = False
        self._message_id: str | None = None
        self._tool_started: set[str] = set()
        self._tool_ended: set[str] = set()
        self._tool_names: dict[str, str] = {}
        self.errored = False

    def _open_thinking(self) -> list[AgUiEvent]:
        if self._thinking_open:
            return []
        self._thinking_open = True
        return [ThinkingStartEvent(), ThinkingTextMessageStartEvent()]

    def _close_thinking(self) -> list[AgUiEvent]:
        if not self._thinking_open:
            return []
        self._thinking_open = False
        return [ThinkingTextMessageEndEvent(), ThinkingEndEvent()]

    def _open_text(self) -> list[AgUiEvent]:
        if self._message_id is not None:
            return []
        self._message_id = new_id("cm_msg_")
        return [TextMessageStartEvent(messageId=self._message_id)]

    def _close_text(self) -> list[AgUiEvent]:
        if self._message_id is None:
            return []
        mid = self._message_id
        self._message_id = None
        return [TextMessageEndEvent(messageId=mid)]

    # ---- message_update ----------------------------------------------------------

    def _assistant_event(self, sub: dict[str, Any]) -> list[AgUiEvent]:
        kind = str(sub.get("type") or "")
        if kind == "thinking_start":
            return self._open_thinking()
        if kind == "thinking_delta":
            delta = str(sub.get("delta") or "")
            if not delta:
                return []
            return [*self._open_thinking(), ThinkingTextMessageContentEvent(delta=delta)]
        if kind == "thinking_end":
            return self._close_thinking()
        if kind == "text_start":
            return [*self._close_thinking(), *self._open_text()]
        if kind == "text_delta":
            delta = str(sub.get("delta") or "")
            if not delta:
                return []
            out = [*self._close_thinking(), *self._open_text()]
            out.append(
                TextMessageContentEvent(messageId=self._message_id or "", delta=delta)
            )
            return out
        if kind == "text_end":
            return self._close_text()
        if kind.startswith("toolcall_"):
            return self._toolcall_event(kind, sub)
        return []

    def _ensure_tool_started(self, tool_id: str, name: str) -> list[AgUiEvent]:
        if tool_id in self._tool_started:
            if name and self._tool_names.get(tool_id) in ("", "tool"):
                self._tool_names[tool_id] = name
            return []
        self._tool_started.add(tool_id)
        tool_name = name or "tool"
        self._tool_names[tool_id] = tool_name
        return [
            *self._close_thinking(),
            *self._close_text(),
            ToolCallStartEvent(toolCallId=tool_id, toolCallName=tool_name),
        ]

    def _toolcall_event(self, kind: str, sub: dict[str, Any]) -> list[AgUiEvent]:
        tool_id = str(sub.get("toolCallId") or sub.get("id") or "")
        name = str(sub.get("toolName") or sub.get("name") or "")
        if not tool_id:
            partial = sub.get("partial")
            idx = sub.get("contentIndex")
            if isinstance(partial, dict) and isinstance(idx, int) and not isinstance(idx, bool):
                content = partial.get("content")
                if isinstance(content, list) and 0 <= idx < len(content):
                    block = content[idx]
                    if isinstance(block, dict):
                        tool_id = str(block.get("id") or block.get("toolCallId") or "")
                        if not name:
                            name = str(block.get("name") or block.get("toolName") or "")
        if not tool_id:
            return []
        if kind == "toolcall_start":
            return self._ensure_tool_started(tool_id, name)
        if kind == "toolcall_delta":
            delta = str(sub.get("delta") or "")
            if not delta or tool_id in self._tool_ended:
                return []
            return [
                *self._ensure_tool_started(tool_id, name),
                ToolCallArgsEvent(toolCallId=tool_id, delta=delta),
            ]
        if kind == "toolcall_end":
            if tool_id in self._tool_started and tool_id not in self._tool_ended:
                self._tool_ended.add(tool_id)
                return [ToolCallEndEvent(toolCallId=tool_id)]
            return []
        return []

    # ---- 记录入口 ------------------------------------------------------------------

    def translate(self, rec: dict[str, Any]) -> list[AgUiEvent]:
        rtype = str(rec.get("type") or "")
        if rtype == "turn_end":
            return self._turn_end(rec)
        if rtype == "message_update":
            sub = rec.get("assistantMessageEvent")
            if isinstance(sub, dict):
                return self._assistant_event(sub)
            return []
        if rtype == "tool_execution_start":
            return self._exec_start(rec)
        if rtype == "tool_execution_end":
            return self._exec_end(rec)
        return []

    def _exec_start(self, rec: dict[str, Any]) -> list[AgUiEvent]:
        tool_id = str(rec.get("toolCallId") or "")
        if not tool_id or tool_id in self._tool_started:
            return []
        self._tool_started.add(tool_id)
        name = str(rec.get("toolName") or "tool")
        self._tool_names[tool_id] = name
        out: list[AgUiEvent] = [
            *self._close_thinking(),
            *self._close_text(),
            ToolCallStartEvent(toolCallId=tool_id, toolCallName=name),
        ]
        args = rec.get("args")
        if args:
            text = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            out.append(ToolCallArgsEvent(toolCallId=tool_id, delta=text))
        out.append(ToolCallEndEvent(toolCallId=tool_id))
        self._tool_ended.add(tool_id)
        return out

    def _exec_end(self, rec: dict[str, Any]) -> list[AgUiEvent]:
        tool_id = str(rec.get("toolCallId") or "")
        if not tool_id:
            return []
        name = str(rec.get("toolName") or self._tool_names.get(tool_id, "tool"))
        text = _result_text(rec.get("result"))
        out: list[AgUiEvent] = [*self._ensure_tool_started(tool_id, name)]
        if tool_id not in self._tool_ended:
            self._tool_ended.add(tool_id)
            out.append(ToolCallEndEvent(toolCallId=tool_id))
        out.append(
            ToolCallResultEvent(
                messageId=new_id("cm_tool_"),
                toolCallId=tool_id,
                content=text[:TOOL_RESULT_WIRE_LIMIT],
            )
        )
        if text:
            out.extend(extract_bacmap_cards(name, text, can_confirm=self._can_confirm))
        return out

    def _turn_end(self, rec: dict[str, Any]) -> list[AgUiEvent]:
        """模型调用失败（stopReason=error）必须浮现——否则用户只看到空回复。

        pi 把错误放在 assistant 消息的 ``errorMessage`` 字段（docs/message-types.md），
        此处整轮结束时翻译为 RunErrorEvent；流仍由 agent_settled 正常收尾。
        """
        if self.errored:
            return []
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return []
        if str(msg.get("stopReason") or "") != "error":
            return []
        detail = sanitize_error_message(
            str(msg.get("errorMessage") or ""), fallback="未知错误"
        )
        provider = str(msg.get("provider") or "")
        model = str(msg.get("model") or "")
        origin = f"（{provider}/{model}）" if provider or model else ""
        self.errored = True
        return [
            *self.close(),
            RunErrorEvent(message=f"外部智能体模型调用失败{origin}: {detail}"),
        ]

    def _close_open_tools(self) -> list[AgUiEvent]:
        pending = sorted(self._tool_started - self._tool_ended)
        if not pending:
            return []
        self._tool_ended.update(pending)
        return [ToolCallEndEvent(toolCallId=tid) for tid in pending]

    def close(self) -> list[AgUiEvent]:
        return [*self._close_open_tools(), *self._close_thinking(), *self._close_text()]


# ---- 持久子进程池 -----------------------------------------------------------------


class _PiProcess:
    def __init__(
        self,
        cmd: list[str],
        cwd: Path,
        *,
        env: dict[str, str] | None = None,
    ) -> None:
        self.cmd = cmd
        self.cwd = cwd
        self.env = env or {}
        self.proc: asyncio.subprocess.Process | None = None
        self._pgid: int | None = None
        self._pgid_killed = False
        self._next_id = 0
        self._records: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=_QUEUE_MAXSIZE
        )
        self._reader_task: asyncio.Task[None] | None = None
        self.pending_settles = 0
        self.broken = False
        self.retryable_transport_failure = False
        self.eof = False
        self.stream_error = ""
        self._loop: asyncio.AbstractEventLoop | None = None

    def alloc_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        proc = await asyncio.create_subprocess_exec(
            *self.cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=str(self.cwd),
            env=self.env,
            start_new_session=True,
            limit=_SUBPROCESS_STREAM_LIMIT,
        )
        self.proc = proc
        self._pgid = proc.pid
        self._pgid_killed = False
        self._reader_task = asyncio.create_task(self._pump_stdout(proc))

    def _enqueue_eof_nowait(self) -> None:
        try:
            self._records.put_nowait(None)
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                self._records.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                self._records.put_nowait(None)

    async def _pump_stdout(self, proc: asyncio.subprocess.Process) -> None:
        """Continuously drain stdout into a persistent queue (no lost late records)."""
        try:
            while True:
                if proc.stdout is None:
                    self.eof = True
                    await self._records.put(None)
                    return
                try:
                    line = await proc.stdout.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    self.broken = True
                    self.eof = True
                    self.stream_error = "外部智能体单行输出超过 16 MiB 上限"
                    self._enqueue_eof_nowait()
                    return
                if not line:
                    self.eof = True
                    await self._records.put(None)
                    return
                try:
                    rec = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    rec = {}
                await self._records.put(rec if isinstance(rec, dict) else {})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Pi stdout reader failed")
            self.broken = True
            self.eof = True
            self._enqueue_eof_nowait()

    async def write(
        self, payload: dict[str, Any], *, drain_timeout: float = _DRAIN_TIMEOUT
    ) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("Pi 子进程未启动")
        self.proc.stdin.write(json.dumps(payload).encode() + b"\n")
        await asyncio.wait_for(self.proc.stdin.drain(), timeout=drain_timeout)

    async def readline(self) -> dict[str, Any] | None:
        return await self._records.get()

    def _signal_process_group(
        self, proc: asyncio.subprocess.Process | None
    ) -> None:
        pgid = (
            self._pgid
            if self._pgid is not None
            else (proc.pid if proc is not None else None)
        )
        if pgid is not None and not self._pgid_killed:
            self._pgid_killed = True
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                if proc is not None and proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
            else:
                if proc is not None and proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
        elif proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    async def kill(self) -> None:
        self.broken = True
        reader = self._reader_task
        self._reader_task = None
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        same_loop = (
            running_loop is not None
            and (self._loop is None or self._loop is running_loop)
        )
        if reader is not None and same_loop:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader
        proc = self.proc
        self.proc = None
        if same_loop and proc is not None and proc.stdin is not None:
            with contextlib.suppress(OSError, RuntimeError):
                proc.stdin.close()
        self._signal_process_group(proc)
        if proc is None or not same_loop:
            return
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError, ProcessLookupError):
                await asyncio.wait_for(proc.wait(), timeout=_CLEANUP_TIMEOUT)
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            with contextlib.suppress(OSError, RuntimeError):
                transport.close()
        await asyncio.sleep(0)


class _PiPoolEntry:
    def __init__(self, process: _PiProcess) -> None:
        self.process = process
        self.lock = asyncio.Lock()
        self.last_used = time.monotonic()


_PI_POOL: dict[tuple[str, str, Any], _PiPoolEntry] = {}
_PI_POOL_LOCKS: dict[tuple[str, str, Any], asyncio.Lock] = {}


def _cleanup_pi_pool_lock(key: tuple[str, str, Any]) -> None:
    lock = _PI_POOL_LOCKS.get(key)
    if lock is not None and not lock.locked() and key not in _PI_POOL:
        _PI_POOL_LOCKS.pop(key, None)


async def _evict_pi_pool(exclude_key: tuple[str, str, Any] | None = None) -> None:
    """Evict dead, idle-TTL-expired, or excess pooled Pi processes."""
    now = time.monotonic()
    loop = asyncio.get_running_loop()
    doomed: list[tuple[tuple[str, str, Any], _PiPoolEntry]] = []
    for key, entry in list(_PI_POOL.items()):
        if key == exclude_key:
            continue
        is_closed = getattr(key[2], "is_closed", None)
        if callable(is_closed) and is_closed():
            popped = _PI_POOL.pop(key, None)
            if popped is not None:
                doomed.append((key, popped))
            continue
        if key[2] is not loop or entry.lock.locked():
            continue
        if (
            entry.process.broken
            or entry.process.eof
            or _proc_dead(entry.process.proc)
            or (now - entry.last_used) > _POOL_IDLE_TTL_S
        ):
            popped = _PI_POOL.pop(key, None)
            if popped is not None:
                doomed.append((key, popped))
    if len(_PI_POOL) >= _POOL_MAX_SIZE:
        candidates = [
            (entry.last_used, key, entry)
            for key, entry in list(_PI_POOL.items())
            if key != exclude_key and key[2] is loop and not entry.lock.locked()
        ]
        candidates.sort(key=lambda item: item[0])
        excess = len(_PI_POOL) - _POOL_MAX_SIZE + 1
        for _ts, key, _entry in candidates[:excess]:
            popped = _PI_POOL.pop(key, None)
            if popped is not None:
                doomed.append((key, popped))
    for key, entry in doomed:
        _cleanup_pi_pool_lock(key)
        await entry.process.kill()


def _kill_pending_pools_sync() -> None:
    """Best-effort last-resort cleanup when the process exits without shutdown hook."""
    for entry in list(_PI_POOL.values()):
        process = entry.process
        proc = process.proc
        pgid = (
            process._pgid
            if process._pgid is not None
            else (proc.pid if proc is not None else None)
        )
        if pgid is None or process._pgid_killed:
            continue
        process._pgid_killed = True
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            continue


atexit.register(_kill_pending_pools_sync)


def _pi_pool_lock(key: tuple[str, str, Any]) -> asyncio.Lock:
    lock = _PI_POOL_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _PI_POOL_LOCKS[key] = lock
    return lock


async def aclose_pi_session(backend_id: str = "", session_id: str = "") -> None:
    """按会话回收 Pi 子进程（kill+wait，须在拥有进程的循环内 await）。

    只 kill 不 wait 会留下半开传输层——会话删除等异步上下文必须经此收割。
    """
    doomed = [
        key
        for key in _PI_POOL
        if (not backend_id or key[0] == backend_id) and key[1] == session_id
    ]
    for key in doomed:
        entry = _PI_POOL.pop(key, None)
        _PI_POOL_LOCKS.pop(key, None)
        if entry is not None:
            await entry.process.kill()


async def reap_pi_pool() -> None:
    """kill 并 await 全部池化 Pi 子进程（测试拆除与服务关停用）。

    仅 ``kill`` 不 ``wait`` 会让 subprocess transport 半开，事件循环关闭后
    GC 触发 ``BaseSubprocessTransport.__del__`` 报 "Event loop is closed"。
    """
    entries = list(_PI_POOL.items())
    _PI_POOL.clear()
    _PI_POOL_LOCKS.clear()
    for _key, entry in entries:
        await entry.process.kill()
    if entries:
        await asyncio.sleep(0)


class PiRpcExternalBackend:
    """Pi RPC（``pi --mode rpc``）外部后端。"""

    def __init__(self, cfg: ExternalAgentConfig, home: Path) -> None:
        self._cfg = cfg
        self._home = Path(home)

    @staticmethod
    def _dead(entry: _PiPoolEntry) -> bool:
        process = entry.process
        proc = process.proc
        return process.broken or process.eof or _proc_dead(proc)

    async def _acquire(
        self, ctx: ChatRunContext
    ) -> tuple[tuple[str, str, Any], _PiPoolEntry, bool]:
        key = (self._cfg.id, ctx.session_id, asyncio.get_running_loop())
        await _evict_pi_pool(exclude_key=key)
        lock = _pi_pool_lock(key)
        try:
            async with lock:
                entry = _PI_POOL.get(key)
                if entry is not None and self._dead(entry):
                    _PI_POOL.pop(key, None)
                    await entry.process.kill()
                    entry = None
                fresh = False
                if entry is None:
                    cmd = resolve_external_command(self._cfg)
                    cwd = resolve_external_workdir(
                        self._home, self._cfg, session_id=ctx.session_id
                    )
                    env = build_external_env(self._cfg, cwd)
                    process = _PiProcess(cmd, cwd, env=env)
                    await process.start()
                    entry = _PiPoolEntry(process)
                    _PI_POOL[key] = entry
                    fresh = True
                entry.last_used = time.monotonic()
                return key, entry, fresh
        finally:
            _cleanup_pi_pool_lock(key)

    async def _drop_entry(
        self, key: tuple[str, str, Any], entry: _PiPoolEntry
    ) -> None:
        if _PI_POOL.get(key) is entry:
            _PI_POOL.pop(key, None)
        _cleanup_pi_pool_lock(key)
        await entry.process.kill()

    async def run_stream(self, ctx: ChatRunContext) -> AsyncGenerator[AgUiEvent, None]:
        yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
        yield StateSnapshotEvent(
            snapshot={
                "session_id": ctx.session_id,
                "backend": self._cfg.id,
                "protocol": self._cfg.protocol,
                "role": ctx.actor.role,
            }
        )
        try:
            enforce_external_policy(
                ctx, home=self._home, backend_id=self._cfg.id
            )
        except DataClassViolationError as exc:
            yield RunErrorEvent(message=str(exc), code="data_policy")
            return
        retried = False
        while True:
            try:
                key, entry, fresh = await self._acquire(ctx)
            except Exception as exc:
                logger.warning("Pi RPC start failed: %s", exc, exc_info=True)
                msg = sanitize_error_message(str(exc), fallback=type(exc).__name__)
                yield RunErrorEvent(message=f"外部后端启动失败: {msg}")
                return
            retry_error: RunErrorEvent | None = None
            async with entry.lock:
                if self._dead(entry):
                    await self._drop_entry(key, entry)
                    if fresh or retried:
                        yield RunErrorEvent(message="外部智能体进程意外退出")
                        return
                    retried = True
                    continue
                prompt_stream = self._prompt(ctx, entry.process, fresh=fresh)
                emitted = False
                try:
                    async for event in prompt_stream:
                        if (
                            isinstance(event, RunErrorEvent)
                            and not emitted
                            and not fresh
                            and entry.process.broken
                            and entry.process.retryable_transport_failure
                            and not retried
                        ):
                            retry_error = event
                            continue
                        emitted = True
                        yield event
                finally:
                    await prompt_stream.aclose()
                    entry.last_used = time.monotonic()
                    if (
                        entry.process.broken
                        or entry.process.proc is None
                        or self._dead(entry)
                    ):
                        await self._drop_entry(key, entry)
            if retry_error is not None:
                retried = True
                continue
            return

    async def _prompt(
        self,
        ctx: ChatRunContext,
        process: _PiProcess,
        *,
        fresh: bool = True,
    ) -> AsyncGenerator[AgUiEvent, None]:
        try:
            ceiling = enforce_external_policy(
                ctx, home=self._home, backend_id=self._cfg.id
            )
        except DataClassViolationError as exc:
            yield RunErrorEvent(message=str(exc), code="data_policy")
            return
        translator = PiRpcEventTranslator(can_confirm=ctx.actor.can_confirm_plans)
        req_id = process.alloc_id()
        process.retryable_transport_failure = False
        try:
            await process.write(
                {
                    "id": req_id,
                    "type": "prompt",
                    "message": format_prompt_with_context(
                        ctx,
                        include_history=fresh,
                        backend_id=self._cfg.id,
                        max_data_class=ceiling,
                    ),
                }
            )
        except (
            BrokenPipeError,
            ConnectionResetError,
            TimeoutError,
            RuntimeError,
            OSError,
        ) as exc:
            logger.warning("Pi stdin write failed: %s", exc)
            process.retryable_transport_failure = not isinstance(exc, TimeoutError)
            await process.kill()
            detail = sanitize_error_message(str(exc), fallback=type(exc).__name__)
            yield RunErrorEvent(message=f"Pi 进程不可用: {detail}")
            return
        done = False
        events = self._read_events(process, req_id, translator, ctx)
        try:
            async for event in events:
                if isinstance(event, RunFinishedEvent):
                    done = True
                yield event
            if translator.errored and not process.broken:
                done = True
        finally:
            await events.aclose()
            if not done:
                try:
                    with contextlib.suppress(
                        BrokenPipeError,
                        ConnectionResetError,
                        TimeoutError,
                        RuntimeError,
                        OSError,
                    ):
                        await process.write(
                            {"type": "abort"}, drain_timeout=_CANCEL_DRAIN_TIMEOUT
                        )
                    await asyncio.sleep(0.05)
                finally:
                    await process.kill()

    async def _read_record(
        self, process: _PiProcess, *, timeout: float | None = None
    ) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            if deadline is None:
                rec = await process.readline()
            else:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                rec = await asyncio.wait_for(process.readline(), timeout=remaining)
            if rec is None:
                return None
            if (
                str(rec.get("type") or "") == "agent_settled"
                and process.pending_settles > 0
            ):
                process.pending_settles -= 1
                continue
            return rec

    async def _read_events(  # noqa: C901 — JSONL 事件主循环
        self,
        process: _PiProcess,
        req_id: int,
        translator: PiRpcEventTranslator,
        ctx: ChatRunContext,
    ) -> AsyncGenerator[AgUiEvent, None]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PROMPT_TIMEOUT
        error_drain_deadline: float | None = None
        while True:
            eff_deadline = (
                min(deadline, error_drain_deadline)
                if error_drain_deadline is not None
                else deadline
            )
            remaining = eff_deadline - loop.time()
            if remaining <= 0:
                process.broken = True
                process.retryable_transport_failure = False
                if not translator.errored:
                    for ev in translator.close():
                        yield ev
                    yield RunErrorEvent(message="Pi 响应超时", code="timeout")
                return
            try:
                rec = await self._read_record(process, timeout=remaining)
            except TimeoutError:
                process.broken = True
                process.retryable_transport_failure = False
                if not translator.errored:
                    for ev in translator.close():
                        yield ev
                    yield RunErrorEvent(message="Pi 响应超时", code="timeout")
                return
            if rec is None:
                process.broken = True
                process.retryable_transport_failure = not bool(process.stream_error)
                if not translator.errored:
                    for ev in translator.close():
                        yield ev
                    yield RunErrorEvent(
                        message=process.stream_error or "Pi 进程意外退出"
                    )
                return
            rtype = str(rec.get("type") or "")
            if rtype == "response" and rec.get("id") == req_id:
                if rec.get("success") is False:
                    process.broken = True
                    process.retryable_transport_failure = False
                    for ev in translator.close():
                        yield ev
                    yield RunErrorEvent(
                        message=sanitize_error_message(
                            str(rec.get("error") or ""), fallback="pi prompt failed"
                        )
                    )
                    return
                continue
            if rtype == "agent_settled":
                async for event in self._finish(translator, ctx):
                    yield event
                return
            if rtype == "agent_end" and rec.get("willRetry") is False:
                async for event in self._agent_end_events(
                    process, translator, ctx
                ):
                    yield event
                return
            if translator.errored:
                # Error already emitted; drain trailing non-lifecycle records until
                # agent_settled / agent_end so the pooled process stays synchronized.
                continue
            for event in translator.translate(rec):
                yield event
            if translator.errored and error_drain_deadline is None:
                error_drain_deadline = loop.time() + max(_AGENT_SETTLE_GRACE_S, 2.0)

    async def _agent_end_events(
        self,
        process: _PiProcess,
        translator: PiRpcEventTranslator,
        ctx: ChatRunContext,
    ) -> AsyncIterator[AgUiEvent]:
        # Pi 1.7 随后即发 agent_settled；中间可能夹带 turn_end 等事件，
        # 在宽限窗口内持续消费直至看到 agent_settled，超时再记 pending_settles。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _AGENT_SETTLE_GRACE_S
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                process.pending_settles += 1
                break
            try:
                rec = await self._read_record(process, timeout=remaining)
            except TimeoutError:
                process.pending_settles += 1
                break
            if rec is None:
                process.broken = True
                if not translator.errored:
                    for ev in translator.close():
                        yield ev
                    yield RunErrorEvent(message="Pi 进程意外退出")
                return
            if str(rec.get("type") or "") == "agent_settled":
                if not translator.errored:
                    for event in translator.translate(rec):
                        yield event
                break
            if not translator.errored:
                for event in translator.translate(rec):
                    yield event
        async for event in self._finish(translator, ctx):
            yield event

    async def _wait_settled(self, process: _PiProcess) -> dict[str, Any] | None:
        return await self._read_record(process, timeout=_AGENT_SETTLE_GRACE_S)

    async def _finish(
        self, translator: PiRpcEventTranslator, ctx: ChatRunContext
    ) -> AsyncIterator[AgUiEvent]:
        for event in translator.close():
            yield event
        if not translator.errored:
            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
