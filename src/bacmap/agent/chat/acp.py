"""ACP（Agent Client Protocol）适配器：DSH / OpenCode / Hermes / 通用 ACP。

两种传输：stdio 持久子进程（``AcpStdioBackend``，多轮复用同一 ACP 会话）
与回环 HTTP+SSE（``AcpHttpBackend``，如 ``dsh --profile acp serve``）。
ACP ``session/update`` 通知经 ``AcpEventTranslator`` 实时翻译为 AG-UI 事件；
bacmap 计划/任务工具结果提取为原生卡片。权限请求默认只放行只读与
``bacmap`` MCP 工具，破坏性操作除非 ``auto_approve_permissions`` 开启一律拒绝，
保证代理永不悬挂在无人值守的 TUI 提示上。
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import logging
import os
import re
import signal
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx

from bacmap import __version__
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

_HANDSHAKE_TIMEOUT = 30.0
_PROMPT_TIMEOUT = 300.0
_CLEANUP_TIMEOUT = 2.0
_SUBPROCESS_STREAM_LIMIT = 16 * 1024 * 1024
_DRAIN_TIMEOUT = 5.0
_CANCEL_DRAIN_TIMEOUT = 0.5
_QUEUE_MAXSIZE = 2048
_POOL_MAX_SIZE = 32
_POOL_IDLE_TTL_S = 1800.0


def _content_text(content: Any) -> str:
    """ACP 内容块（字符串 / 单块 / 块列表）提取纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
        return ""
    if isinstance(content, list):
        return "".join(_content_text(block) for block in content)
    return ""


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


class AcpEventTranslator:
    """单次运行内把 ACP ``session/update`` 载荷翻译为 AG-UI 事件（有状态）。"""

    def __init__(self, *, can_confirm: bool) -> None:
        self._can_confirm = can_confirm
        self._thinking_open = False
        self._message_id: str | None = None
        self._tool_seen: set[str] = set()
        self._tool_order: list[str] = []
        self._tool_args_sent: set[str] = set()
        self._tool_ended: set[str] = set()
        self._tool_done: set[str] = set()
        self._tool_names: dict[str, str] = {}

    # ---- 思考/文本 ------------------------------------------------------------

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

    def translate(self, update: dict[str, Any]) -> list[AgUiEvent]:
        kind = update.get("sessionUpdate") or update.get("type") or ""
        if kind in ("agent_thought_chunk", "agent_thought"):
            delta = _content_text(update.get("content"))
            if not delta:
                return []
            return [
                *self._open_thinking(),
                ThinkingTextMessageContentEvent(delta=delta),
            ]
        if kind in ("agent_message_chunk", "agent_message"):
            delta = _content_text(update.get("content"))
            if not delta:
                return []
            return [
                *self._close_thinking(),
                *self._open_text(),
                *([TextMessageContentEvent(messageId=self._message_id or "", delta=delta)]),
            ]
        if kind in ("tool_call", "tool_call_update"):
            return self._tool_events(update)
        return []

    # ---- 工具调用 ---------------------------------------------------------------

    def _tool_events(self, update: dict[str, Any]) -> list[AgUiEvent]:
        out: list[AgUiEvent] = []
        tool_id = str(update.get("toolCallId") or update.get("id") or "")
        if not tool_id:
            return out
        raw_name = str(
            update.get("title")
            or update.get("name")
            or update.get("toolName")
            or ""
        )
        raw_input = update.get("rawInput")
        if raw_input is None:
            raw_input = update.get("input")
        if tool_id not in self._tool_seen:
            self._tool_seen.add(tool_id)
            self._tool_order.append(tool_id)
            name = raw_name or "tool"
            self._tool_names[tool_id] = name
            out.extend(self._close_thinking())
            out.extend(self._close_text())
            out.append(ToolCallStartEvent(toolCallId=tool_id, toolCallName=name))
        elif raw_name and self._tool_names.get(tool_id) in ("", "tool"):
            self._tool_names[tool_id] = raw_name

        if (
            raw_input is not None
            and raw_input != ""
            and raw_input != {}
            and tool_id not in self._tool_args_sent
            and tool_id not in self._tool_ended
        ):
            args = (
                raw_input
                if isinstance(raw_input, str)
                else json.dumps(raw_input, ensure_ascii=False)
            )
            if args:
                self._tool_args_sent.add(tool_id)
                out.append(ToolCallArgsEvent(toolCallId=tool_id, delta=args))

        name = raw_name or self._tool_names.get(tool_id, "tool")
        status = str(update.get("status") or "").lower()
        output = update.get("rawOutput")
        if output is None:
            output = update.get("output")
        if output is None:
            output = _content_text(update.get("content"))
        if tool_id in self._tool_done:
            return out
        # 仍在执行/排队中的增量更新不得提前结束工具调用，也不得标记完成。
        if status in ("pending", "in_progress"):
            return out
        if status in ("completed", "failed", "error") or output:
            text = output if isinstance(output, str) else (
                json.dumps(output, ensure_ascii=False) if output else ""
            )
            if tool_id not in self._tool_ended:
                self._tool_ended.add(tool_id)
                out.append(ToolCallEndEvent(toolCallId=tool_id))
            self._tool_done.add(tool_id)
            out.append(
                ToolCallResultEvent(
                    messageId=new_id("cm_tool_"),
                    toolCallId=tool_id,
                    content=text[:TOOL_RESULT_WIRE_LIMIT],
                )
            )
            if text:
                out.extend(
                    extract_bacmap_cards(name, text, can_confirm=self._can_confirm)
                )
        return out

    def _close_open_tools(self) -> list[AgUiEvent]:
        out: list[AgUiEvent] = []
        for tool_id in self._tool_order:
            if tool_id not in self._tool_ended:
                self._tool_ended.add(tool_id)
                out.append(ToolCallEndEvent(toolCallId=tool_id))
        return out

    def close(self) -> list[AgUiEvent]:
        return [
            *self._close_open_tools(),
            *self._close_thinking(),
            *self._close_text(),
        ]


_PERM_PATH_KEYS = frozenset(
    {
        "path",
        "paths",
        "file_path",
        "filePath",
        "filename",
        "target",
        "file",
        "files",
        "dir",
        "directory",
        "uri",
        "url",
        "cwd",
        "root",
        "glob",
        "pattern",
        "src",
        "source",
        "input_path",
        "data_path",
    }
)


_PERM_PATH_KEYS_LOWER = frozenset(k.lower() for k in _PERM_PATH_KEYS) | frozenset(
    {
        "filepath",
        "filepaths",
        "file_paths",
        "location",
        "locations",
        "resource",
        "endpoint",
        "folder",
        "document",
    }
)
_PERM_CMD_KEYS_LOWER = frozenset({"command", "cmd", "shell", "script"})
_SENSITIVE_EXACT_DIRS = frozenset({"/etc", "/root", "/proc", "/sys"})
_SENSITIVE_PREFIXES = ("/etc/", "/root/", "/proc/", "/sys/")
_SENSITIVE_SUFFIXES = (".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm", ".db")
_SENSITIVE_NAMES = frozenset({"personal.json", "config.toml", "config.local.yaml"})
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _looks_like_perm_path(token: str) -> bool:
    low = token.lower()
    if (
        token.startswith(("/", "~", "\\"))
        or "://" in token
        or low.startswith("file:")
        or ".." in token
        or _WINDOWS_DRIVE_RE.match(token) is not None
    ):
        return True
    basename = low.replace("\\", "/").rsplit("/", 1)[-1]
    if low.endswith(_SENSITIVE_SUFFIXES) or basename in _SENSITIVE_NAMES:
        return True
    return "/.ssh" in low or low.endswith(".ssh")


_PERM_INPUT_KEYS = ("rawInput", "input", "arguments", "args", "params")


def _record_perm_token(raw_tok: str, out: list[str]) -> None:
    tok = raw_tok.strip("\"'`()[]{}<>,;")
    if not tok:
        return
    if _looks_like_perm_path(tok):
        out.append(tok)
    if "=" in tok:
        for piece in tok.split("=")[1:]:
            rhs = piece.strip("\"'`()[]{}<>,;")
            if rhs and _looks_like_perm_path(rhs):
                out.append(rhs)


def _record_perm_string(text: str, out: list[str], *, force: bool = False) -> None:
    cleaned = text.strip()
    if not cleaned:
        return
    if force:
        out.append(cleaned)
        if "=" in cleaned:
            _record_perm_token(cleaned, out)
    else:
        _record_perm_token(cleaned, out)
    if any(ch.isspace() for ch in cleaned):
        for raw_tok in cleaned.split():
            _record_perm_token(raw_tok, out)


def _collect_perm_values(
    obj: Any, out: list[str], *, depth: int = 0, force_strings: bool = False
) -> None:
    if depth > 6:
        out.append("invalid://permission-depth-exceeded")
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_lower = k.lower() if isinstance(k, str) else ""
            if key_lower in _PERM_CMD_KEYS_LOWER:
                if (isinstance(v, str) and v.strip()) or (
                    isinstance(v, (list, dict)) and v
                ):
                    out.append("invalid://command-not-readonly")
                continue
            is_path_key = force_strings or key_lower in _PERM_PATH_KEYS_LOWER
            if isinstance(v, str):
                _record_perm_string(v, out, force=is_path_key)
            elif isinstance(v, (dict, list)):
                _collect_perm_values(
                    v, out, depth=depth + 1, force_strings=is_path_key
                )
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, str):
                _record_perm_string(item, out, force=force_strings)
            elif isinstance(item, (dict, list)):
                _collect_perm_values(
                    item, out, depth=depth + 1, force_strings=force_strings
                )


def _extract_perm_content(
    content: Any, paths: list[str], *, depth: int = 0
) -> None:
    """Inspect official ACP toolCall.content blocks (diff/terminal/text)."""
    if depth > 6:
        paths.append("invalid://permission-depth-exceeded")
        return
    if isinstance(content, str):
        _record_perm_string(content, paths, force=False)
        return
    if isinstance(content, dict):
        block_type = str(content.get("type") or "").strip().lower()
        if block_type == "terminal" or content.get("terminalId"):
            paths.append("invalid://terminal-not-readonly")
        _collect_perm_values(content, paths, depth=depth)
        return
    if isinstance(content, list):
        for item in content:
            _extract_perm_content(item, paths, depth=depth + 1)
        return
    paths.append("invalid://unsupported-content")


def _extract_source_perm_inputs(source: dict[str, Any], paths: list[str]) -> None:
    title = source.get("title")
    if isinstance(title, str) and title.strip():
        _record_perm_string(title, paths, force=False)
    content = source.get("content")
    if content is not None:
        _extract_perm_content(content, paths)
    locs = source.get("locations")
    if locs is not None:
        if isinstance(locs, str):
            _record_perm_string(locs, paths, force=True)
        elif isinstance(locs, (list, dict)):
            _collect_perm_values(locs, paths, force_strings=True)
        else:
            paths.append("invalid://unsupported-locations")
    for input_key in _PERM_INPUT_KEYS:
        raw_input = source.get(input_key)
        if isinstance(raw_input, str) and raw_input.strip():
            try:
                raw_input = json.loads(raw_input)
            except ValueError:
                # Non-empty unparseable payload under kind=read must fail closed.
                paths.append("invalid://unparseable-raw-input")
                continue
        if isinstance(raw_input, str):
            _record_perm_string(raw_input, paths, force=True)
        elif isinstance(raw_input, list):
            _collect_perm_values(raw_input, paths, force_strings=True)
        elif isinstance(raw_input, dict):
            _collect_perm_values(raw_input, paths)


def _extract_source_direct_keys(source: dict[str, Any], paths: list[str]) -> None:
    for key, val in source.items():
        if not isinstance(key, str):
            continue
        key_lower = key.lower()
        if key_lower in _PERM_CMD_KEYS_LOWER:
            if (isinstance(val, str) and val.strip()) or (
                isinstance(val, (list, dict)) and val
            ):
                paths.append("invalid://command-not-readonly")
            continue
        if key_lower == "locations" or key_lower not in _PERM_PATH_KEYS_LOWER:
            continue
        if isinstance(val, str):
            _record_perm_string(val, paths, force=True)
        elif isinstance(val, (list, dict)):
            _collect_perm_values(val, paths, force_strings=True)
        elif val is not None:
            paths.append("invalid://unsupported-path-value")


def _extract_permission_paths(params: dict[str, Any], tool: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for source in (tool, params):
        _extract_source_perm_inputs(source, paths)
        _extract_source_direct_keys(source, paths)
    return paths


def _normalize_permission_path(raw: str) -> Path | None:
    from urllib.parse import unquote, urlsplit

    if "\x00" in raw:
        return None
    if "://" in raw or raw.lower().startswith("file:"):
        parsed = urlsplit(raw)
        if parsed.scheme.lower() != "file":
            return None
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        decoded = unquote(parsed.path)
        if not decoded or "\x00" in decoded:
            return None
        return Path(decoded)
    return Path(raw).expanduser()


def _read_paths_allowed(paths: list[str], workdir: Path | None) -> bool:
    if not paths:
        return True
    root = workdir.resolve() if workdir is not None else None
    for raw in paths:
        candidate = _normalize_permission_path(raw)
        if candidate is None:
            return False
        if not candidate.is_absolute() and root is not None:
            candidate = root / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            return False
        s_path = str(resolved)
        lower_path = s_path.lower()
        if (
            s_path in _SENSITIVE_EXACT_DIRS
            or s_path.startswith(_SENSITIVE_PREFIXES)
            or "/.ssh/" in s_path
            or s_path.endswith("/.ssh")
            or lower_path.endswith(_SENSITIVE_SUFFIXES)
            or resolved.name.lower() in _SENSITIVE_NAMES
        ):
            return False
        if root is not None and not resolved.is_relative_to(root):
            return False
    return True


def _decide_permission(
    params: Any,
    auto_approve: bool,
    *,
    workdir: Path | None = None,
) -> dict[str, Any]:
    """权限裁决：只有显式只读操作（且不越界宿主路径）或 auto_approve 才放行，其余默认拒绝。

    工具标题含 "bacmap" 不再视为只读（标题可被外部 Agent 伪造/含写工具）。
    ``auto_approve=True`` 时选第一个 allow_* 选项；没有可用选项时取消。
    """
    if not isinstance(params, dict):
        return {"outcome": {"outcome": "cancelled"}}
    raw_options = params.get("options")
    options = (
        [o for o in raw_options if isinstance(o, dict)]
        if isinstance(raw_options, list)
        else []
    )
    raw_tool = params.get("toolCall")
    tool = raw_tool if isinstance(raw_tool, dict) else {}
    kind = str(tool.get("kind") or params.get("kind") or "")

    allow = next(
        (o for o in options if str(o.get("kind", "")).startswith("allow")),
        None,
    )
    reject = next(
        (
            o
            for o in options
            if str(o.get("kind", "")).startswith(("reject", "cancel"))
        ),
        None,
    )
    paths = _extract_permission_paths(params, tool)
    readonly = kind == "read" and _read_paths_allowed(paths, workdir)
    granted = auto_approve or readonly
    # 默认拒绝：绝不回退到 allow；缺少 reject/cancel 时显式取消。
    chosen = (allow if allow is not None else reject) if granted else reject
    if chosen is None:
        return {"outcome": {"outcome": "cancelled"}}
    return {
        "outcome": {
            "outcome": "selected",
            "optionId": chosen.get("optionId") or chosen.get("id") or "",
        }
    }


# ---- stdio 持久子进程 -----------------------------------------------------------


class _AcpProcess:
    """一个长驻 ACP stdio 子进程 + 其 acp 会话。"""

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
        self.acp_session_id = ""
        self.broken = False
        self.retryable_transport_failure = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._next_id = 0

    def _alloc_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def start(self, auto_approve: bool) -> None:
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
        try:
            await self._roundtrip(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "bacmap", "version": __version__},
                    "clientCapabilities": {},
                },
                auto_approve,
            )
            result = await self._roundtrip(
                "session/new",
                {"cwd": str(self.cwd), "mcpServers": []},
                auto_approve,
            )
            self.acp_session_id = str(result.get("sessionId") or "")
        except BaseException:
            await self.kill()
            raise

    # ---- wire 读写 ---------------------------------------------------------------

    async def _write(
        self, payload: dict[str, Any], *, drain_timeout: float = _DRAIN_TIMEOUT
    ) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("ACP 子进程未启动")
        self.proc.stdin.write(json.dumps(payload).encode() + b"\n")
        await asyncio.wait_for(self.proc.stdin.drain(), timeout=drain_timeout)

    async def _readline(self) -> dict[str, Any] | None:
        if self.proc is None or self.proc.stdout is None:
            raise RuntimeError("ACP 子进程未启动")
        try:
            line = await self.proc.stdout.readline()
        except (ValueError, asyncio.LimitOverrunError) as exc:
            self.broken = True
            raise RuntimeError("外部智能体单行输出超过 16 MiB 上限") from exc
        if not line:
            return None
        try:
            msg = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            return {}
        return msg if isinstance(msg, dict) else {}

    async def _answer_server_request(
        self, msg: dict[str, Any], auto_approve: bool
    ) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        if method == "session/request_permission":
            result = _decide_permission(
                msg.get("params") or {}, auto_approve, workdir=self.cwd
            )
            await self._write({"jsonrpc": "2.0", "id": req_id, "result": result})
        else:
            await self._write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"method not found: {method}"},
                }
            )

    async def _roundtrip(
        self, method: str, params: dict[str, Any], auto_approve: bool
    ) -> dict[str, Any]:
        """握手期请求-响应：读到匹配 id 的响应为止（总时限，不逐行重置）。"""
        req_id = self._alloc_id()
        await self._write(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _HANDSHAKE_TIMEOUT
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"ACP {method} 握手超时")
            try:
                msg = await asyncio.wait_for(
                    self._readline(), timeout=remaining
                )
            except TimeoutError as exc:
                raise TimeoutError(f"ACP {method} 握手超时") from exc
            if msg is None:
                raise RuntimeError(f"ACP 子进程在 {method} 期间退出")
            if "id" in msg and "method" in msg:
                await self._answer_server_request(msg, auto_approve)
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"ACP {method} 失败: {msg['error']}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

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
        proc = self.proc
        self.proc = None
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        same_loop = (
            running_loop is not None
            and (self._loop is None or self._loop is running_loop)
        )
        if same_loop and proc is not None and proc.stdin is not None:
            with contextlib.suppress(OSError, RuntimeError):
                proc.stdin.close()
        self._signal_process_group(proc)
        if proc is None or not same_loop:
            return
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError, ProcessLookupError):
                await asyncio.wait_for(proc.wait(), timeout=5.0)
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            with contextlib.suppress(OSError, RuntimeError):
                transport.close()
        await asyncio.sleep(0)


class _PoolEntry:
    def __init__(self, process: _AcpProcess) -> None:
        self.process = process
        self.lock = asyncio.Lock()
        self.last_used = time.monotonic()


_ACP_POOL: dict[tuple[str, str, Any], _PoolEntry] = {}
_ACP_POOL_LOCKS: dict[tuple[str, str, Any], asyncio.Lock] = {}


def _cleanup_acp_pool_lock(key: tuple[str, str, Any]) -> None:
    lock = _ACP_POOL_LOCKS.get(key)
    if lock is not None and not lock.locked() and key not in _ACP_POOL:
        _ACP_POOL_LOCKS.pop(key, None)


async def _evict_acp_pool(exclude_key: tuple[str, str, Any] | None = None) -> None:
    """Evict dead, idle-TTL-expired, or excess pooled ACP processes."""
    now = time.monotonic()
    loop = asyncio.get_running_loop()
    doomed: list[tuple[tuple[str, str, Any], _PoolEntry]] = []
    for key, entry in list(_ACP_POOL.items()):
        if key == exclude_key:
            continue
        is_closed = getattr(key[2], "is_closed", None)
        if callable(is_closed) and is_closed():
            popped = _ACP_POOL.pop(key, None)
            if popped is not None:
                doomed.append((key, popped))
            continue
        if key[2] is not loop or entry.lock.locked():
            continue
        if (
            entry.process.broken
            or _proc_dead(entry.process.proc)
            or (now - entry.last_used) > _POOL_IDLE_TTL_S
        ):
            popped = _ACP_POOL.pop(key, None)
            if popped is not None:
                doomed.append((key, popped))
    if len(_ACP_POOL) >= _POOL_MAX_SIZE:
        candidates = [
            (entry.last_used, key, entry)
            for key, entry in list(_ACP_POOL.items())
            if key != exclude_key and key[2] is loop and not entry.lock.locked()
        ]
        candidates.sort(key=lambda item: item[0])
        excess = len(_ACP_POOL) - _POOL_MAX_SIZE + 1
        for _ts, key, _entry in candidates[:excess]:
            popped = _ACP_POOL.pop(key, None)
            if popped is not None:
                doomed.append((key, popped))
    for key, entry in doomed:
        _cleanup_acp_pool_lock(key)
        await entry.process.kill()


def _kill_pending_pools_sync() -> None:
    """Best-effort last-resort cleanup when the process exits without shutdown hook."""
    for entry in list(_ACP_POOL.values()):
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


def _acp_pool_lock(key: tuple[str, str, Any]) -> asyncio.Lock:
    lock = _ACP_POOL_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _ACP_POOL_LOCKS[key] = lock
    return lock


async def aclose_acp_session(backend_id: str = "", session_id: str = "") -> None:
    """按会话回收 ACP 子进程（kill+wait，须在拥有进程的循环内 await）。"""
    doomed = [
        key
        for key in _ACP_POOL
        if (not backend_id or key[0] == backend_id) and key[1] == session_id
    ]
    for key in doomed:
        entry = _ACP_POOL.pop(key, None)
        _ACP_POOL_LOCKS.pop(key, None)
        if entry is not None:
            await entry.process.kill()


async def reap_acp_pool() -> None:
    """kill 并 await 全部池化 ACP 子进程（测试拆除与服务关停用）。

    与 pi_rpc.reap_pi_pool 同理：不收割会在事件循环关闭后产生
    "Event loop is closed" 的 GC 告警并可能孤儿化外部 Agent 进程。
    """
    entries = list(_ACP_POOL.items())
    _ACP_POOL.clear()
    _ACP_POOL_LOCKS.clear()
    for _key, entry in entries:
        await entry.process.kill()
    if entries:
        await asyncio.sleep(0)


class AcpStdioBackend:
    """ACP stdio 后端：DSH / OpenCode / Hermes / 通用 ACP 代理。"""

    def __init__(self, cfg: ExternalAgentConfig, home: Path) -> None:
        self._cfg = cfg
        self._home = Path(home)

    @staticmethod
    def _dead(entry: _PoolEntry) -> bool:
        process = entry.process
        proc = process.proc
        if process.broken or _proc_dead(proc):
            return True
        if proc is None:
            return True
        stdout = proc.stdout
        at_eof = getattr(stdout, "at_eof", None)
        return bool(callable(at_eof) and at_eof())

    async def _acquire(
        self, ctx: ChatRunContext
    ) -> tuple[tuple[str, str, Any], _PoolEntry, bool]:
        key = (self._cfg.id, ctx.session_id, asyncio.get_running_loop())
        await _evict_acp_pool(exclude_key=key)
        lock = _acp_pool_lock(key)
        try:
            async with lock:
                entry = _ACP_POOL.get(key)
                if entry is not None and self._dead(entry):
                    _ACP_POOL.pop(key, None)
                    await entry.process.kill()
                    entry = None
                fresh = False
                if entry is None:
                    cmd = resolve_external_command(self._cfg)
                    cwd = resolve_external_workdir(
                        self._home, self._cfg, session_id=ctx.session_id
                    )
                    env = build_external_env(self._cfg, cwd)
                    process = _AcpProcess(cmd, cwd, env=env)
                    await process.start(self._cfg.auto_approve_permissions)
                    entry = _PoolEntry(process)
                    _ACP_POOL[key] = entry
                    fresh = True
                entry.last_used = time.monotonic()
                return key, entry, fresh
        finally:
            _cleanup_acp_pool_lock(key)

    async def _drop_entry(self, key: tuple[str, str, Any], entry: _PoolEntry) -> None:
        if _ACP_POOL.get(key) is entry:
            _ACP_POOL.pop(key, None)
        _cleanup_acp_pool_lock(key)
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
                logger.warning("ACP stdio start failed: %s", exc, exc_info=True)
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
        process: _AcpProcess,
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
        translator = AcpEventTranslator(can_confirm=ctx.actor.can_confirm_plans)
        req_id = process._alloc_id()
        process.retryable_transport_failure = False
        try:
            await process._write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": process.acp_session_id,
                        "prompt": [
                            {
                                "type": "text",
                                "text": format_prompt_with_context(
                                    ctx,
                                    include_history=fresh,
                                    backend_id=self._cfg.id,
                                    max_data_class=ceiling,
                                ),
                            }
                        ],
                    },
                }
            )
        except (BrokenPipeError, ConnectionResetError, TimeoutError, RuntimeError, OSError) as exc:
            logger.warning("ACP stdin write failed: %s", exc)
            process.retryable_transport_failure = not isinstance(exc, TimeoutError)
            await process.kill()
            detail = sanitize_error_message(str(exc), fallback=type(exc).__name__)
            yield RunErrorEvent(message=f"ACP 进程不可用: {detail}")
            return
        done = False
        events = self._read_prompt_events(process, req_id, translator, ctx)
        try:
            async for event in events:
                if isinstance(event, (RunFinishedEvent, RunErrorEvent)):
                    done = True
                yield event
        finally:
            await events.aclose()
            if not done:
                try:
                    with contextlib.suppress(
                        BrokenPipeError, ConnectionResetError, TimeoutError, RuntimeError, OSError
                    ):
                        await process._write(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/cancel",
                                "params": {"sessionId": process.acp_session_id},
                            },
                            drain_timeout=_CANCEL_DRAIN_TIMEOUT,
                        )
                    await asyncio.sleep(0.05)
                finally:
                    await process.kill()

    async def _read_prompt_events(  # noqa: C901 — ACP JSON-RPC dispatch loop
        self,
        process: _AcpProcess,
        req_id: int,
        translator: AcpEventTranslator,
        ctx: ChatRunContext | None = None,
    ) -> AsyncGenerator[AgUiEvent, None]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PROMPT_TIMEOUT
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                process.broken = True
                process.retryable_transport_failure = False
                for ev in translator.close():
                    yield ev
                yield RunErrorEvent(message="外部智能体响应超时", code="timeout")
                return
            try:
                msg = await asyncio.wait_for(
                    process._readline(), timeout=remaining
                )
            except TimeoutError:
                process.broken = True
                process.retryable_transport_failure = False
                for ev in translator.close():
                    yield ev
                yield RunErrorEvent(message="外部智能体响应超时", code="timeout")
                return
            except RuntimeError as exc:
                process.broken = True
                process.retryable_transport_failure = False
                for ev in translator.close():
                    yield ev
                yield RunErrorEvent(
                    message=sanitize_error_message(str(exc), fallback="外部智能体输出异常")
                )
                return
            if msg is None:
                # 子进程死亡/关闭 stdout：标记并从池中剔除（run_stream finally）
                process.broken = True
                process.retryable_transport_failure = True
                for ev in translator.close():
                    yield ev
                yield RunErrorEvent(message="外部智能体进程意外退出")
                return
            if "id" in msg and "method" in msg:
                try:
                    await process._answer_server_request(
                        msg, self._cfg.auto_approve_permissions
                    )
                except (
                    BrokenPipeError,
                    ConnectionResetError,
                    TimeoutError,
                    RuntimeError,
                    OSError,
                ) as exc:
                    process.broken = True
                    detail = sanitize_error_message(str(exc), fallback=type(exc).__name__)
                    for ev in translator.close():
                        yield ev
                    yield RunErrorEvent(message=f"ACP 进程不可用: {detail}")
                    return
                continue
            method = str(msg.get("method") or "")
            if method == "session/update":
                params = msg.get("params")
                if not isinstance(params, dict):
                    continue
                update = params.get("update") or params
                if isinstance(update, dict):
                    for event in translator.translate(update):
                        yield event
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    process.broken = True
                    error = msg["error"]
                    note = (
                        error.get("message", str(error))
                        if isinstance(error, dict)
                        else str(error)
                    )
                    for ev in translator.close():
                        yield ev
                    yield RunErrorEvent(
                        message=f"ACP prompt 失败: {sanitize_error_message(note)}"
                    )
                    return
                for event in translator.close():
                    yield event
                if ctx is not None:
                    yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
                return


# ---- HTTP+SSE 后端 ---------------------------------------------------------------


class AcpHttpBackend:
    """回环 ACP HTTP+SSE 后端（``dsh --profile acp serve`` 等）。"""

    def __init__(
        self,
        cfg: ExternalAgentConfig,
        home: Path,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        from urllib.parse import urlsplit, urlunsplit

        self._cfg = cfg
        self._home = Path(home)
        parts = urlsplit(cfg.url)
        base_path = parts.path.rstrip("/")
        post_path = base_path if base_path.endswith("/acp") else f"{base_path}/acp"
        stream_path = f"{post_path}/stream"
        self._post_url = urlunsplit(
            (parts.scheme, parts.netloc, post_path, parts.query, "")
        )
        self._stream_url = urlunsplit(
            (parts.scheme, parts.netloc, stream_path, parts.query, "")
        )
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._cfg.api_key_env:
            import os

            token = os.environ.get(self._cfg.api_key_env, "")
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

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
        try:
            workdir = resolve_external_workdir(
                self._home, self._cfg, session_id=ctx.session_id
            )
        except ValueError as exc:
            yield RunErrorEvent(message=f"外部后端配置无效: {exc}")
            return
        timeout = httpx.Timeout(300.0, connect=10.0)
        async with httpx.AsyncClient(
            timeout=timeout,
            transport=self._transport,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            stream = self._run_http(ctx, client, workdir)
            try:
                async for event in stream:
                    yield event
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                logger.warning("ACP HTTP error: %s", exc)
                detail = sanitize_error_message(str(exc), fallback=type(exc).__name__)
                yield RunErrorEvent(message=f"外部后端 HTTP 错误: {detail}")
            finally:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        stream.aclose(), timeout=_CLEANUP_TIMEOUT
                    )

    async def _run_http(
        self,
        ctx: ChatRunContext,
        client: httpx.AsyncClient,
        workdir: Path,
    ) -> AsyncGenerator[AgUiEvent, None]:
        conn_id = ""
        try:
            init_resp = await client.post(
                self._post_url,
                headers=self._headers(),
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": 1,
                        "clientInfo": {"name": "bacmap", "version": __version__},
                        "clientCapabilities": {},
                    },
                },
            )
            init_resp.raise_for_status()
            conn_id = init_resp.headers.get("acp-connection-id", "")
            if init_resp.content:
                try:
                    init_body = init_resp.json()
                except ValueError:
                    init_body = None
                if isinstance(init_body, dict) and "error" in init_body:
                    err = init_body["error"]
                    note = (
                        err.get("message", str(err))
                        if isinstance(err, dict)
                        else str(err)
                    )
                    yield RunErrorEvent(
                        message=f"ACP initialize 失败: {sanitize_error_message(note)}"
                    )
                    return
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            logger.warning("ACP initialize HTTP error: %s", exc)
            detail = sanitize_error_message(str(exc), fallback=type(exc).__name__)
            yield RunErrorEvent(message=f"ACP initialize 失败: {detail}")
            return

        headers = self._headers()
        if conn_id:
            headers["Acp-Connection-Id"] = conn_id
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=_QUEUE_MAXSIZE
        )
        stream_ready = asyncio.Event()
        stream_errors: list[str] = []
        stream_task = asyncio.create_task(
            self._pump_stream(
                client, headers, queue, stream_ready, stream_errors
            )
        )
        session_stream = self._run_session(
            ctx, client, headers, queue, workdir, stream_ready, stream_errors
        )
        try:
            try:
                async for event in session_stream:
                    yield event
            finally:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        session_stream.aclose(), timeout=_CLEANUP_TIMEOUT
                    )
        finally:
            stream_task.cancel()
            with contextlib.suppress(
                asyncio.CancelledError, Exception
            ):
                await asyncio.wait_for(stream_task, timeout=_CLEANUP_TIMEOUT)
            try:
                await asyncio.wait_for(
                    client.delete(
                        self._post_url,
                        headers=headers,
                        timeout=httpx.Timeout(
                            _CLEANUP_TIMEOUT, connect=_CLEANUP_TIMEOUT
                        ),
                    ),
                    timeout=_CLEANUP_TIMEOUT,
                )
            except Exception as exc:
                logger.debug("ACP HTTP session DELETE failed: %s", exc)

    @staticmethod
    async def _flush_sse_frame(
        data_lines: list[str],
        queue: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        if not data_lines:
            return
        payload = "\n".join(data_lines).strip()
        data_lines.clear()
        if not payload:
            return
        try:
            msg = json.loads(payload)
        except ValueError:
            return
        if isinstance(msg, dict):
            await queue.put(msg)

    async def _pump_stream(  # noqa: C901 — byte-bounded SSE line/frame state machine
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        queue: asyncio.Queue[dict[str, Any] | None],
        ready: asyncio.Event,
        errors: list[str],
    ) -> None:
        data_lines: list[str] = []
        frame_bytes = 0
        line_buf = bytearray()
        limit = _SUBPROCESS_STREAM_LIMIT

        async def _consume_line(raw_line: bytes) -> bool:
            nonlocal frame_bytes
            if raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            line = raw_line.decode("utf-8", errors="replace")
            if line == "":
                await self._flush_sse_frame(data_lines, queue)
                frame_bytes = 0
                return True
            if line.startswith(":"):
                return True
            if line.startswith("data:"):
                chunk = line[5:]
                if chunk.startswith(" "):
                    chunk = chunk[1:]
                frame_bytes += len(chunk.encode("utf-8"))
                if frame_bytes > limit:
                    errors.append("外部智能体 SSE 帧超过大小上限")
                    return False
                data_lines.append(chunk)
            return True

        eof_sent = False
        try:
            async with client.stream(
                "GET", self._stream_url, headers=headers
            ) as resp:
                resp.raise_for_status()
                ready.set()
                async for piece in resp.aiter_bytes():
                    if not piece:
                        continue
                    start = 0
                    while True:
                        nl = piece.find(b"\n", start)
                        if nl == -1:
                            tail = piece[start:]
                            if len(line_buf) + len(tail) > limit:
                                errors.append("外部智能体 SSE 单行超过大小上限")
                                return
                            line_buf.extend(tail)
                            break
                        seg = piece[start:nl]
                        if len(line_buf) + len(seg) > limit:
                            errors.append("外部智能体 SSE 单行超过大小上限")
                            return
                        line_buf.extend(seg)
                        raw_line = bytes(line_buf)
                        line_buf.clear()
                        if not await _consume_line(raw_line):
                            return
                        start = nl + 1
                if line_buf:
                    if not await _consume_line(bytes(line_buf)):
                        return
                    line_buf.clear()
                await self._flush_sse_frame(data_lines, queue)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            logger.debug("ACP HTTP SSE stream failed: %s", exc)
            errors.append(
                sanitize_error_message(str(exc), fallback=type(exc).__name__)
            )
            await queue.put(None)
            eof_sent = True
        else:
            await queue.put(None)
            eof_sent = True
        finally:
            ready.set()
            if not eof_sent:
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        queue.put_nowait(None)

    async def _post_rpc(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        req_id: int,
        method: str,
        params: dict[str, Any],
    ) -> None:
        resp = await client.post(
            self._post_url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
        )
        resp.raise_for_status()

    async def _post_response(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        req_id: Any,
        *,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result or {}
        resp = await client.post(self._post_url, headers=headers, json=payload)
        resp.raise_for_status()

    async def _answer_http_server_request(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        msg: dict[str, Any],
        *,
        workdir: Path | None = None,
    ) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        if method == "session/request_permission":
            result = _decide_permission(
                msg.get("params") or {},
                self._cfg.auto_approve_permissions,
                workdir=workdir,
            )
            await self._post_response(client, headers, req_id, result=result)
            return
        await self._post_response(
            client,
            headers,
            req_id,
            error={"code": -32601, "message": f"method not found: {method}"},
        )

    async def _send_cancel(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        session_id: str,
    ) -> None:
        try:
            resp = await asyncio.wait_for(
                client.post(
                    self._post_url,
                    headers=headers,
                    timeout=httpx.Timeout(
                        _CLEANUP_TIMEOUT, connect=_CLEANUP_TIMEOUT
                    ),
                    json={
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": session_id},
                    },
                ),
                timeout=_CLEANUP_TIMEOUT,
            )
            resp.raise_for_status()
        except Exception as exc:
            logger.warning("ACP HTTP session/cancel failed: %s", exc)

    async def _wait_result(
        self,
        queue: asyncio.Queue[dict[str, Any] | None],
        req_id: int,
        *,
        client: httpx.AsyncClient | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        workdir: Path | None = None,
    ) -> dict[str, Any] | None:
        """握手阶段：总时限内消费 SSE 队列直到 req_id 响应到达。"""
        loop = asyncio.get_running_loop()
        limit = _HANDSHAKE_TIMEOUT if timeout is None else timeout
        deadline = loop.time() + limit
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=remaining)
            except TimeoutError:
                return None
            if msg is None:
                return None
            if "id" in msg and "method" in msg:
                if client is not None and headers is not None:
                    try:
                        await self._answer_http_server_request(
                            client, headers, msg, workdir=workdir
                        )
                    except (httpx.HTTPError, httpx.InvalidURL):
                        return None
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    return None
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    async def _run_session(
        self,
        ctx: ChatRunContext,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        queue: asyncio.Queue[dict[str, Any] | None],
        workdir: Path,
        stream_ready: asyncio.Event | None = None,
        stream_errors: list[str] | None = None,
    ) -> AsyncGenerator[AgUiEvent, None]:
        if stream_ready is not None:
            try:
                await asyncio.wait_for(
                    stream_ready.wait(), timeout=_HANDSHAKE_TIMEOUT
                )
            except TimeoutError:
                yield RunErrorEvent(message="ACP SSE 流连接超时")
                return
        if stream_errors:
            yield RunErrorEvent(message=f"外部后端 SSE 错误: {stream_errors[0]}")
            return
        try:
            await self._post_rpc(
                client, headers, 2, "session/new",
                {"cwd": str(workdir), "mcpServers": []},
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            detail = sanitize_error_message(str(exc), fallback=type(exc).__name__)
            yield RunErrorEvent(message=f"ACP session/new 失败: {detail}")
            return
        result = await self._wait_result(
            queue, 2, client=client, headers=headers, workdir=workdir
        )
        acp_session_id = str((result or {}).get("sessionId") or "")
        if not acp_session_id:
            if stream_errors:
                yield RunErrorEvent(message=f"外部后端 SSE 错误: {stream_errors[0]}")
            else:
                yield RunErrorEvent(message="ACP session/new 未返回 sessionId")
            return

        try:
            ceiling = enforce_external_policy(
                ctx, home=self._home, backend_id=self._cfg.id
            )
        except DataClassViolationError as exc:
            yield RunErrorEvent(message=str(exc), code="data_policy")
            return
        try:
            await self._post_rpc(
                client, headers, 3, "session/prompt",
                {
                    "sessionId": acp_session_id,
                    "prompt": [
                        {
                            "type": "text",
                            "text": format_prompt_with_context(
                                ctx,
                                include_history=True,
                                backend_id=self._cfg.id,
                                max_data_class=ceiling,
                            ),
                        }
                    ],
                },
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            detail = sanitize_error_message(str(exc), fallback=type(exc).__name__)
            yield RunErrorEvent(message=f"ACP session/prompt 失败: {detail}")
            return

        translator = AcpEventTranslator(can_confirm=ctx.actor.can_confirm_plans)
        events = self._stream_prompt_events(
            client,
            headers,
            acp_session_id,
            queue,
            3,
            translator,
            ctx,
            workdir=workdir,
        )
        done = False
        try:
            async for event in events:
                if isinstance(event, (RunFinishedEvent, RunErrorEvent)):
                    done = True
                yield event
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    events.aclose(), timeout=_CLEANUP_TIMEOUT
                )
            if not done:
                await self._send_cancel(client, headers, acp_session_id)

    async def _stream_prompt_events(  # noqa: C901 — SSE/JSON-RPC 事件循环集中处理
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        acp_session_id: str,
        queue: asyncio.Queue[dict[str, Any] | None],
        req_id: int,
        translator: AcpEventTranslator,
        ctx: ChatRunContext,
        *,
        workdir: Path | None = None,
    ) -> AsyncGenerator[AgUiEvent, None]:
        """消费 SSE 队列：翻译 update、应答服务器请求，直到 prompt 响应。"""
        del acp_session_id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PROMPT_TIMEOUT
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                for ev in translator.close():
                    yield ev
                yield RunErrorEvent(message="外部后端响应超时")
                return
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=remaining)
            except TimeoutError:
                for ev in translator.close():
                    yield ev
                yield RunErrorEvent(message="外部后端响应超时")
                return
            if msg is None:
                for ev in translator.close():
                    yield ev
                yield RunErrorEvent(message="外部后端 SSE 流中断")
                return
            if "id" in msg and "method" in msg:
                try:
                    await self._answer_http_server_request(
                        client, headers, msg, workdir=workdir
                    )
                except (httpx.HTTPError, httpx.InvalidURL) as exc:
                    detail = sanitize_error_message(str(exc), fallback=type(exc).__name__)
                    for ev in translator.close():
                        yield ev
                    yield RunErrorEvent(message=f"外部后端 HTTP 错误: {detail}")
                    return
                continue
            method = str(msg.get("method") or "")
            if method == "session/update":
                params = msg.get("params")
                if not isinstance(params, dict):
                    continue
                update = params.get("update") or params
                if isinstance(update, dict):
                    for event in translator.translate(update):
                        yield event
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    err = msg["error"]
                    note = (
                        err.get("message", str(err))
                        if isinstance(err, dict)
                        else str(err)
                    )
                    for event in translator.close():
                        yield event
                    yield RunErrorEvent(
                        message=f"ACP prompt 失败: {sanitize_error_message(note)}"
                    )
                    return
                for event in translator.close():
                    yield event
                yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
                return
