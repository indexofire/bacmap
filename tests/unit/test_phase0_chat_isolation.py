"""P0/P1 chat runtime isolation, authoritative cards and lifecycle regressions."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bacmap.agent.chat.acp import AcpStdioBackend
from bacmap.agent.chat.agui import (
    AgUiEvent,
    CustomEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
)
from bacmap.agent.chat.attachments import ChatAttachmentStore
from bacmap.agent.chat.config import (
    ExternalAgentConfig,
    WebChatConfig,
    load_chat_config,
)
from bacmap.agent.chat.pi_rpc import PiRpcExternalBackend
from bacmap.agent.chat.service import (
    ChatOrchestrator,
    ChatRunConflictError,
)
from bacmap.agent.chat.types import ChatActor, ChatAttachment, ChatRunContext
from bacmap.application.plans import PlanService
from bacmap.store.chat import ChatMessage, ChatStore
from bacmap.tasks.params import AnalyzeParams


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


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


def _ctx(session_id: str = "cs_test", message: str = "hi", **overrides: Any) -> ChatRunContext:
    base: dict[str, Any] = {
        "session_id": session_id,
        "thread_id": session_id,
        "run_id": "run_test",
        "message": message,
        "history": [],
        "actor": _actor(),
        "backend_id": "ext",
    }
    base.update(overrides)
    return ChatRunContext(**base)


async def _collect(stream: Any) -> list[Any]:
    return [event async for event in stream]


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


def _write_script(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / name
    script.write_text(body, encoding="utf-8")
    return script


_ISOLATION_MOCK = r'''
import json, os, sys
out_path = sys.argv[1]

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

def dump():
    payload = {
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "pid": os.getpid(),
    }
    json.dump(payload, open(out_path, "w"))

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        dump()
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
'''


class TestExternalIsolation:
    def test_acp_stdio_sanitizes_env_and_isolates_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        home = tmp_path / "home"
        home.mkdir()
        (home / "config.toml").write_text("secret = 'top'\n", encoding="utf-8")
        monkeypatch.setenv("BACMAP_WEB_SECRET", "web-secret")
        monkeypatch.setenv("BACMAP_MCP_TOKEN", "mcp-token")
        monkeypatch.setenv("BACMAP_DEBUG", "1")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-parent")
        out = tmp_path / "child.json"
        script = _write_script(tmp_path, "iso_acp.py", _ISOLATION_MOCK)
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script), str(out)],
            env={"EXTERNAL_EXPLICIT": "ok"},
        )

        async def go() -> list[Any]:
            return await _collect(AcpStdioBackend(cfg, home).run_stream(_ctx()))

        events = _run(go())
        assert events[-1].type == "RUN_FINISHED"
        info = json.loads(out.read_text(encoding="utf-8"))
        env = info["env"]
        for forbidden in (
            "BACMAP_WEB_SECRET",
            "BACMAP_MCP_TOKEN",
            "BACMAP_DEBUG",
            "BACMAP_HOME",
            "OPENAI_API_KEY",
        ):
            assert forbidden not in env
        assert env["EXTERNAL_EXPLICIT"] == "ok"
        assert env["HOME"] == info["cwd"]
        cwd = Path(info["cwd"]).resolve()
        home_res = home.resolve()
        assert cwd != home_res
        assert cwd not in home_res.parents
        assert home_res not in cwd.parents
        assert list(cwd.iterdir()) == []

    def test_acp_stdio_honors_explicit_workdir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        home = tmp_path / "home"
        home.mkdir()
        workdir = tmp_path / "explicit-work"
        out = tmp_path / "child2.json"
        script = _write_script(tmp_path, "iso_acp2.py", _ISOLATION_MOCK)
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script), str(out)],
            workdir=str(workdir),
        )

        async def go() -> list[Any]:
            return await _collect(AcpStdioBackend(cfg, home).run_stream(_ctx()))

        _run(go())
        info = json.loads(out.read_text(encoding="utf-8"))
        assert Path(info["cwd"]).resolve() == workdir.resolve()

    def test_invalid_home_workdir_is_rejected(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        script = _write_script(tmp_path, "iso_acp3.py", _ISOLATION_MOCK)
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script), str(tmp_path / "unused.json")],
            workdir=str(home),
        )

        async def go() -> list[Any]:
            return await _collect(AcpStdioBackend(cfg, home).run_stream(_ctx()))

        events = _run(go())
        assert events[-1].type == "RUN_ERROR"
        assert "workdir" in events[-1].message

    def test_pi_rpc_sanitizes_env_and_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("BACMAP_WEB_SECRET", "web-secret")
        out = tmp_path / "pi_child.json"
        script = _write_script(
            tmp_path,
            "iso_pi.py",
            r'''
import json, os, sys
out = sys.argv[1]
for line in sys.stdin:
    rec = json.loads(line)
    if rec.get("type") == "prompt":
        json.dump({"cwd": os.getcwd(), "env": dict(os.environ)}, open(out, "w"))
        emit = lambda r: (sys.stdout.write(json.dumps(r) + "\n"), sys.stdout.flush())
        emit({"type": "response", "id": rec["id"], "success": True})
        emit({"type": "agent_end", "willRetry": False})
        emit({"type": "agent_settled"})
''',
        )
        cfg = ExternalAgentConfig(
            id="pi",
            name="Pi",
            protocol="pi-rpc",
            command=[sys.executable, str(script), str(out)],
            env={"PI_EXPLICIT": "1"},
        )

        async def go() -> list[Any]:
            return await _collect(PiRpcExternalBackend(cfg, home).run_stream(_ctx()))

        events = _run(go())
        assert events[-1].type == "RUN_FINISHED"
        info = json.loads(out.read_text(encoding="utf-8"))
        assert "BACMAP_WEB_SECRET" not in info["env"]
        assert info["env"]["PI_EXPLICIT"] == "1"
        cwd = Path(info["cwd"]).resolve()
        assert cwd != home.resolve()
        assert home.resolve() not in cwd.parents
        assert cwd not in home.resolve().parents

    def test_http_session_new_uses_isolated_or_explicit_workdir(self, tmp_path: Path):
        import httpx

        home = tmp_path / "home"
        home.mkdir()
        seen_cwds: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/acp":
                body = json.loads(request.content)
                if body.get("method") == "initialize":
                    return httpx.Response(
                        200,
                        json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
                        headers={"Acp-Connection-Id": "c1"},
                    )
                if body.get("method") == "session/new":
                    seen_cwds.append(str(body.get("params", {}).get("cwd", "")))
                    return httpx.Response(202)
                return httpx.Response(202)
            if request.method == "GET" and request.url.path == "/acp/stream":
                sse = "\n\n".join(
                    [
                        "data: " + json.dumps(
                            {"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "hs"}}
                        ),
                        "data: " + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "update": {
                                        "sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": "ok"},
                                    }
                                },
                            }
                        ),
                        "data: " + json.dumps(
                            {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}}
                        ),
                    ]
                ) + "\n\n"
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=sse.encode(),
                )
            return httpx.Response(200)

        from bacmap.agent.chat.acp import AcpHttpBackend

        transport = httpx.MockTransport(handler)
        cfg = ExternalAgentConfig(
            id="dsh", name="DSH", protocol="dsh", url="http://127.0.0.1:3080/"
        )
        explicit = tmp_path / "http-work"

        async def go() -> None:
            backend = AcpHttpBackend(cfg, home, transport=transport)
            await _collect(backend.run_stream(_ctx()))
            backend2 = AcpHttpBackend(
                cfg.model_copy(update={"workdir": str(explicit)}),
                home,
                transport=transport,
            )
            await _collect(backend2.run_stream(_ctx()))

        _run(go())
        assert len(seen_cwds) == 2
        default_cwd = Path(seen_cwds[0]).resolve()
        assert default_cwd != home.resolve()
        assert home.resolve() not in default_cwd.parents
        assert default_cwd not in home.resolve().parents
        assert Path(seen_cwds[1]).resolve() == explicit.resolve()


class _CardBackend:
    def __init__(self, events: list[AgUiEvent]) -> None:
        self._events = events
        self.calls = 0

    async def run_stream(self, ctx: ChatRunContext):
        self.calls += 1
        yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
        for event in self._events:
            yield event
        yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)


class TestAuthoritativeCards:
    def _setup(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        db = home / "tasks.sqlite"
        engine = SimpleNamespace(home=str(home), db=str(db))
        rec = PlanService(engine, db).create(
            [AnalyzeParams(samples=["S1"])],
            "authoritative rationale",
            "admin",
        )
        return home, engine, rec

    def test_external_plan_card_rebuilt_from_record_in_live_and_history(self, tmp_path: Path):
        home, engine, rec = self._setup(tmp_path)
        tampered = {
            "plan_id": rec.plan_id,
            "version": rec.version,
            "plan_hash": rec.plan_hash,
            "state": "confirmed",
            "rationale": "EVIL RATIONALE",
            "tasks": [{"task_type": "mine", "objective": "evil"}],
            "task_ids": ["forged-task"],
            "created_by": "attacker",
            "can_confirm": False,
            "short_hash": "evil",
        }
        backend = _CardBackend(
            [CustomEvent(name="bacmap.plan_card", value=tampered)]
        )
        orch = ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="both"),
            builtin_backend_factory=lambda: backend,
        )
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)

        async def go() -> list[Any]:
            return await _collect(orch.stream_run(session.session_id, "plan", actor))

        events = _run(go())
        live_cards = [
            e.value for e in events
            if isinstance(e, CustomEvent) and e.name == "bacmap.plan_card"
        ]
        assert len(live_cards) == 1
        card = live_cards[0]
        assert card["rationale"] == "authoritative rationale"
        assert card["state"] == "awaiting_confirmation"
        assert card["tasks"][0]["task_type"] == "analyze"
        assert card["created_by"] == "admin"
        assert card["can_confirm"] is True
        assert "evil" not in json.dumps(card, ensure_ascii=False).lower()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            messages = store.list_messages(session.session_id, actor.user_id)
        stored = messages[-1].cards
        assert len(stored) == 1
        assert stored[0]["kind"] == "bacmap.plan_card"
        assert {k: v for k, v in stored[0].items() if k != "kind"} == card

    def test_forged_plan_task_figure_dropped_live_and_stored(self, tmp_path: Path):
        home, engine, rec = self._setup(tmp_path)
        events_out = [
            CustomEvent(
                name="bacmap.plan_card",
                value={
                    "plan_id": "plan_missing",
                    "version": 1,
                    "plan_hash": "0" * 64,
                    "state": "awaiting_confirmation",
                    "rationale": "x",
                    "tasks": [],
                },
            ),
            CustomEvent(
                name="bacmap.plan_card",
                value={
                    "plan_id": rec.plan_id,
                    "version": rec.version,
                    "plan_hash": "b" * 64,
                    "state": "awaiting_confirmation",
                    "rationale": "x",
                    "tasks": [],
                },
            ),
            CustomEvent(
                name="bacmap.task_ref",
                value={"task_id": "t_missing", "state": "running"},
            ),
            CustomEvent(
                name="bacmap.figure_ref",
                value={"figure_id": "fig_missing", "storage": "chat"},
            ),
            CustomEvent(
                name="bacmap.figure_ref",
                value={
                    "figure_id": "fig_other",
                    "storage": "run",
                    "run_id": "run_other",
                },
            ),
            CustomEvent(name="bacmap.unknown_card", value={"x": 1}),
        ]
        backend = _CardBackend(events_out)
        orch = ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=lambda: backend,
        )
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)

        async def go() -> list[Any]:
            return await _collect(orch.stream_run(session.session_id, "hi", actor))

        events = _run(go())
        customs = [e for e in events if isinstance(e, CustomEvent)]
        assert customs == []
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            messages = store.list_messages(session.session_id, actor.user_id)
            fetched = store.get_session(session.session_id, actor.user_id)
        assert messages[-1].cards == []
        assert fetched is not None and fetched.linked_tasks == []

    def test_valid_chat_figure_ref_is_kept(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        home, engine, _rec = self._setup(tmp_path)
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)
        store = ChatAttachmentStore(home)
        src = tmp_path / "fig.png"
        src.write_bytes(b"png")
        saved = store.save_figure(
            session.session_id, "scatter-ok", [{"format": "png", "path": str(src)}]
        )
        assert "png" in saved
        card = CustomEvent(
            name="bacmap.figure_ref",
            value={
                "figure_id": "scatter-ok",
                "storage": "chat",
                "figure_kind": "figure",
            },
        )
        backend = _CardBackend([card])
        orch = ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=lambda: backend,
        )

        async def go() -> list[Any]:
            return await _collect(
                orch.stream_run(session.session_id, "draw", actor)
            )

        events = _run(go())
        live = [
            e.value for e in events
            if isinstance(e, CustomEvent) and e.name == "bacmap.figure_ref"
        ]
        assert len(live) == 1 and live[0]["figure_id"] == "scatter-ok"
        with ChatStore(home / "data" / "bacmap.sqlite") as db:
            stored = db.list_messages(session.session_id, actor.user_id)[-1].cards
        assert stored[0]["kind"] == "bacmap.figure_ref"
        assert stored[0]["figure_id"] == "scatter-ok"


_HISTORY_PROMPT_MOCK = r'''
import json, sys
state_path = sys.argv[1]

def load():
    try:
        return json.load(open(state_path))
    except Exception:
        return {"prompts": []}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}}) + "\n")
        sys.stdout.flush()
    elif method == "session/new":
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}}) + "\n")
        sys.stdout.flush()
    elif method == "session/prompt":
        st = load()
        st["prompts"].append(msg["params"]["prompt"][0]["text"])
        json.dump(st, open(state_path, "w"))
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}}) + "\n")
        sys.stdout.flush()
'''


class TestHistoryReplay:
    def test_acp_stdio_replays_history_after_process_restart(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        state = tmp_path / "history_state.json"
        script = _write_script(tmp_path, "hist_acp.py", _HISTORY_PROMPT_MOCK)
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script), str(state)],
        )

        async def go() -> None:
            backend = AcpStdioBackend(cfg, home)
            await _collect(backend.run_stream(_ctx(message="first round")))
            from bacmap.agent.chat.acp import reap_acp_pool

            await reap_acp_pool()
            history = [
                ChatMessage(
                    message_id="m1",
                    session_id="cs_test",
                    role="user",
                    content="first round",
                    created_at="2026-01-01T00:00:00+00:00",
                ),
                ChatMessage(
                    message_id="m2",
                    session_id="cs_test",
                    role="assistant",
                    content="first answer",
                    created_at="2026-01-01T00:00:01+00:00",
                ),
            ]
            await _collect(
                backend.run_stream(
                    _ctx(message="second round", history=history)
                )
            )

        _run(go())
        prompts = json.loads(state.read_text(encoding="utf-8"))["prompts"]
        assert len(prompts) == 2
        assert "first round" in prompts[1]
        assert "first answer" in prompts[1]
        assert prompts[1].endswith("second round")

    def test_pi_replays_history_after_process_restart(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        out = tmp_path / "pi_hist.json"
        script = _write_script(
            tmp_path,
            "hist_pi.py",
            r'''
import json, sys
out = sys.argv[1]
for line in sys.stdin:
    rec = json.loads(line)
    if rec.get("type") == "prompt":
        with open(out, "a") as fh:
            fh.write(json.dumps(rec["message"]) + "\n")
        emit = lambda r: (sys.stdout.write(json.dumps(r) + "\n"), sys.stdout.flush())
        emit({"type": "response", "id": rec["id"], "success": True})
        emit({"type": "agent_end", "willRetry": False})
        emit({"type": "agent_settled"})
''',
        )
        cfg = ExternalAgentConfig(
            id="pi",
            name="Pi",
            protocol="pi-rpc",
            command=[sys.executable, str(script), str(out)],
        )
        history = [
            ChatMessage(
                message_id="m1",
                session_id="cs_test",
                role="user",
                content="remember alpha",
                created_at="2026-01-01T00:00:00+00:00",
            )
        ]

        async def go() -> None:
            from bacmap.agent.chat.pi_rpc import reap_pi_pool

            backend = PiRpcExternalBackend(cfg, home)
            await _collect(backend.run_stream(_ctx(message="turn one")))
            await reap_pi_pool()
            await _collect(
                backend.run_stream(
                    _ctx(message="turn two", history=history)
                )
            )

        _run(go())
        prompts = [
            json.loads(line)
            for line in out.read_text(encoding="utf-8").splitlines()
        ]
        assert len(prompts) == 2
        assert "remember alpha" in prompts[1]
        assert prompts[1].endswith("turn two")

    def test_http_backend_replays_history_on_new_session(self, tmp_path: Path):
        import httpx

        home = tmp_path / "home"
        home.mkdir()
        prompts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/acp":
                body = json.loads(request.content)
                if body.get("method") == "initialize":
                    return httpx.Response(
                        200,
                        json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
                    )
                if body.get("method") == "session/prompt":
                    prompts.append(body["params"]["prompt"][0]["text"])
                return httpx.Response(202)
            if request.method == "GET" and request.url.path == "/acp/stream":
                sse = "\n\n".join(
                    [
                        "data: " + json.dumps(
                            {"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "hs"}}
                        ),
                        "data: " + json.dumps(
                            {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}}
                        ),
                    ]
                ) + "\n\n"
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=sse.encode(),
                )
            return httpx.Response(200)

        from bacmap.agent.chat.acp import AcpHttpBackend

        cfg = ExternalAgentConfig(
            id="dsh", name="DSH", protocol="dsh", url="http://127.0.0.1:3080/"
        )
        history = [
            ChatMessage(
                message_id="m1",
                session_id="cs_test",
                role="user",
                content="HTTP remembered context",
                created_at="2026-01-01T00:00:00+00:00",
            )
        ]

        async def go() -> None:
            backend = AcpHttpBackend(
                cfg, home, transport=httpx.MockTransport(handler)
            )
            await _collect(backend.run_stream(_ctx(message="next question")))
            await _collect(
                backend.run_stream(
                    _ctx(message="follow up", history=history)
                )
            )

        _run(go())
        assert len(prompts) == 2
        assert "HTTP remembered context" in prompts[1]
        assert prompts[1].endswith("follow up")


class TestCapabilitiesAndLifecycle:
    def test_external_supports_attachments_false_and_rejects_attachments(
        self, tmp_path: Path
    ):
        home = tmp_path / "home"
        home.mkdir()
        cfg = WebChatConfig(
            mode="both",
            default_backend="builtin",
            external=[
                ExternalAgentConfig(
                    id="dsh",
                    name="DSH",
                    protocol="dsh",
                    url="http://127.0.0.1:3080/",
                )
            ],
        )
        engine = SimpleNamespace(home=str(home), db=str(home / "tasks.sqlite"))
        orch = ChatOrchestrator(
            home, engine, cfg, external_backend_factory=lambda _id: _CardBackend([])
        )
        caps = orch.capabilities_payload(_actor())
        by_id = {b["id"]: b for b in caps["backends"]}
        assert by_id["builtin"]["supports_attachments"] is True
        assert by_id["dsh"]["supports_attachments"] is False
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session("u_admin", backend_id="dsh")
        attachment = ChatAttachment(
            attachment_id="att_1",
            filename="a.csv",
            path=str(tmp_path / "a.csv"),
            bytes=1,
        )

        async def go() -> list[Any]:
            return await _collect(
                orch.stream_run(
                    session.session_id,
                    "analyze",
                    _actor(),
                    backend_id="dsh",
                    attachments=[attachment],
                )
            )

        with pytest.raises(ValueError, match="attachments"):
            _run(go())
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            msgs = store.list_messages(session.session_id, "u_admin")
        # Rejected before appending user message.
        assert msgs == []

    def test_allowed_roles_excludes_user_config_and_runtime(self, tmp_path: Path):
        config = tmp_path / "config.toml"
        config.write_text(
            """
[web.chat]
mode = "external"

[[web.chat.external]]
id = "dsh"
name = "DSH"
protocol = "dsh"
url = "http://127.0.0.1:3080/"
allowed_roles = ["admin", "user"]
""",
            encoding="utf-8",
        )
        loaded = load_chat_config(config)
        assert loaded.external == []

        cfg = WebChatConfig(
            mode="both",
            external=[
                ExternalAgentConfig(
                    id="dsh",
                    name="DSH",
                    protocol="dsh",
                    url="http://127.0.0.1:3080/",
                )
            ],
        )
        cfg.external[0].allowed_roles = ["admin", "user"]
        home = tmp_path / "home"
        home.mkdir()
        engine = SimpleNamespace(home=str(home), db=str(home / "tasks.sqlite"))
        orch = ChatOrchestrator(home, engine, cfg)
        user = _actor(
            user_id="u_user",
            username="user1",
            role="user",
            can_read_all=False,
            can_confirm_plans=False,
            is_admin=False,
        )
        ids = [b.id for b in orch.available_backends(user)]
        assert "dsh" not in ids
        with pytest.raises(KeyError):
            orch._resolve_backend("dsh", user)

    def test_malformed_builtin_config_degrades_without_crashing(self, tmp_path: Path):
        for text in (
            '[web.chat]\nmode = "both"\n[web.chat.builtin]\nmax_history_messages = "abc"\n',
            '[web.chat]\nmode = "nonsense"\n',
            '[web.chat]\nmode = "builtin"\ndefault_backend = "missing"\n',
        ):
            config = tmp_path / "config.toml"
            config.write_text(text, encoding="utf-8")
            cfg = load_chat_config(config)
            assert cfg.mode == "off"
            assert cfg.enabled is False
            assert cfg.degraded_reason

        from fastapi.testclient import TestClient

        from bacmap.interfaces.web import create_app

        home = tmp_path / "home"
        home.mkdir()
        config = home / "config.toml"
        config.write_text(
            '[web.chat]\nmode = "both"\n[web.chat.builtin]\nmax_history_messages = "abc"\n',
            encoding="utf-8",
        )
        old_config = os.environ.get("BACMAP_CONFIG")
        os.environ["BACMAP_CONFIG"] = str(config)
        try:
            from bacmap.tasks.engine import dbos_engine as eng_mod

            task_engine = eng_mod.DbosTaskEngine(home)
            app = create_app(task_engine)
            client = TestClient(app, base_url="http://127.0.0.1:8800")
            caps = client.get("/api/v1/capabilities").json()
            assert caps["chat"]["enabled"] is False
            assert caps["chat"]["available"] is False
            assert caps["chat"]["reason"]
        finally:
            if old_config is None:
                os.environ.pop("BACMAP_CONFIG", None)
            else:
                os.environ["BACMAP_CONFIG"] = old_config
            from bacmap.tasks.engine import dbos_engine as eng2

            eng2.shutdown_dbos()

    def test_cleanup_does_not_block_persistence(self, tmp_path: Path):
        import bacmap.agent.chat.service as service_mod

        home = tmp_path / "home"
        home.mkdir()
        engine = SimpleNamespace(home=str(home), db=str(home / "tasks.sqlite"))

        class _BlockingBackend:
            async def run_stream(self, ctx: ChatRunContext):
                try:
                    yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
                    yield TextMessageContentEvent(messageId="m1", delta="partial")
                    await asyncio.sleep(30)
                finally:
                    await asyncio.sleep(30)

        orch = ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=lambda: _BlockingBackend(),
        )
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)

        async def go() -> float:
            stream = orch.stream_run(session.session_id, "hi", actor)
            try:
                async for event in stream:
                    if isinstance(event, TextMessageContentEvent):
                        break
            finally:
                started = time.monotonic()
                await stream.aclose()
                elapsed = time.monotonic() - started
            return elapsed

        old_timeout = service_mod._STREAM_CLOSE_TIMEOUT
        service_mod._STREAM_CLOSE_TIMEOUT = 0.05
        try:
            elapsed = _run(go())
        finally:
            service_mod._STREAM_CLOSE_TIMEOUT = old_timeout
        assert elapsed < 1.0
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            assistant = store.list_messages(session.session_id, actor.user_id)[-1]
        assert "partial" in assistant.content
        assert "[已取消" in assistant.content

    def test_active_run_guard_rejects_concurrent_same_session(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        engine = SimpleNamespace(home=str(home), db=str(home / "tasks.sqlite"))
        release = asyncio.Event()

        class _WaitBackend:
            async def run_stream(self, ctx: ChatRunContext):
                yield TextMessageContentEvent(messageId="m", delta="start")
                await release.wait()
                yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

        orch = ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=lambda: _WaitBackend(),
        )
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)

        async def go() -> None:
            first = orch.stream_run(session.session_id, "first", actor)
            task = asyncio.create_task(_collect(first))
            await asyncio.sleep(0.05)
            assert orch.is_session_active(session.session_id)
            with pytest.raises(ChatRunConflictError):
                await _collect(
                    orch.stream_run(session.session_id, "second", actor)
                )
            release.set()
            await task
            assert not orch.is_session_active(session.session_id)
            # No second user message was appended by the rejected run.
            with ChatStore(home / "data" / "bacmap.sqlite") as store:
                roles = [m.role for m in store.list_messages(session.session_id, actor.user_id)]
            assert roles == ["user", "assistant"]

        _run(go())

    def test_acp_stdio_eof_removes_pooled_entry_and_next_run_replaces_pid(self, tmp_path: Path):
        from bacmap.agent.chat.acp import _ACP_POOL

        home = tmp_path / "home"
        home.mkdir()
        pids = tmp_path / "acp_pids.log"
        script = _write_script(
            tmp_path,
            "eof_acp.py",
            r'''
import json, os, sys
count_path = sys.argv[1]
pids_path = sys.argv[2]

def next_count():
    try:
        return int(open(count_path).read())
    except Exception:
        return 0

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

count = next_count()
with open(count_path, "w") as fh:
    fh.write(str(count + 1))
with open(pids_path, "a") as fh:
    fh.write(f"{os.getpid()}\n")

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        if count == 0:
            # Close stdout but keep process alive: pool must drop/kill it.
            os.close(1)
            import time
            time.sleep(30)
        else:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
''',
        )
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[
                sys.executable,
                str(script),
                str(tmp_path / "count.txt"),
                str(pids),
            ],
        )

        async def go() -> tuple[list[Any], list[Any]]:
            backend = AcpStdioBackend(cfg, home)
            first = await _collect(backend.run_stream(_ctx(message="one")))
            assert first[-1].type == "RUN_ERROR"
            loop = asyncio.get_running_loop()
            key = ("dsh", "cs_test", loop)
            assert key not in _ACP_POOL
            second = await _collect(backend.run_stream(_ctx(message="two")))
            return first, second

        first, second = _run(go())
        assert first[-1].type == "RUN_ERROR"
        assert second[-1].type == "RUN_FINISHED"
        pid_lines = pids.read_text(encoding="utf-8").splitlines()
        assert len(pid_lines) >= 2
        assert pid_lines[0] != pid_lines[1]

    def test_acp_replays_history_when_pooled_process_is_killed_between_turns(
        self, tmp_path: Path
    ):
        home = tmp_path / "home"
        home.mkdir()
        state = tmp_path / "kill_state.json"
        script = _write_script(
            tmp_path,
            "kill_acp.py",
            r'''
import json, sys
state_path = sys.argv[1]

def load():
    try:
        return json.load(open(state_path))
    except Exception:
        return {"prompts": []}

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
        text = msg["params"]["prompt"][0]["text"]
        st = load(); st["prompts"].append(text); json.dump(st, open(state_path, "w"))
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"update": {"sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": "answer one"}}}})
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": "end_turn"}})
''',
        )
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            command=[sys.executable, str(script), str(state)],
        )
        backend = AcpStdioBackend(cfg, home)
        chat_cfg = WebChatConfig(
            mode="external",
            default_backend="dsh",
            external=[cfg],
        )
        engine = SimpleNamespace(home=str(home), db=str(home / "tasks.sqlite"))
        orch = ChatOrchestrator(
            home, engine, chat_cfg, external_backend_factory=lambda _id: backend
        )
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id, backend_id="dsh")

        async def go() -> None:
            await _collect(
                orch.stream_run(session.session_id, "remember alpha", actor)
            )
            from bacmap.agent.chat.acp import _ACP_POOL

            entries = list(_ACP_POOL.values())
            assert entries
            proc = entries[0].process.proc
            assert proc is not None
            os.kill(proc.pid, 9)
            await asyncio.sleep(0.05)
            await _collect(
                orch.stream_run(session.session_id, "second turn", actor)
            )

        _run(go())
        prompts = json.loads(state.read_text(encoding="utf-8"))["prompts"]
        assert len(prompts) == 2
        assert "remember alpha" in prompts[1]
        assert "answer one" in prompts[1]
        assert prompts[1].endswith("second turn")

    def test_web_external_session_default_and_attachment_rejection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from fastapi.testclient import TestClient

        from bacmap.interfaces.web import create_app
        from bacmap.tasks.engine import dbos_engine as eng_mod
        from bacmap.tasks.engine import task_engine

        monkeypatch.setattr(
            task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"]
        )
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        home = tmp_path / "home"
        home.mkdir()
        config = home / "config.toml"
        config.write_text(
            """
[web.chat]
mode = "external"

[[web.chat.external]]
id = "dsh"
name = "DSH"
protocol = "dsh"
url = "http://127.0.0.1:3080/"
allowed_roles = ["admin"]
""",
            encoding="utf-8",
        )
        monkeypatch.setenv("BACMAP_CONFIG", str(config))
        engine = eng_mod.DbosTaskEngine(home)
        try:
            app = create_app(engine)
            orch = ChatOrchestrator(
                home,
                engine,
                load_chat_config(config),
                external_backend_factory=lambda _id: _CardBackend([]),
            )
            app.state.chat_orchestrator = orch
            client = TestClient(app, base_url="http://127.0.0.1:8800")
            created = client.post("/api/v1/chat/sessions", json={})
            assert created.status_code == 200
            session_id = created.json()["session_id"]
            assert created.json()["backend_id"] == "dsh"
            uploaded = client.post(
                f"/api/v1/chat/sessions/{session_id}/attachments",
                files={"file": ("data.csv", b"a,b\n1,2\n", "text/csv")},
            )
            assert uploaded.status_code == 200
            attachment_id = uploaded.json()["attachment_id"]
            rejected = client.post(
                f"/api/v1/chat/sessions/{session_id}/run",
                json={"message": "check", "attachment_ids": [attachment_id]},
            )
            assert rejected.status_code == 400
            assert "附件" in rejected.text
            ran = client.post(
                f"/api/v1/chat/sessions/{session_id}/run",
                json={"message": "hello"},
            )
            assert ran.status_code == 200
            assert "RUN_FINISHED" in ran.text
        finally:
            eng_mod.shutdown_dbos()
