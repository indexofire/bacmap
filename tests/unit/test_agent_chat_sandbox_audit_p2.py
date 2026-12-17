"""Regression tests for audit findings 10 (chat layer) and 11 (sandbox/roles).

Covers P1/P2/P3 fixes that remain after the earlier P0 chat-layer work.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from bacmap.agent import harnesses, roledef
from bacmap.agent.chat.agui import (
    CustomEvent,
    RunErrorEvent,
    RunFinishedEvent,
    TextMessageContentEvent,
)
from bacmap.agent.chat.config import ExternalAgentConfig, WebChatConfig
from bacmap.agent.chat.external import extract_bacmap_cards
from bacmap.agent.chat.service import ChatOrchestrator, _RunCollector
from bacmap.agent.chat.types import ChatActor, ChatRunContext
from bacmap.agent.interpret import bounded_summary_json, generate_interpretation
from bacmap.agent.planner import PlannerConstraints, build_prompt, recent_run_summaries
from bacmap.agent.sandbox import (
    PodmanRunner,
    SandboxExecutor,
    SandboxResult,
    SandboxSpec,
    _podman_cgroup_fallback_needed,
)
from bacmap.agent.sandbox.access import build_access
from bacmap.store.chat import ChatStore
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.spec import TaskType


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr(
        "bacmap.agent.sandbox._verify_local_image", lambda runner, spec: None
    )


def _actor(**overrides: Any) -> ChatActor:
    base: dict[str, Any] = {
        "user_id": "u_admin",
        "username": "admin",
        "role": "admin",
        "can_read_all": True,
        "can_confirm_plans": True,
        "is_admin": True,
    }
    base.update(overrides)
    return ChatActor(**base)


def _ctx(session_id: str = "cs_ext", message: str = "你好", **overrides: Any) -> ChatRunContext:
    base: dict[str, Any] = {
        "session_id": session_id,
        "thread_id": session_id,
        "run_id": "run_t",
        "message": message,
        "history": [],
        "actor": _actor(),
        "backend_id": "ext",
    }
    base.update(overrides)
    return ChatRunContext(**base)


async def _collect(backend: Any, ctx: ChatRunContext) -> list[Any]:
    return [event async for event in backend.run_stream(ctx)]


async def _reap() -> None:
    from bacmap.agent.chat.acp import reap_acp_pool
    from bacmap.agent.chat.pi_rpc import reap_pi_pool

    await reap_acp_pool()
    await reap_pi_pool()


def _run(coro: Any) -> Any:
    async def _main() -> Any:
        try:
            return await coro
        finally:
            await _reap()

    return asyncio.run(_main())


def _write(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def _types(events: list[Any]) -> list[str]:
    return [event.type for event in events]


def _text(events: list[Any]) -> str:
    return "".join(
        event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"
    )


def _pid_dead(pid: int) -> bool:
    deadline = time.time() + 2.0
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        if stat.is_file():
            try:
                fields = stat.read_text(encoding="utf-8").split()
                if len(fields) > 2 and fields[2] == "Z":
                    return True
            except OSError:
                return True
        time.sleep(0.02)
    return False


# ---- Report 10: chat layer -----------------------------------------------------


class TestAcpLifecycle:
    def test_start_failure_kills_spawned_child(self, tmp_path: Path, monkeypatch):
        import bacmap.agent.chat.acp as acp_mod
        from bacmap.agent.chat.acp import AcpStdioBackend

        monkeypatch.setattr(acp_mod, "_HANDSHAKE_TIMEOUT", 0.4)
        pid_file = tmp_path / "pid.txt"
        script = _write(
            tmp_path / "hang.py",
            "import os, sys, time\n"
            "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "time.sleep(60)\n",
        )
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script), str(pid_file)],
        )

        async def go():
            return await _collect(AcpStdioBackend(cfg, tmp_path), _ctx())

        events = _run(go())
        assert _types(events)[-1] == "RUN_ERROR"
        pid = int(pid_file.read_text(encoding="utf-8"))
        assert _pid_dead(pid)

    def test_concurrent_runs_share_one_process(self, tmp_path: Path):
        from bacmap.agent.chat.acp import AcpStdioBackend

        starts = tmp_path / "starts.log"
        script = _write(
            tmp_path / "acp_slow.py",
            r'''
import json, os, sys, time
starts = sys.argv[1]

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

with open(starts, "a") as fh:
    fh.write(f"{os.getpid()}\n")
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        time.sleep(0.05)
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        time.sleep(0.05)
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": "ok"}}}})
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
''',
        )
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script), str(starts)],
        )

        async def go():
            backend = AcpStdioBackend(cfg, tmp_path)
            return await asyncio.gather(
                _collect(backend, _ctx()),
                _collect(backend, _ctx(message="second")),
            )

        first, second = _run(go())
        assert _types(first)[-1] == "RUN_FINISHED"
        assert _types(second)[-1] == "RUN_FINISHED"
        assert _text(first) == "ok" and _text(second) == "ok"
        assert len(starts.read_text(encoding="utf-8").splitlines()) == 1

    def test_large_stderr_does_not_deadlock(self, tmp_path: Path):
        from bacmap.agent.chat.acp import AcpStdioBackend

        script = _write(
            tmp_path / "acp_stderr.py",
            r'''
import json, sys
sys.stderr.write("x" * 300000)
sys.stderr.flush()

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
''',
        )
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script)],
        )

        async def go():
            return await _collect(AcpStdioBackend(cfg, tmp_path), _ctx())

        events = _run(go())
        assert _types(events)[-1] == "RUN_FINISHED"


class TestAcpHttp:
    def test_answers_permission_requests_in_handshake_and_prompt(self, tmp_path: Path):
        import httpx

        from bacmap.agent.chat.acp import AcpHttpBackend

        lines: list[str] = []

        def sse(obj: dict[str, Any]) -> None:
            lines.append(f"data: {json.dumps(obj)}")

        sse(
            {
                "jsonrpc": "2.0",
                "id": 9001,
                "method": "session/request_permission",
                "params": {
                    "options": [
                        {"optionId": "a1", "kind": "allow_once"},
                        {"optionId": "r1", "kind": "reject_once"},
                    ],
                    "toolCall": {"title": "bash rm -rf", "kind": "execute"},
                },
            }
        )
        sse({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "hs"}})
        sse(
            {
                "jsonrpc": "2.0",
                "id": 9002,
                "method": "session/request_permission",
                "params": {
                    "options": [
                        {"optionId": "a2", "kind": "allow_once"},
                        {"optionId": "r2", "kind": "reject_once"},
                    ],
                    "toolCall": {"title": "read", "kind": "read"},
                },
            }
        )
        sse(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "HTTP 回复"},
                    }
                },
            }
        )
        sse({"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}})
        body = "\n\n".join(lines) + "\n\n"
        responses: dict[Any, dict[str, Any]] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/acp":
                payload = json.loads(request.content)
                if "method" not in payload and "id" in payload:
                    responses[payload["id"]] = payload
                    return httpx.Response(202)
                if payload.get("method") == "initialize":
                    return httpx.Response(
                        200,
                        json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
                        headers={"Acp-Connection-Id": "conn-1"},
                    )
                return httpx.Response(202)
            if request.method == "GET" and request.url.path == "/acp/stream":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=body.encode(),
                )
            if request.method == "DELETE":
                return httpx.Response(200)
            return httpx.Response(404)

        cfg = ExternalAgentConfig(
            id="dsh", name="DSH", protocol="dsh", url="http://127.0.0.1:3080/"
        )

        async def go():
            backend = AcpHttpBackend(cfg, tmp_path, transport=httpx.MockTransport(handler))
            return await _collect(backend, _ctx())

        events = _run(go())
        assert _types(events)[-1] == "RUN_FINISHED"
        assert "HTTP 回复" in _text(events)
        assert responses[9001]["result"]["outcome"]["optionId"] == "r1"
        assert responses[9002]["result"]["outcome"]["optionId"] == "a2"

    def test_generator_close_posts_session_cancel(self, tmp_path: Path):
        import httpx

        from bacmap.agent.chat.acp import AcpHttpBackend

        lines: list[str] = []

        def sse(obj: dict[str, Any]) -> None:
            lines.append(f"data: {json.dumps(obj)}")

        sse({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "hs"}})
        sse(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "partial"},
                    }
                },
            }
        )
        body = "\n\n".join(lines) + "\n\n"
        posts: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/acp":
                payload = json.loads(request.content)
                posts.append(payload)
                if payload.get("method") == "initialize":
                    return httpx.Response(
                        200,
                        json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
                        headers={"Acp-Connection-Id": "conn-1"},
                    )
                return httpx.Response(202)
            if request.method == "GET" and request.url.path == "/acp/stream":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=body.encode(),
                )
            if request.method == "DELETE":
                return httpx.Response(200)
            return httpx.Response(404)

        cfg = ExternalAgentConfig(
            id="dsh", name="DSH", protocol="dsh", url="http://127.0.0.1:3080/"
        )

        async def go():
            backend = AcpHttpBackend(cfg, tmp_path, transport=httpx.MockTransport(handler))
            stream = backend.run_stream(_ctx())
            try:
                async for event in stream:
                    if event.type == "TEXT_MESSAGE_CONTENT":
                        break
            finally:
                await stream.aclose()
            pending = [
                task
                for task in asyncio.all_tasks()
                if task is not asyncio.current_task() and not task.done()
            ]
            assert pending == []

        _run(go())
        assert any(
            post.get("method") == "session/cancel"
            and post.get("params", {}).get("sessionId") == "hs"
            for post in posts
        )


class TestAcpStdioCancellation:
    def test_generator_close_sends_cancel_and_kills(self, tmp_path: Path):
        from bacmap.agent.chat.acp import AcpStdioBackend

        state_file = tmp_path / "state.json"
        script = _write(
            tmp_path / "acp_cancel.py",
            r'''
import json, sys

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": "partial"}}}})
    elif method == "session/cancel":
        json.dump({"cancel": True}, open(sys.argv[1], "w"))
''',
        )
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script), str(state_file)],
        )

        async def go():
            backend = AcpStdioBackend(cfg, tmp_path)
            stream = backend.run_stream(_ctx())
            try:
                async for event in stream:
                    if event.type == "TEXT_MESSAGE_CONTENT":
                        break
            finally:
                await stream.aclose()
            from bacmap.agent.chat.acp import _ACP_POOL

            return [entry for entry in _ACP_POOL.values()]

        entries = _run(go())
        assert json.loads(state_file.read_text(encoding="utf-8")) == {"cancel": True}
        assert all(entry.process.proc is None for entry in entries)


class TestPiLifecycle:
    def test_concurrent_runs_share_one_process(self, tmp_path: Path):
        from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend

        starts = tmp_path / "pi_starts.log"
        script = _write(
            tmp_path / "pi_slow.py",
            r'''
import json, os, sys, time
starts = sys.argv[1]
with open(starts, "a") as fh:
    fh.write(f"{os.getpid()}\n")

def emit(rec):
    sys.stdout.write(json.dumps(rec) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    rec = json.loads(line)
    if rec.get("type") == "prompt":
        time.sleep(0.05)
        emit({"type": "response", "id": rec["id"], "success": True})
        emit({"type": "message_update",
              "assistantMessageEvent": {"type": "text_delta", "delta": "ok"}})
        emit({"type": "agent_end", "willRetry": False})
        emit({"type": "agent_settled"})
''',
        )
        cfg = ExternalAgentConfig(
            id="pi",
            name="Pi",
            protocol="pi-rpc",
            command=[sys.executable, str(script), str(starts)],
        )

        async def go():
            backend = PiRpcExternalBackend(cfg, tmp_path)
            return await asyncio.gather(
                _collect(backend, _ctx()),
                _collect(backend, _ctx(message="second")),
            )

        first, second = _run(go())
        assert _types(first)[-1] == "RUN_FINISHED"
        assert _types(second)[-1] == "RUN_FINISHED"
        assert _text(first) == "ok" and _text(second) == "ok"
        assert len(starts.read_text(encoding="utf-8").splitlines()) == 1

    def test_late_agent_settled_is_not_read_by_next_prompt(self, tmp_path: Path):
        from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend

        script = _write(
            tmp_path / "pi_late.py",
            r'''
import json, sys, time
count = 0

def emit(rec):
    sys.stdout.write(json.dumps(rec) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    rec = json.loads(line)
    if rec.get("type") == "prompt":
        count += 1
        emit({"type": "response", "id": rec["id"], "success": True})
        emit({"type": "message_update",
              "assistantMessageEvent": {"type": "text_delta", "delta": f"reply{count}"}})
        emit({"type": "agent_end", "willRetry": False})
        if count == 1:
            time.sleep(0.4)
            emit({"type": "agent_settled"})
        else:
            emit({"type": "agent_settled"})
''',
        )
        cfg = ExternalAgentConfig(
            id="pi",
            name="Pi",
            protocol="pi-rpc",
            command=[sys.executable, str(script)],
        )

        async def go():
            backend = PiRpcExternalBackend(cfg, tmp_path)
            first = await _collect(backend, _ctx())
            second = await _collect(backend, _ctx(message="second"))
            return first, second

        first, second = _run(go())
        assert _text(first) == "reply1"
        assert _text(second) == "reply2"
        assert _types(second)[-1] == "RUN_FINISHED"

    def test_eof_after_agent_end_is_run_error(self, tmp_path: Path):
        from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend

        script = _write(
            tmp_path / "pi_eof.py",
            r'''
import json, sys
for line in sys.stdin:
    rec = json.loads(line)
    if rec.get("type") == "prompt":
        sys.stdout.write(json.dumps({"type": "response", "id": rec["id"], "success": True}) + "\n")
        sys.stdout.write(json.dumps({"type": "agent_end", "willRetry": False}) + "\n")
        sys.stdout.flush()
        break
''',
        )
        cfg = ExternalAgentConfig(
            id="pi",
            name="Pi",
            protocol="pi-rpc",
            command=[sys.executable, str(script)],
        )

        async def go():
            return await _collect(PiRpcExternalBackend(cfg, tmp_path), _ctx())

        events = _run(go())
        assert _types(events)[-1] == "RUN_ERROR"
        assert "RUN_FINISHED" not in _types(events)

    def test_large_stderr_does_not_deadlock(self, tmp_path: Path):
        from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend

        script = _write(
            tmp_path / "pi_stderr.py",
            r'''
import json, sys
sys.stderr.write("y" * 300000)
sys.stderr.flush()
for line in sys.stdin:
    rec = json.loads(line)
    if rec.get("type") == "prompt":
        sys.stdout.write(json.dumps({"type": "response", "id": rec["id"], "success": True}) + "\n")
        sys.stdout.write(json.dumps({"type": "message_update",
                           "assistantMessageEvent": {"type": "text_delta", "delta": "ok"}}) + "\n")
        sys.stdout.write(json.dumps({"type": "agent_end", "willRetry": False}) + "\n")
        sys.stdout.write(json.dumps({"type": "agent_settled"}) + "\n")
        sys.stdout.flush()
''',
        )
        cfg = ExternalAgentConfig(
            id="pi",
            name="Pi",
            protocol="pi-rpc",
            command=[sys.executable, str(script)],
        )

        async def go():
            return await _collect(PiRpcExternalBackend(cfg, tmp_path), _ctx())

        events = _run(go())
        assert _types(events)[-1] == "RUN_FINISHED"
        assert _text(events) == "ok"


class TestPiCancellation:
    def test_generator_close_sends_abort_and_kills(self, tmp_path: Path):
        from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend

        state_file = tmp_path / "pi_cancel.json"
        script = _write(
            tmp_path / "pi_cancel.py",
            r'''
import json, sys

def emit(rec):
    sys.stdout.write(json.dumps(rec) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    rec = json.loads(line)
    if rec.get("type") == "prompt":
        emit({"type": "response", "id": rec["id"], "success": True})
        emit({"type": "message_update",
              "assistantMessageEvent": {"type": "text_delta", "delta": "partial"}})
    elif rec.get("type") == "abort":
        json.dump({"abort": True}, open(sys.argv[1], "w"))
''',
        )
        cfg = ExternalAgentConfig(
            id="pi",
            name="Pi",
            protocol="pi-rpc",
            command=[sys.executable, str(script), str(state_file)],
        )

        async def go():
            backend = PiRpcExternalBackend(cfg, tmp_path)
            stream = backend.run_stream(_ctx())
            try:
                async for event in stream:
                    if event.type == "TEXT_MESSAGE_CONTENT":
                        break
            finally:
                await stream.aclose()
            from bacmap.agent.chat.pi_rpc import _PI_POOL

            return [entry for entry in _PI_POOL.values()]

        entries = _run(go())
        assert json.loads(state_file.read_text(encoding="utf-8")) == {"abort": True}
        assert all(entry.process.proc is None for entry in entries)


class TestAutoInterpretCursor:
    def test_latest_seq_distinguishes_missing_and_uninitialized_db(self, tmp_path: Path):
        from bacmap.agent.chat.auto_interpret import AutoInterpreter

        (tmp_path / "data").mkdir()
        interp = AutoInterpreter(tmp_path, lambda: None)  # type: ignore[arg-type]
        assert interp._latest_seq() is None
        events_db = tmp_path / "tasks.sqlite"
        events_db.write_bytes(b"")
        assert interp._latest_seq() is None  # corrupt/uninitialized is not "empty"
        log = EventLog(events_db)
        log.append(EventType.TASK_STATE, task_id="t1", payload={"state": "succeeded"})
        assert interp._latest_seq() == 1

    def test_run_loop_sets_cursor_once_events_db_appears(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from bacmap.agent.chat.auto_interpret import AutoInterpreter

        (tmp_path / "data").mkdir()
        interp = AutoInterpreter(tmp_path, lambda: None)  # type: ignore[arg-type]
        interp._poll = 0.02
        scanned: list[int] = []
        monkeypatch.setattr(
            interp,
            "_scan_once",
            lambda cursor: scanned.append(cursor) or cursor,
        )
        interp.start()
        try:
            time.sleep(0.05)
            events_db = tmp_path / "tasks.sqlite"
            EventLog(events_db).append(
                EventType.TASK_STATE,
                task_id="old",
                payload={"state": "succeeded"},
            )
            deadline = time.time() + 1.0
            while time.time() < deadline and not scanned:
                time.sleep(0.02)
        finally:
            interp.stop()
        assert scanned and scanned[0] >= 1


class TestServicePersistence:
    def _orch(self, home: Path, backend: Any) -> ChatOrchestrator:
        engine = SimpleNamespace(home=str(home), db=str(home / "tasks.sqlite"))
        return ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=lambda: backend,
        )

    def test_run_error_persisted_and_default_backend_recorded(self, tmp_path: Path):
        class _Backend:
            async def run_stream(self, ctx: ChatRunContext):
                yield RunErrorEvent(message="boom")

        home = tmp_path / "home"
        home.mkdir()
        orch = self._orch(home, _Backend())
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id, backend_id="")
        events = _run(
            _collect_orch(orch.stream_run(session.session_id, "hi", actor))
        )
        assert _types(events) == ["RUN_ERROR"]
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            messages = store.list_messages(session.session_id, actor.user_id)
        assistant = messages[-1]
        assert assistant.role == "assistant"
        assert "boom" in assistant.content
        assert "[运行错误]" in assistant.content
        assert assistant.backend_id == "builtin"

    def test_generator_close_marks_cancelled_partial(self, tmp_path: Path):
        class _Backend:
            async def run_stream(self, ctx: ChatRunContext):
                yield TextMessageContentEvent(messageId="m1", delta="partial")
                await asyncio.sleep(60)

        home = tmp_path / "home"
        home.mkdir()
        orch = self._orch(home, _Backend())
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)
        sid = session.session_id

        async def go():
            stream = orch.stream_run(sid, "hi", actor)
            try:
                async for event in stream:
                    if event.type == "TEXT_MESSAGE_CONTENT":
                        break
            finally:
                await stream.aclose()

        _run(go())
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            messages = store.list_messages(sid, actor.user_id)
        assistant = messages[-1]
        assert "partial" in assistant.content
        assert "[已取消" in assistant.content

    def test_persist_failure_is_not_silently_swallowed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import bacmap.agent.chat.service as service_mod

        home = tmp_path / "home"
        home.mkdir()
        db = home / "data" / "bacmap.sqlite"
        with ChatStore(db) as store:
            session = store.create_session("u1")
            sid = session.session_id
        collector = _RunCollector(db, sid, "u1")
        collector.collect(TextMessageContentEvent(messageId="m", delta="x"))

        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("disk full")

        monkeypatch.setattr(service_mod.ChatStore, "append_message", _boom)
        with pytest.raises(RuntimeError, match="disk full"):
            collector.persist("builtin")

    def test_external_factory_failure_marks_backend_unavailable(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cfg = WebChatConfig(
            mode="external",
            external=[
                ExternalAgentConfig(
                    id="dsh", name="DSH", protocol="dsh", url="http://127.0.0.1:9/"
                )
            ],
        )

        def _boom(_id: str):
            raise RuntimeError("factory exploded")

        engine = SimpleNamespace(home=str(home), db=str(home / "tasks.sqlite"))
        orch = ChatOrchestrator(home, engine, cfg, external_backend_factory=_boom)
        backends = orch.available_backends(_actor())
        assert len(backends) == 1
        assert backends[0].available is False
        assert "外部后端构造失败" in backends[0].reason
        payload = orch.capabilities_payload(_actor())
        assert payload["backends"][0]["available"] is False

    def test_external_factory_constructed_once_for_resolve(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        cfg = WebChatConfig(
            mode="external",
            external=[
                ExternalAgentConfig(
                    id="dsh", name="DSH", protocol="dsh", url="http://127.0.0.1:9/"
                )
            ],
        )
        calls = 0

        class _Backend:
            async def run_stream(self, ctx: ChatRunContext):
                if False:
                    yield RunFinishedEvent(threadId="t", runId="r")

        def factory(_id: str):
            nonlocal calls
            calls += 1
            return _Backend()

        engine = SimpleNamespace(home=str(home), db=str(home / "tasks.sqlite"))
        orch = ChatOrchestrator(home, engine, cfg, external_backend_factory=factory)
        assert orch._resolve_backend("dsh", _actor()) is not None
        assert calls == 1


async def _collect_orch(stream: Any) -> list[Any]:
    return [event async for event in stream]


class TestExternalCards:
    PLAN: ClassVar[dict[str, Any]] = {
        "plan_id": "plan_ext001",
        "version": 2,
        "plan_hash": "abcdef1234567890",
        "state": "awaiting_confirmation",
        "rationale": "x",
        "tasks": [{"task_type": "analyze", "samples": ["S1"]}],
        "task_ids": [],
        "created_by": "dsh",
    }

    def test_untrusted_tool_name_and_blank_ids_rejected(self):
        assert extract_bacmap_cards("evil_tool", json.dumps(self.PLAN), can_confirm=True) == []
        blank = {**self.PLAN, "plan_id": ""}
        assert extract_bacmap_cards("bacmap_create_plan", json.dumps(blank), can_confirm=True) == []
        assert extract_bacmap_cards(
            "bacmap_task_status", json.dumps({"task_id": ""}), can_confirm=True
        ) == []

    def test_whitelisted_fields_only(self):
        data = {**self.PLAN, "injected": "evil", "short_hash": "fake"}
        events = extract_bacmap_cards("bacmap_create_plan", json.dumps(data), can_confirm=False)
        assert len(events) == 1
        value = events[0].value
        assert "injected" not in value
        assert value["short_hash"] == "abcdef123456"
        assert value["can_confirm"] is False

    def test_collector_checks_task_visibility_before_card_and_link(self, tmp_path: Path):
        db = tmp_path / "data" / "bacmap.sqlite"
        actor = _actor(
            user_id="u_alice",
            username="alice",
            role="user",
            can_read_all=False,
            can_confirm_plans=False,
            is_admin=False,
        )

        class _Engine:
            def get_task(self, tid: str):
                if tid == "t_own":
                    return {"task_id": tid, "submitted_by": "alice"}
                if tid == "t_other":
                    return {"task_id": tid, "submitted_by": "bob"}
                raise KeyError(tid)

        engine = _Engine()
        with ChatStore(db) as store:
            session = store.create_session(actor.user_id)
            sid = session.session_id
        collector = _RunCollector(db, sid, actor.user_id, engine=engine, actor=actor)
        collector.collect(
            CustomEvent(
                name="bacmap.task_ref",
                value={"task_id": "t_other", "state": "running"},
            )
        )
        collector.collect(
            CustomEvent(
                name="bacmap.task_ref",
                value={"task_id": "t_missing", "state": "running"},
            )
        )
        collector.collect(
            CustomEvent(
                name="bacmap.task_ref",
                value={"task_id": "t_own", "state": "running"},
            )
        )
        collector.collect(
            CustomEvent(
                name="bacmap.plan_card",
                value={**self.PLAN, "plan_id": "nonexistent", "plan_hash": "0" * 64},
            )
        )
        collector.persist("builtin")
        with ChatStore(db) as store:
            fetched = store.get_session(sid, actor.user_id)
            messages = store.list_messages(sid, actor.user_id)
        assert fetched is not None and fetched.linked_tasks == ["t_own"]
        cards = messages[-1].cards
        assert [card.get("task_id") for card in cards] == ["t_own"]
        assert not any(card.get("kind") == "bacmap.plan_card" for card in cards)

    def test_attachment_model_is_single_definition(self):
        from bacmap.agent.chat import attachments as att_mod
        from bacmap.agent.chat import types as types_mod

        assert att_mod.ChatAttachment is types_mod.ChatAttachment
        with pytest.raises(Exception):
            att_mod.ChatAttachment(
                attachment_id="a", filename="f", path="/x", bytes=1
            ).attachment_id = "b"

    def test_shutdown_runtime_stops_interpreter_and_reaps_pools(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        from bacmap.agent.chat import acp, external, pi_rpc

        stopped: list[bool] = []
        reaped: list[str] = []

        class _Interp:
            def stop(self) -> None:
                stopped.append(True)

        async def _reap_acp() -> None:
            reaped.append("acp")

        async def _reap_pi() -> None:
            reaped.append("pi")

        monkeypatch.setattr(acp, "reap_acp_pool", _reap_acp)
        monkeypatch.setattr(pi_rpc, "reap_pi_pool", _reap_pi)
        asyncio.run(external.shutdown_chat_runtime(_Interp()))
        assert stopped == [True]
        assert reaped == ["acp", "pi"]


# ---- Report 11: sandbox/roles --------------------------------------------------


class TestRoleEnforcement:
    def test_role_skill_tools_are_in_role_whitelist(self):
        pattern = re.compile(r"\bbio_[a-z0-9_]+\b")
        for role in roledef.list_roles():
            rd = roledef.load_role_def(role)
            skill = roledef.skill_markdown(role)
            referenced = set(pattern.findall(skill))
            missing = sorted(referenced - set(rd.tools))
            assert not missing, f"{role}: skill references tools outside whitelist: {missing}"

    def test_policy_helpers_reject_out_of_scope_tool_task_network_fs(
        self, tmp_path: Path
    ):
        rd = roledef.load_role_def("analyst")
        rd.ensure_tool_allowed("bio_get_result")
        with pytest.raises(PermissionError):
            rd.ensure_tool_allowed("bio_blast")
        with pytest.raises(PermissionError):
            roledef.check_tool_allowed("analyst", "bio_blast")
        rd.ensure_task_type_allowed("analyze")
        with pytest.raises(PermissionError):
            rd.ensure_task_type_allowed("mine")
        with pytest.raises(PermissionError):
            roledef.check_network_allowed("analyst")
        roledef.check_network_allowed("literature")
        gom = tmp_path / "gom.sqlite"
        placeholders = {"GOM_EXPORT": gom}
        scope = rd.resolve_fs_scope(placeholders)
        assert gom.resolve() in scope["read"]
        with pytest.raises(ValueError):
            rd.resolve_fs_scope({})
        rd.ensure_fs_scope_path("read", gom, placeholders)
        with pytest.raises(PermissionError):
            rd.ensure_fs_scope_path("read", tmp_path / "elsewhere", placeholders)

    def test_role_allowed_roots_resolves_fs_scope_placeholders(self, tmp_path: Path):
        from bacmap.agent.sandbox.access import role_allowed_roots

        gom = tmp_path / "gom.sqlite"
        roots = role_allowed_roots(
            "analyst",
            results_dir=tmp_path / "results",
            gom_db=gom,
            extra_placeholders={"KNOWLEDGE_EXPORT": tmp_path / "kb"},
        )
        assert roots == (gom.resolve(),)

    def test_task_types_follow_shared_enum(self):
        allowed = {t.value for t in TaskType}
        for value in ("record", "research", "reanalyze"):
            rd = roledef.RoleDef(name="x", task_types=[value])
            assert rd.task_types == [value]
        with pytest.raises(ValueError):
            roledef.RoleDef(name="x", task_types=["deploy"])
        assert set(roledef._TASK_TYPES) == allowed

    def test_role_traversal_and_name_mismatch_rejected(self, tmp_path: Path, monkeypatch):
        with pytest.raises(ValueError):
            roledef.skill_markdown("../x")
        with pytest.raises(ValueError):
            roledef.load_role_def("/etc/passwd")
        with pytest.raises(FileNotFoundError):
            roledef.load_role_def("nonexistent")
        skills = tmp_path / "skills"
        roles = tmp_path / "roles"
        (skills / "analyst").mkdir(parents=True)
        roles.mkdir()
        (skills / "analyst" / "SKILL.md").write_text("---\nname: analyst\n---\nbody\n")
        (roles / "analyst.role.yaml").write_text(
            "name: someone_else\ntask_types: [analyze]\n"
        )
        monkeypatch.setattr(roledef, "_SKILLS_DIR", skills)
        monkeypatch.setattr(roledef, "_ROLES_DIR", roles)
        with pytest.raises(ValueError, match="mismatch"):
            roledef.load_role_def("analyst")

    def test_role_description_removed(self):
        assert not hasattr(roledef, "role_description")


class TestSandboxHardening:
    def test_timeout_kills_descendant_process_group(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr("bacmap.agent.sandbox._which", lambda b: None)
        child_pid_file = tmp_path / "child.pid"
        script = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(child_pid_file)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(30)\n"
        )
        spec = SandboxSpec(
            image="docker://python:3.12-slim",
            command=["python", "-c", script],
            workspace=tmp_path,
        )
        result = SandboxExecutor(allow_unsandboxed=True, timeout=1).run(spec)
        assert result.returncode == -1 and result.timed_out is True
        assert child_pid_file.is_file()
        assert _pid_dead(int(child_pid_file.read_text(encoding="utf-8")))

    def test_podman_timeout_runs_container_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import bacmap.agent.sandbox as sb

        cleanup_calls: list[list[str]] = []
        monkeypatch.setattr(sb, "_which", lambda b: "podman")
        monkeypatch.setattr(
            sb,
            "_run",
            lambda *a, **k: SandboxResult(-1, "", "timeout", "podman", timed_out=True),
        )

        def fake_subprocess_run(cmd, **kwargs):
            cleanup_calls.append(cmd)
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(sb.subprocess, "run", fake_subprocess_run)
        result = SandboxExecutor(runners=[PodmanRunner()]).run(
            SandboxSpec(image="docker://python:3.12-slim", command=["x"], workspace=tmp_path)
        )
        assert result.timed_out is True
        assert len(cleanup_calls) == 1
        assert cleanup_calls[0][:3] == ["podman", "rm", "-f"]
        assert cleanup_calls[0][3].startswith("bacmap-sbx-")

    def test_cgroup_fallback_only_for_anchored_podman_125(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import bacmap.agent.sandbox as sb

        assert not _podman_cgroup_fallback_needed("script printed cgroup systemd", 1)
        assert not _podman_cgroup_fallback_needed(
            "unable to apply cgroup configuration: interactive authentication", 1
        )
        assert _podman_cgroup_fallback_needed(
            "Error: unable to apply cgroup configuration: systemd session missing", 125
        )
        calls: list[list[str]] = []
        monkeypatch.setattr(sb, "_which", lambda b: "podman")

        def fake_run(cmd, timeout, cwd=None, env=None):
            calls.append(cmd)
            return SandboxResult(1, "", "cgroup systemd", "podman")

        monkeypatch.setattr(sb, "_run", fake_run)
        result = SandboxExecutor(runners=[PodmanRunner()]).run(
            SandboxSpec(image="docker://python:3.12-slim", command=["x"], workspace=tmp_path)
        )
        assert result.returncode == 1
        assert len(calls) == 1

    def test_image_allowlist_digest_and_pull_never(self, tmp_path: Path, monkeypatch):
        with pytest.raises(ValueError, match="sandbox image"):
            SandboxSpec(
                image="docker://attacker/tool:latest",
                command=["x"],
                workspace=tmp_path,
            )
        with pytest.raises(ValueError, match="sandbox image"):
            SandboxSpec(
                image="registry.example.com/foo:1.0",
                command=["x"],
                workspace=tmp_path,
            )
        pinned = "python@sha256:" + "a" * 64
        assert SandboxSpec(image=pinned, command=["x"], workspace=tmp_path).image == pinned
        monkeypatch.setenv("BACMAP_ALLOWED_SANDBOX_IMAGES", "custom/image:1")
        assert (
            SandboxSpec(image="custom/image:1", command=["x"], workspace=tmp_path).image
            == "custom/image:1"
        )
        spec = SandboxSpec(
            image="docker://python:3.12-slim", command=["x"], workspace=tmp_path
        )
        cmd = PodmanRunner().build_cmd(spec)
        assert "--pull=never" in cmd
        assert "--name" in cmd
        assert PodmanRunner().cleanup_command(spec) == [
            "podman", "rm", "-f", cmd[cmd.index("--name") + 1]
        ]


class TestSandboxAccess:
    def test_unavailable_backend_has_no_host_paths(self, tmp_path: Path):
        results = tmp_path / "results"
        results.mkdir()
        mounts, ctx = build_access(
            "unavailable",
            results_dir=results,
            gom_db=tmp_path / "gom.sqlite",
            datasets=[],
        )
        assert mounts == {}
        assert ctx == {"backend": "unavailable", "datasets": {}}
        assert str(tmp_path) not in json.dumps(ctx)
        with pytest.raises(ValueError):
            build_access(
                "bogus",
                results_dir=results,
                gom_db=tmp_path / "gom.sqlite",
                datasets=[],
            )

    def test_symlinked_home_uses_resolved_canonical_keys(self, tmp_path: Path):
        from bacmap.store.datasets import DatasetRegistry

        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        results = real / "results"
        results.mkdir()
        (results / "s1.txt").write_text("x", encoding="utf-8")
        gom = real / "gom.sqlite"
        gom.write_bytes(b"")
        reg = DatasetRegistry(real / "registry.sqlite")
        try:
            ds = reg.register(results, registered_by="t")
        finally:
            reg.close()
        mounts, ctx = build_access(
            "podman",
            results_dir=link / "results",
            gom_db=link / "gom.sqlite",
            datasets=[ds],
        )
        assert mounts[str(results.resolve())] == "/data/results"
        assert mounts[str(gom.resolve())] == "/data/gom.sqlite"
        assert len(mounts) == 2
        assert ctx["datasets"][ds.dataset_id] == "/data/results"
        assert ctx["results_dir"] == "/data/results"


class TestHarnessesHardening:
    def test_install_refuses_preexisting_user_skill_and_is_atomic(self, tmp_path: Path):
        skill = tmp_path / ".bacmap" / "skills" / "analyst" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("my own skill\n", encoding="utf-8")
        with pytest.raises(harnesses.InstallError, match="user skill"):
            harnesses.install("dsh", scope="project", target=tmp_path, with_skills=True)
        assert skill.read_text(encoding="utf-8") == "my own skill\n"
        assert not (tmp_path / "AGENTS.md").exists()
        assert not (tmp_path / harnesses.MANIFEST_NAME).exists()
        result = harnesses.install(
            "dsh", scope="project", target=tmp_path, with_skills=True, force=True
        )
        assert Path(result.instructions).is_file()
        assert skill.read_text(encoding="utf-8").startswith("---")

    def test_install_refuses_modified_installed_skill_without_force(self, tmp_path: Path):
        harnesses.install("dsh", scope="project", target=tmp_path, with_skills=True)
        skill = tmp_path / ".bacmap" / "skills" / "analyst" / "SKILL.md"
        skill.write_text("locally edited\n", encoding="utf-8")
        with pytest.raises(harnesses.InstallError, match="user skill"):
            harnesses.install("dsh", scope="project", target=tmp_path, with_skills=True)
        assert skill.read_text(encoding="utf-8") == "locally edited\n"

    def test_doctor_reports_unknown_inline_role_without_crashing(self, tmp_path: Path):
        result = harnesses.install(
            "pi", scope="project", target=tmp_path, inline_roles=["writer"]
        )
        manifest = Path(result.manifest)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["inline_roles"] = ["ghost"]
        manifest.write_text(json.dumps(data), encoding="utf-8")
        report = harnesses.doctor(tmp_path)
        assert not report.ok
        assert any("unknown role" in error for error in report.errors)


class TestInterpretBounding:
    def test_large_summary_is_valid_bounded_json_and_baseline_bounded(self):
        summary = {
            "steps": {
                "species": {"verdict": "Salmonella", "markers": {"invA": "positive"}},
                "mlst": (
                    "FILE\tSCHEME\tST\taroC\tdnaN\themD\thisD\tpurE\tsucA\tthrA\n"
                    "contigs\tsalmonella_2\t19\t2\t7\t12\t9\t5\t9\t3"
                ),
                "serotype": {"sistr": "Typhimurium", "serogroup": "B"},
                "amr": {
                    "abricate_card": [{"GENE": "blaCTX-M-15"}],
                    "abricate_vfdb": [{"GENE": "ssrA"}],
                },
                "plasmid": {"plasmidfinder": [{"GENE": "IncFIB"}]},
                "dec": {},
                **{
                    f"section_{i}": {"note": "数据" * 500, "items": list(range(200))}
                    for i in range(20)
                },
            }
        }
        text = bounded_summary_json(summary)
        assert len(text) <= 6000
        parsed = json.loads(text)
        assert isinstance(parsed, dict)
        assert "truncated" in text

        captured: dict[str, Any] = {}

        class _Gateway:
            def structured(self, **kwargs: Any):
                captured.update(kwargs)
                from bacmap.agent.interpret import InterpretationOutput

                return InterpretationOutput(interpretation_text="ok")

        out = generate_interpretation(
            summary, "S1", _Gateway(), baseline_context="b" * 10000  # type: ignore[arg-type]
        )
        assert out is not None
        prompt = captured["prompt"]
        block = prompt.split("管线事实（S1）：\n", 1)[1].split(
            "\n本地特征库比对背景", 1
        )[0]
        assert len(block) <= 6000
        json.loads(block)
        assert "truncated" in prompt
        assert len(prompt) < 9000


class TestPlannerFixes:
    def test_species_constraint_is_rendered(self):
        prompt = build_prompt(
            "问题",
            constraints=PlannerConstraints(species="SAL"),
            runs=None,
        )
        assert "物种范围：SAL" in prompt
        assert recent_run_summaries.__annotations__["home"]

    def test_recent_run_summaries_accepts_str_path(self, tmp_path: Path):
        assert recent_run_summaries(str(tmp_path)) == []


class TestPermissionDecisionStillSafe:
    def test_allow_only_options_cancel_and_exec_kind_denied(self):
        from bacmap.agent.chat.acp import _decide_permission

        params = {
            "options": [{"optionId": "a1", "kind": "allow_once"}],
            "toolCall": {"title": "bacmap_shell", "kind": "execute"},
        }
        assert _decide_permission(params, auto_approve=False) == {
            "outcome": {"outcome": "cancelled"}
        }
        read_params = {
            "options": [
                {"optionId": "a2", "kind": "allow_once"},
                {"optionId": "r2", "kind": "reject_once"},
            ],
            "toolCall": {"title": "read", "kind": "read"},
        }
        assert _decide_permission(read_params, auto_approve=False)["outcome"][
            "optionId"
        ] == "a2"
