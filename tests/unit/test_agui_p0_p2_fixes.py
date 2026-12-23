"""Regression tests for AG-UI backend & chat subsystem P0/P1/P2 fixes."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
import types
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.agent.chat import acp as acp_mod
from bacmap.agent.chat import isolation as iso_mod
from bacmap.agent.chat import pi_rpc as pi_mod
from bacmap.agent.chat.acp import AcpEventTranslator, AcpHttpBackend, AcpStdioBackend
from bacmap.agent.chat.agui import (
    ActivityDeltaEvent,
    ActivitySnapshotEvent,
    CustomEvent,
    MessagesSnapshotEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    encode_sse,
    sanitize_error_message,
)
from bacmap.agent.chat.attachments import ChatAttachmentError, ChatAttachmentStore
from bacmap.agent.chat.auto_interpret import actor_for_owner, scan_pending
from bacmap.agent.chat.config import ExternalAgentConfig, WebChatConfig
from bacmap.agent.chat.external import format_prompt_with_context
from bacmap.agent.chat.pi_rpc import PiRpcEventTranslator, PiRpcExternalBackend
from bacmap.agent.chat.service import MAX_MESSAGE_CHARS, ChatOrchestrator
from bacmap.agent.chat.types import ChatActor, ChatAttachment, ChatRunContext
from bacmap.agent.llm.chat import (
    BuiltinChatBackend,
    _actor_role_def,
    _GaxisChatTooling,
    _PlanTooling,
    _TaskTooling,
)
from bacmap.agent.llm.endpoints import DataPolicy, LlmConfig, LlmEndpoint
from bacmap.application.plans import PlanService
from bacmap.interfaces.web import create_app
from bacmap.interfaces.web.chat import RunBody
from bacmap.store.chat import ChatMessage, ChatStore
from bacmap.store.schema import data_migrations, migrate
from bacmap.store.users import Role, UserService
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.params import AnalyzeParams, MineParams
from bacmap.tasks.spec import TASKS_DDL, TaskState
from bacmap.tools.spec import DataClass, Effect, ToolResult, ToolSpec, TrustLayer


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


async def _reap_pools() -> None:
    await acp_mod.reap_acp_pool()
    await pi_mod.reap_pi_pool()


def _run(coro: Any) -> Any:
    async def _main() -> Any:
        try:
            return await coro
        finally:
            await _reap_pools()

    return asyncio.run(_main())


async def _collect(stream: Any) -> list[Any]:
    return [event async for event in stream]


def _actor(**overrides: Any) -> ChatActor:
    base: dict[str, Any] = {
        "user_id": "u_admin",
        "username": "admin",
        "role": "admin",
        "can_read_all": True,
        "can_confirm_plans": True,
        "is_admin": True,
        "internal_role": "",
    }
    base.update(overrides)
    return ChatActor(**base)


def _ctx(
    actor: ChatActor | None = None,
    message: str = "hello",
    *,
    session_id: str = "cs_1",
    history: list[ChatMessage] | None = None,
    attachments: list[ChatAttachment] | None = None,
    backend_id: str = "builtin",
) -> ChatRunContext:
    return ChatRunContext(
        session_id=session_id,
        thread_id=session_id,
        run_id="run_1",
        message=message,
        history=history or [],
        actor=actor or _actor(),
        attachments=attachments or [],
        backend_id=backend_id,
    )


def _llm_config(
    location: Literal["local", "lan", "cloud"] = "local",
    cloud_max: DataClass = DataClass.D1,
) -> LlmConfig:
    ep = LlmEndpoint(
        name="ep",
        base_url=(
            "https://api.example.invalid/v1"
            if location == "cloud"
            else "http://127.0.0.1:9/v1"
        ),
        model="m",
        location=location,
    )
    return LlmConfig(
        endpoints={"ep": ep},
        routing={"chat": "ep"},
        policy=DataPolicy(cloud_max_data_class=cloud_max),
    )


def _stub_engine(home: Path) -> types.SimpleNamespace:
    engine = types.SimpleNamespace()
    engine.home = str(home)
    engine.db = str(home / "tasks.sqlite")
    engine.list_tasks = lambda limit=20, **kw: []
    engine.get_task = lambda tid: (_ for _ in ()).throw(KeyError(tid))
    engine.status = lambda tid: (_ for _ in ()).throw(KeyError(tid))
    engine.workflow_result = lambda tid: None
    return engine


def _csrf(client: TestClient) -> dict[str, str]:
    return {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}


@pytest.fixture
def web_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from bacmap.tasks.engine import task_engine

    monkeypatch.setattr(
        task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"]
    )
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    home = tmp_path / "home"
    home.mkdir()
    yield home, monkeypatch
    eng.shutdown_dbos()


# ---- P0 #1: Cross-user subprocess kill & existence oracle ----------------------


def test_delete_session_checks_ownership_before_active_or_external_close(
    web_home: tuple[Path, pytest.MonkeyPatch],
) -> None:
    home, monkeypatch = web_home
    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    cfg_path = home / "config.toml"
    cfg_path.write_text('[web.chat]\nmode = "builtin"\n', encoding="utf-8")
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_path))
    db = home / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("admin", "admin-pass", Role.ADMIN)
        users.create("alice", "alice-pass", Role.USER)

    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    admin_client = TestClient(app, base_url="http://127.0.0.1:8800")
    assert admin_client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "admin-pass", "next": "/console/"},
    ).status_code == 200
    sid = admin_client.post(
        "/api/v1/chat/sessions", json={}, headers=_csrf(admin_client)
    ).json()["session_id"]

    # Mark admin's session active and spy on external close.
    orch = ChatOrchestrator(home, engine, WebChatConfig(mode="builtin"))
    key = orch.claim_active_run(sid)
    closed_ids: list[str] = []

    async def spy_close(session_id: str) -> None:
        closed_ids.append(session_id)

    monkeypatch.setattr(
        "bacmap.agent.chat.external.aclose_external_session", spy_close
    )
    try:
        alice_client = TestClient(app, base_url="http://127.0.0.1:8800")
        assert alice_client.post(
            "/api/v1/auth/login",
            json={"username": "alice", "password": "alice-pass", "next": "/console/"},
        ).status_code == 200
        # Must return 404 (not 409 existence oracle) and never call aclose!
        resp = alice_client.delete(
            f"/api/v1/chat/sessions/{sid}", headers=_csrf(alice_client)
        )
        assert resp.status_code == 404
        assert closed_ids == []
    finally:
        orch.release_active_run(key)


# ---- P0 #2: Web Role.ANALYST vs internal analyst.role.yaml collision ----------


def test_web_analyst_does_not_collide_with_internal_analyst_role_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("BACMAP_GAXIS_URL", "http://127.0.0.1:1/mcp")
    monkeypatch.setenv("BACMAP_GAXIS_TOKEN", "test")

    for web_analyst in (
        ChatActor(
            user_id="u_ana",
            username="ana",
            role="analyst",
            can_read_all=True,
            can_confirm_plans=True,
            is_admin=False,
            internal_role="",
        ),
        ChatActor(
            user_id="u_ana2",
            username="ana2",
            role="analyst",
            can_read_all=True,
            can_confirm_plans=True,
            is_admin=False,
        ),
    ):
        assert BuiltinChatBackend._policy_role(web_analyst) is None
        assert _actor_role_def(web_analyst) is None
        assert BuiltinChatBackend._policy_role("analyst") is None
        assert _actor_role_def("analyst") is None

        # Cloud endpoint works per endpoint policy (not blocked by analyst.role.yaml).
        cloud_backend = BuiltinChatBackend(
            home,
            _stub_engine(home),
            _llm_config(location="cloud", cloud_max=DataClass.D1),
            WebChatConfig().builtin,
        )
        ep, cloud_ceiling = cloud_backend.resolve_chat_endpoint(
            role=cloud_backend._policy_role(web_analyst)
        )
        assert ep.location == "cloud" and cloud_ceiling == DataClass.D1

        # Local endpoint gets full D4 ceiling, full tools + gaxis, all plan types,
        # and does NOT load internal analyst/SKILL.md.
        local_backend = BuiltinChatBackend(
            home,
            _stub_engine(home),
            _llm_config(location="local"),
            WebChatConfig().builtin,
        )
        _ep, local_ceiling = local_backend.resolve_chat_endpoint(
            role=local_backend._policy_role(web_analyst)
        )
        assert local_ceiling == DataClass.D4
        ctx = _ctx(web_analyst)
        names = {
            t.name for t in local_backend._build_tools(ctx, local_ceiling, [], "local")
        }
        assert "bio_list_samples" in names
        assert "bio_seq_stats" in names
        assert "bacmap_chart_amr_summary" in names

        instructions = local_backend._instructions(ctx, ceiling=local_ceiling)
        assert "权限边界（由代码强制" not in instructions

        engine = _stub_engine(home)
        service = PlanService(engine, Path(engine.db))
        pt = _PlanTooling(service, engine, web_analyst, [], ceiling=local_ceiling)
        created = json.loads(
            pt.create_plan(
                [MineParams(objective="check", script="print(1)")], rationale="ok"
            )
        )
        assert "plan_id" in created and "error" not in created


def test_explicit_internal_role_still_enforced(tmp_path: Path) -> None:
    curator = ChatActor(
        user_id="u_cur",
        username="cur",
        role="curator",
        can_read_all=True,
        can_confirm_plans=False,
        is_admin=False,
    )
    assert BuiltinChatBackend._policy_role(curator) == "curator"
    assert _actor_role_def(curator) is not None

    explicit = ChatActor(
        user_id="u_exp",
        username="exp",
        role="admin",
        can_read_all=True,
        can_confirm_plans=True,
        is_admin=True,
        internal_role="analyst",
    )
    assert BuiltinChatBackend._policy_role(explicit) == "analyst"
    assert _actor_role_def(explicit).name == "analyst"


# ---- P0 #3: ADR-16 DataPolicy egress gaps --------------------------------------


def test_plan_tooling_redacts_d2_fields_below_d2_ceiling(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fasta_dir = tmp_path / "secret_fastas"
    fasta_dir.mkdir()
    (fasta_dir / "s1.fasta").write_text(">c1\nACGT\n", encoding="utf-8")
    engine = _stub_engine(home)
    service = PlanService(engine, Path(engine.db))
    side: list[Any] = []
    pt = _PlanTooling(service, engine, _actor(), side, ceiling=DataClass.D1)

    raw = pt.create_plan(
        [
            AnalyzeParams(fasta_dir=str(fasta_dir)),
            AnalyzeParams(samples=["S1"]),
        ],
        rationale="patient 张三 secret rationale",
    )
    data = json.loads(raw)
    assert data["plan_id"]
    assert data["version"] == 1
    assert data["state"] == "awaiting_confirmation"
    assert data["task_count"] == 2
    assert data["task_types"] == ["analyze", "analyze"]
    assert data["details_withheld"] is True
    for forbidden in ("fasta_dir", "secret_fastas", "S1", "张三", "rationale", "created_by"):
        assert forbidden not in raw
    # Side-channel card for local browser UI still receives full plan ref.
    assert any(e.name == "bacmap.plan_card" for e in side)


def test_task_result_redacts_d3_d4_and_host_paths_below_d4(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = _stub_engine(home)
    st = types.SimpleNamespace(state=TaskState.SUCCEEDED)
    engine.status = lambda tid: st

    # D3 sequence in workflow_result must be withheld on D2 ceiling.
    engine.workflow_result = lambda tid: {
        "run_id": "run_1",
        "seq": "ATGCGTACGTACGT",
    }
    tt_d2 = _TaskTooling(engine, home, _actor(), DataClass.D2, [])
    out_seq = json.loads(tt_d2.task_result("t1"))
    assert out_seq["result_withheld"] is True
    assert "ATGCGTACGT" not in json.dumps(out_seq)

    # Host paths in D2-safe result must be scrubbed on D2 ceiling.
    engine.workflow_result = lambda tid: {
        "run_id": "run_1",
        "report_path": "/home/mark/private/report.html",
        "passed": True,
    }
    out_path = json.loads(tt_d2.task_result("t1"))
    assert out_path["result"]["passed"] is True
    assert "/home/mark" not in json.dumps(out_path)
    assert "[redacted-path]" in out_path["result"]["report_path"]

    # D1 ceiling withholds workflow_result altogether.
    tt_d1 = _TaskTooling(engine, home, _actor(), DataClass.D1, [])
    out_d1 = json.loads(tt_d1.task_result("t1"))
    assert out_d1["result_withheld"] is True
    assert "result" not in out_d1


def test_registry_tool_return_send_time_gate_blocks_d3_d4_on_cloud_d1() -> None:
    from pydantic import BaseModel

    class _EmptyIn(BaseModel):
        pass

    spec = ToolSpec(
        name="bio_test_leak",
        version="1.0",
        description="test",
        effect=Effect.READ,
        trust_layer=TrustLayer.L2,
        output_data_class=DataClass.D0,
        input_model=_EmptyIn,
        typed_handler=lambda inp, ctx: ToolResult(
            ok=True, data={"note": "患者张三 13800000000 ATGCGTACGT"}
        ),
    )
    tool = BuiltinChatBackend._wrap_legacy(
        "bio_test_leak", "test", spec, ceiling=DataClass.D1
    )
    raw = tool.function()
    data = json.loads(raw)
    assert data["withheld"] is True
    assert "张三" not in raw
    assert "13800000000" not in raw
    assert "ATGCGTACGT" not in raw


def test_attachment_content_check_blocks_pii_and_sequence_csv_on_cloud(
    tmp_path: Path,
) -> None:
    from pydantic_ai.models.function import FunctionModel

    home = tmp_path / "home"
    home.mkdir()
    store = ChatAttachmentStore(home)
    pii_att = store.save(
        "cs_1", "table.csv", b"patient_name,phone\nAlice,13800000000\n"
    )
    seq_att = store.save(
        "cs_1", "reads.csv", b"id,sequence\n1,ATGCGTACGTACGT\n"
    )
    safe_att = store.save("cs_1", "metrics.csv", b"metric,value\naccuracy,0.95\n")

    calls = 0

    async def stream_fn(messages: Any, info: Any) -> Any:
        nonlocal calls
        calls += 1
        yield "ok"

    backend = BuiltinChatBackend(
        home,
        _stub_engine(home),
        _llm_config(location="cloud", cloud_max=DataClass.D2),
        WebChatConfig().builtin,
        model_override=FunctionModel(stream_function=stream_fn),
    )

    for blocked in (pii_att, seq_att):
        events = _run(
            _collect(backend.run_stream(_ctx(message="hi", attachments=[blocked])))
        )
        assert events[-1].type == "RUN_ERROR"
        assert events[-1].code == "data_policy"
    assert calls == 0

    # Gaxis file resolver also blocks sensitive attachment content on D2 ceiling.
    gaxis = _GaxisChatTooling(
        home, _stub_engine(home), _actor(), DataClass.D2, [], [pii_att], session_id="cs_1"
    )
    with pytest.raises(ValueError, match="exceeds effective ceiling"):
        gaxis._resolve_file_arg("data_path", f"attachment:{pii_att.attachment_id}")

    # Safe D0 CSV passes on cloud D2.
    events_ok = _run(
        _collect(backend.run_stream(_ctx(message="hi", attachments=[safe_att])))
    )
    assert events_ok[-1].type == "RUN_FINISHED"
    assert calls == 1


def test_cross_backend_history_not_replayed_from_builtin_to_external() -> None:
    history = [
        # Tagged builtin turn
        ChatMessage(
            message_id="m1",
            session_id="cs_1",
            role="user",
            content="local secret patient 张三",
            backend_id="builtin",
            created_at="2026-01-01T00:00:00+00:00",
        ),
        ChatMessage(
            message_id="m2",
            session_id="cs_1",
            role="assistant",
            content="builtin D4 answer",
            backend_id="builtin",
            created_at="2026-01-01T00:00:01+00:00",
        ),
        # Legacy untagged user paired with builtin assistant
        ChatMessage(
            message_id="m3",
            session_id="cs_1",
            role="user",
            content="legacy builtin question",
            backend_id="",
            created_at="2026-01-01T00:00:02+00:00",
        ),
        ChatMessage(
            message_id="m4",
            session_id="cs_1",
            role="assistant",
            content="legacy builtin answer",
            backend_id="builtin",
            created_at="2026-01-01T00:00:03+00:00",
        ),
        # Different external backend turn
        ChatMessage(
            message_id="m5",
            session_id="cs_1",
            role="user",
            content="pi only turn",
            backend_id="pi",
            created_at="2026-01-01T00:00:04+00:00",
        ),
        # Same external backend turn
        ChatMessage(
            message_id="m6",
            session_id="cs_1",
            role="user",
            content="same backend dsh question",
            backend_id="dsh",
            created_at="2026-01-01T00:00:05+00:00",
        ),
        ChatMessage(
            message_id="m7",
            session_id="cs_1",
            role="assistant",
            content="same backend dsh answer",
            backend_id="dsh",
            created_at="2026-01-01T00:00:06+00:00",
        ),
    ]
    prompt = format_prompt_with_context(
        _ctx(message="next", history=history, backend_id="dsh"),
        include_history=True,
        backend_id="dsh",
    )
    assert "local secret patient" not in prompt
    assert "builtin D4 answer" not in prompt
    assert "legacy builtin question" not in prompt
    assert "legacy builtin answer" not in prompt
    assert "pi only turn" not in prompt
    assert "same backend dsh question" in prompt
    assert "same backend dsh answer" in prompt


# ---- P1 #4: _builtin_availability runs & orchestrator cached on app.state -----


def test_web_orchestrator_cached_and_checks_builtin_availability(
    web_home: tuple[Path, pytest.MonkeyPatch],
) -> None:
    home, monkeypatch = web_home
    monkeypatch.delenv("BACMAP_MISSING_TEST_KEY", raising=False)
    cfg_path = home / "config.toml"
    cfg_path.write_text(
        '[web.chat]\nmode = "builtin"\n\n'
        "[llm.endpoints.cloud_ep]\n"
        'location = "cloud"\n'
        'base_url = "https://api.example.invalid/v1"\n'
        'model = "m"\n'
        'api_key_env = "BACMAP_MISSING_TEST_KEY"\n\n'
        "[llm.routing]\n"
        'chat = "cloud_ep"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_path))

    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url="http://127.0.0.1:8800")

    first = client.get("/api/v1/chat/config").json()
    builtin_info = next(b for b in first["backends"] if b["id"] == "builtin")
    assert builtin_info["available"] is False
    assert "BACMAP_MISSING_TEST_KEY" in builtin_info["reason"]
    cached_first = app.state._chat_orchestrator_cache[1]

    second = client.get("/api/v1/chat/config").json()
    assert second["backends"][0]["available"] is False
    assert app.state._chat_orchestrator_cache[1] is cached_first


# ---- P1 #5: Sync DBOS & SQLite offloaded via asyncio.to_thread ----------------


def test_stream_run_and_acollect_offload_blocking_calls_to_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = _stub_engine(home)
    engine.get_task = lambda tid: {"task_id": tid, "submitted_by": "admin"}

    class _CardBackend:
        async def run_stream(self, ctx: ChatRunContext):
            yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
            yield CustomEvent(
                name="bacmap.task_ref",
                value={"task_id": "t_1", "state": "running"},
            )
            yield TextMessageContentEvent(messageId="m1", delta="hi")
            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    orch = ChatOrchestrator(
        home,
        engine,
        WebChatConfig(mode="builtin"),
        builtin_backend_factory=lambda: _CardBackend(),
    )
    actor = _actor()
    with ChatStore(home / "data" / "bacmap.sqlite") as store:
        session = store.create_session(actor.user_id)

    offloaded: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        offloaded.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)
    events = _run(_collect(orch.stream_run(session.session_id, "hi", actor)))
    assert events[-1].type == "RUN_FINISHED"
    assert "_prepare_run" in offloaded
    assert "collect" in offloaded
    assert "persist" in offloaded


# ---- P1 #6: >64 KiB single-line stdout & LimitOverrunError handling -----------


def test_acp_and_pi_handle_lines_over_64kib(tmp_path: Path) -> None:
    big_text = "A" * 180_000

    acp_script = tmp_path / "big_acp.py"
    acp_script.write_text(
        "import json, sys\n"
        "big = 'A' * 180000\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':1}}), flush=True)\n"
        "    elif m == 'session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'sessionId':'s1'}}), flush=True)\n"
        "    elif m == 'session/prompt':\n"
        "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':big}}}}), flush=True)\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'stopReason':'end_turn'}}), flush=True)\n",
        encoding="utf-8",
    )
    acp_cfg = ExternalAgentConfig(
        id="dsh", name="DSH", protocol="dsh", command=[sys.executable, str(acp_script)]
    )
    acp_events = _run(_collect(AcpStdioBackend(acp_cfg, tmp_path).run_stream(_ctx(backend_id="dsh"))))
    assert acp_events[-1].type == "RUN_FINISHED"
    assert "".join(e.delta for e in acp_events if e.type == "TEXT_MESSAGE_CONTENT") == big_text

    pi_script = tmp_path / "big_pi.py"
    pi_script.write_text(
        "import json, sys\n"
        "big = 'A' * 180000\n"
        "for line in sys.stdin:\n"
        "    rec = json.loads(line)\n"
        "    if rec.get('type') == 'prompt':\n"
        "        print(json.dumps({'type':'response','id':rec['id'],'success':True}), flush=True)\n"
        "        print(json.dumps({'type':'message_update','assistantMessageEvent':{'type':'text_delta','delta':big}}), flush=True)\n"
        "        print(json.dumps({'type':'agent_end','willRetry':False}), flush=True)\n"
        "        print(json.dumps({'type':'agent_settled'}), flush=True)\n",
        encoding="utf-8",
    )
    pi_cfg = ExternalAgentConfig(
        id="pi", name="Pi", protocol="pi-rpc", command=[sys.executable, str(pi_script)]
    )
    pi_events = _run(_collect(PiRpcExternalBackend(pi_cfg, tmp_path).run_stream(_ctx(backend_id="pi"))))
    assert pi_events[-1].type == "RUN_FINISHED"
    assert "".join(e.delta for e in pi_events if e.type == "TEXT_MESSAGE_CONTENT") == big_text


def test_acp_and_pi_limit_overrun_produces_readable_run_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acp_mod, "_SUBPROCESS_STREAM_LIMIT", 128)
    monkeypatch.setattr(pi_mod, "_SUBPROCESS_STREAM_LIMIT", 128)

    acp_script = tmp_path / "overrun_acp.py"
    acp_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':1}}), flush=True)\n"
        "    elif m == 'session/new':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'sessionId':'s1'}}), flush=True)\n"
        "    elif m == 'session/prompt':\n"
        "        print('{' + 'x'*512 + '}', flush=True)\n",
        encoding="utf-8",
    )
    acp_cfg = ExternalAgentConfig(
        id="dsh", name="DSH", protocol="dsh", command=[sys.executable, str(acp_script)]
    )
    acp_events = _run(_collect(AcpStdioBackend(acp_cfg, tmp_path).run_stream(_ctx(backend_id="dsh"))))
    assert acp_events[-1].type == "RUN_ERROR"
    assert "16 MiB" in acp_events[-1].message

    pi_script = tmp_path / "overrun_pi.py"
    pi_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    rec = json.loads(line)\n"
        "    if rec.get('type') == 'prompt':\n"
        "        print('{' + 'x'*512 + '}', flush=True)\n",
        encoding="utf-8",
    )
    pi_cfg = ExternalAgentConfig(
        id="pi", name="Pi", protocol="pi-rpc", command=[sys.executable, str(pi_script)]
    )
    pi_events = _run(_collect(PiRpcExternalBackend(pi_cfg, tmp_path).run_stream(_ctx(backend_id="pi"))))
    assert pi_events[-1].type == "RUN_ERROR"
    assert "16 MiB" in pi_events[-1].message


# ---- P1 #7: AG-UI wire protocol alignment & fixes -----------------------------


def test_new_agui_v01_events_wire_format() -> None:
    events = [
        StepStartedEvent(stepName="step_a"),
        StepFinishedEvent(stepName="step_a"),
        ActivitySnapshotEvent(
            messageId="m1", activityType="search", content={"q": "sal"}
        ),
        ActivityDeltaEvent(
            messageId="m1", activityType="search", patch=[{"op": "replace", "path": "/q", "value": "ecoli"}]
        ),
        MessagesSnapshotEvent(messages=[{"role": "user", "content": "hi"}]),
    ]
    parsed = [json.loads(encode_sse(ev)[len("data: "):]) for ev in events]
    assert [p["type"] for p in parsed] == [
        "STEP_STARTED",
        "STEP_FINISHED",
        "ACTIVITY_SNAPSHOT",
        "ACTIVITY_DELTA",
        "MESSAGES_SNAPSHOT",
    ]
    assert parsed[0]["stepName"] == "step_a"
    assert parsed[2]["messageId"] == "m1" and parsed[2]["activityType"] == "search"
    assert parsed[3]["patch"][0]["op"] == "replace"
    assert parsed[4]["messages"][0]["role"] == "user"


def test_run_body_camel_case_and_oversized_message_http_400(
    web_home: tuple[Path, pytest.MonkeyPatch],
) -> None:
    camel = RunBody.model_validate({"message": "hi", "threadId": "t1", "runId": "r1"})
    assert camel.thread_id == "t1" and camel.run_id == "r1"
    snake = RunBody.model_validate({"message": "hi", "thread_id": "t2", "run_id": "r2"})
    assert snake.thread_id == "t2" and snake.run_id == "r2"

    home, monkeypatch = web_home
    cfg_path = home / "config.toml"
    cfg_path.write_text('[web.chat]\nmode = "builtin"\n', encoding="utf-8")
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_path))
    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url="http://127.0.0.1:8800")
    sid = client.post("/api/v1/chat/sessions", json={}).json()["session_id"]
    resp = client.post(
        f"/api/v1/chat/sessions/{sid}/run",
        json={"message": "x" * (MAX_MESSAGE_CHARS + 1), "threadId": "t1", "runId": "r1"},
    )
    assert resp.status_code == 400
    assert "too long" in resp.text


def test_pi_error_turn_never_emits_run_finished_and_toolcall_hygiene(
    tmp_path: Path,
) -> None:
    # 1) Full Pi run with turn_end stopReason=error followed by agent_settled
    pi_script = tmp_path / "err_pi.py"
    pi_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    rec = json.loads(line)\n"
        "    if rec.get('type') == 'prompt':\n"
        "        print(json.dumps({'type':'response','id':rec['id'],'success':True}), flush=True)\n"
        "        print(json.dumps({'type':'turn_end','message':{'role':'assistant','stopReason':'error','errorMessage':'401 unauthorized'}}), flush=True)\n"
        "        print(json.dumps({'type':'agent_end','willRetry':False}), flush=True)\n"
        "        print(json.dumps({'type':'agent_settled'}), flush=True)\n",
        encoding="utf-8",
    )
    cfg = ExternalAgentConfig(
        id="pi", name="Pi", protocol="pi-rpc", command=[sys.executable, str(pi_script)]
    )
    events = _run(_collect(PiRpcExternalBackend(cfg, tmp_path).run_stream(_ctx(backend_id="pi"))))
    types_seen = [e.type for e in events]
    assert "RUN_ERROR" in types_seen
    assert "RUN_FINISHED" not in types_seen

    # 2) Translator closes thinking/text on toolcall_start and ignores unknown toolcall_*
    tr = PiRpcEventTranslator(can_confirm=False)
    tr.translate({"type": "message_update", "assistantMessageEvent": {"type": "thinking_delta", "delta": "t"}})
    tr.translate({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "hi"}})
    start_ev = tr.translate({
        "type": "message_update",
        "assistantMessageEvent": {"type": "toolcall_start", "toolCallId": "tc1", "toolName": "f"},
    })
    assert [e.type for e in start_ev] == ["TEXT_MESSAGE_END", "TOOL_CALL_START"]
    assert tr.translate({
        "type": "message_update",
        "assistantMessageEvent": {"type": "toolcall_unknown", "toolCallId": "tc1"},
    }) == []
    end_ev = tr.translate({
        "type": "message_update",
        "assistantMessageEvent": {"type": "toolcall_end", "toolCallId": "tc1"},
    })
    assert [e.type for e in end_ev] == ["TOOL_CALL_END"]


def test_acp_translator_in_progress_and_late_raw_input() -> None:
    tr = AcpEventTranslator(can_confirm=False)
    e1 = tr.translate({
        "sessionUpdate": "tool_call",
        "toolCallId": "tc1",
        "title": "bio_x",
        "status": "pending",
    })
    assert [e.type for e in e1] == ["TOOL_CALL_START"]

    e2 = tr.translate({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc1",
        "status": "in_progress",
        "rawInput": {"sample": "S1"},
        "content": {"type": "text", "text": "working..."},
    })
    assert [e.type for e in e2] == ["TOOL_CALL_ARGS"]

    e3 = tr.translate({
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc1",
        "status": "completed",
        "rawOutput": "final answer",
    })
    assert [e.type for e in e3] == ["TOOL_CALL_END", "TOOL_CALL_RESULT"]
    assert e3[1].content == "final answer"


def test_sse_keepalive_emitted_during_slow_run(
    web_home: tuple[Path, pytest.MonkeyPatch],
) -> None:
    import bacmap.interfaces.web.chat as web_chat_mod

    home, monkeypatch = web_home
    cfg_path = home / "config.toml"
    cfg_path.write_text('[web.chat]\nmode = "builtin"\n', encoding="utf-8")
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_path))
    monkeypatch.setattr(web_chat_mod, "_SSE_KEEPALIVE_SECONDS", 0.05)

    class _SlowBackend:
        async def run_stream(self, ctx: ChatRunContext):
            yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
            await asyncio.sleep(0.16)
            yield TextMessageContentEvent(messageId="m1", delta="done")
            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    app.state.chat_orchestrator = ChatOrchestrator(
        home,
        engine,
        WebChatConfig(mode="builtin"),
        builtin_backend_factory=lambda: _SlowBackend(),
    )
    client = TestClient(app, base_url="http://127.0.0.1:8800")
    sid = client.post("/api/v1/chat/sessions", json={}).json()["session_id"]
    resp = client.post(f"/api/v1/chat/sessions/{sid}/run", json={"message": "wait"})
    assert resp.status_code == 200
    assert ": keepalive\n\n" in resp.text
    assert "RUN_FINISHED" in resp.text


# ---- P1 #8: Bounded queues, pool eviction & workspace cleanup -----------------


def test_bounded_queue_and_pool_eviction_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = pi_mod._PiProcess(["echo"], tmp_path)
    assert proc._records.maxsize == 2048

    killed: list[str] = []

    class _FakeProc:
        def __init__(self, label: str) -> None:
            self.label = label
            self.broken = False
            self.eof = False
            self.proc = types.SimpleNamespace(returncode=None, pid=999999)

        async def kill(self) -> None:
            self.broken = True
            killed.append(self.label)

    async def go() -> None:
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(acp_mod, "_POOL_IDLE_TTL_S", 10.0)
        monkeypatch.setattr(acp_mod, "_POOL_MAX_SIZE", 2)
        monkeypatch.setattr(acp_mod, "_proc_dead", lambda _p: False)

        old_proc: Any = _FakeProc("old")
        fresh_proc: Any = _FakeProc("fresh")
        old_entry = acp_mod._PoolEntry(old_proc)
        old_entry.last_used = time.monotonic() - 100.0
        fresh_entry = acp_mod._PoolEntry(fresh_proc)
        k_old = ("dsh", "s_old", loop)
        k_fresh = ("dsh", "s_fresh", loop)
        acp_mod._ACP_POOL[k_old] = old_entry
        acp_mod._ACP_POOL_LOCKS[k_old] = asyncio.Lock()
        acp_mod._ACP_POOL[k_fresh] = fresh_entry
        acp_mod._ACP_POOL_LOCKS[k_fresh] = asyncio.Lock()

        await acp_mod._evict_acp_pool(exclude_key=("dsh", "s_new", loop))
        assert k_old not in acp_mod._ACP_POOL
        assert k_old not in acp_mod._ACP_POOL_LOCKS
        assert "old" in killed
        assert k_fresh in acp_mod._ACP_POOL

    _run(go())


def test_delete_session_cleans_up_isolated_workspace(
    web_home: tuple[Path, pytest.MonkeyPatch],
) -> None:
    home, monkeypatch = web_home
    cfg_path = home / "config.toml"
    cfg_path.write_text('[web.chat]\nmode = "builtin"\n', encoding="utf-8")
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_path))
    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url="http://127.0.0.1:8800")

    sid = client.post("/api/v1/chat/sessions", json={}).json()["session_id"]
    ws = iso_mod.external_workspace(home, sid)
    assert ws.is_dir()

    resp = client.delete(f"/api/v1/chat/sessions/{sid}")
    assert resp.status_code == 200
    assert not ws.exists()
    assert (str(home.resolve()), sid) not in iso_mod._WORKSPACES


# ---- P2 #9: ACP HTTP+SSE adapter reliability ----------------------------------


def test_acp_http_multiline_sse_init_error_and_stream_error(tmp_path: Path) -> None:
    cfg = ExternalAgentConfig(
        id="dsh", name="DSH", protocol="dsh", url="http://127.0.0.1:3080/"
    )

    # 1) Multi-line SSE data frame
    frame1 = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "hs"}}, indent=2)
    frame2 = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "multiline ok"},
                }
            },
        },
        indent=2,
    )
    frame3 = json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}}, indent=2)

    def _to_sse(raw: str) -> str:
        return "\n".join(f"data: {line}" for line in raw.splitlines()) + "\n\n"

    body = _to_sse(frame1) + _to_sse(frame2) + _to_sse(frame3)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            payload = json.loads(request.content)
            if payload.get("method") == "initialize":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
                    headers={"Acp-Connection-Id": "c1"},
                )
            return httpx.Response(202)
        if request.method == "GET":
            return httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, content=body.encode()
            )
        return httpx.Response(200)

    ev_ok = _run(
        _collect(AcpHttpBackend(cfg, tmp_path, transport=httpx.MockTransport(ok_handler)).run_stream(_ctx(backend_id="dsh")))
    )
    assert ev_ok[-1].type == "RUN_FINISHED"
    assert "".join(e.delta for e in ev_ok if e.type == "TEXT_MESSAGE_CONTENT") == "multiline ok"

    # 2) JSON-RPC error in initialize response
    posted_methods: list[str] = []

    def init_err_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        posted_methods.append(payload.get("method", ""))
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "bad proto"}},
        )

    ev_init = _run(
        _collect(AcpHttpBackend(cfg, tmp_path, transport=httpx.MockTransport(init_err_handler)).run_stream(_ctx(backend_id="dsh")))
    )
    assert ev_init[-1].type == "RUN_ERROR"
    assert "bad proto" in ev_init[-1].message
    assert posted_methods == ["initialize"]

    # 3) HTTP 500 on GET /acp/stream surfaces immediately as RunErrorEvent
    def stream_err_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}},
            )
        if request.method == "GET":
            return httpx.Response(500, text="boom")
        return httpx.Response(200)

    ev_500 = _run(
        _collect(AcpHttpBackend(cfg, tmp_path, transport=httpx.MockTransport(stream_err_handler)).run_stream(_ctx(backend_id="dsh")))
    )
    assert ev_500[-1].type == "RUN_ERROR"


# ---- P2 #10: Error sanitization -----------------------------------------------


def test_error_sanitization_strips_host_paths_in_sse(
    web_home: tuple[Path, pytest.MonkeyPatch],
) -> None:
    cleaned = sanitize_error_message(
        "Failed reading /home/mark/secret/data.sqlite\nTraceback (most recent call last):\n  boom"
    )
    assert "/home/mark" not in cleaned
    assert "Traceback" not in cleaned
    assert "[path]" in cleaned

    home, monkeypatch = web_home
    cfg_path = home / "config.toml"
    cfg_path.write_text('[web.chat]\nmode = "builtin"\n', encoding="utf-8")
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_path))

    class _ExplodingBackend:
        async def run_stream(self, ctx: ChatRunContext):
            yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
            raise RuntimeError("secret failure at /home/mark/private/db.sqlite")

    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    app.state.chat_orchestrator = ChatOrchestrator(
        home,
        engine,
        WebChatConfig(mode="builtin"),
        builtin_backend_factory=lambda: _ExplodingBackend(),
    )
    client = TestClient(app, base_url="http://127.0.0.1:8800")
    sid = client.post("/api/v1/chat/sessions", json={}).json()["session_id"]
    resp = client.post(f"/api/v1/chat/sessions/{sid}/run", json={"message": "boom"})
    assert resp.status_code == 200
    assert "RUN_ERROR" in resp.text
    assert "/home/mark" not in resp.text
    assert "RuntimeError" in resp.text


# ---- P2 #11: Concurrency/TOCTOU & minor fixes ---------------------------------


def test_patch_session_rejects_backend_switch_while_active(
    web_home: tuple[Path, pytest.MonkeyPatch],
) -> None:
    home, monkeypatch = web_home
    cfg_path = home / "config.toml"
    cfg_path.write_text(
        '[web.chat]\nmode = "both"\n\n[[web.chat.external]]\n'
        'id = "dsh"\nname = "DSH"\nprotocol = "dsh"\n'
        'url = "http://127.0.0.1:3080/"\nallowed_roles = ["admin"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_path))
    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url="http://127.0.0.1:8800")

    sid = client.post("/api/v1/chat/sessions", json={}).json()["session_id"]
    orch = ChatOrchestrator(home, engine, WebChatConfig(mode="both"))
    key = orch.claim_active_run(sid)
    try:
        resp = client.patch(
            f"/api/v1/chat/sessions/{sid}", json={"backend_id": "dsh"}
        )
        assert resp.status_code == 409
    finally:
        orch.release_active_run(key)


def test_attachment_upload_disabled_and_session_quota(
    web_home: tuple[Path, pytest.MonkeyPatch], tmp_path: Path
) -> None:
    home, monkeypatch = web_home
    cfg_path = home / "config.toml"
    cfg_path.write_text('[web.chat]\nmode = "off"\n', encoding="utf-8")
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg_path))
    engine = eng.DbosTaskEngine(home)
    app = create_app(engine)
    client = TestClient(app, base_url="http://127.0.0.1:8800")
    sid = client.post("/api/v1/chat/sessions", json={}).json()["session_id"]

    resp = client.post(
        f"/api/v1/chat/sessions/{sid}/attachments",
        files={"file": ("a.csv", b"a,b\n1,2\n", "text/csv")},
    )
    assert resp.status_code == 403

    # Per-session attachment file count quota (max 20)
    store = ChatAttachmentStore(tmp_path / "att_home")
    for idx in range(20):
        store.save("cs_quota", f"f{idx}.csv", b"a,b\n1,2\n")
    with pytest.raises(ChatAttachmentError, match="limit"):
        store.save("cs_quota", "f20.csv", b"a,b\n1,2\n")


def test_tool_context_receives_actor_username_and_programmatic_web_auth(
    tmp_path: Path,
) -> None:
    from pydantic import BaseModel

    class _EmptyIn(BaseModel):
        pass

    seen_actors: list[str] = []

    def handler(inp: _EmptyIn, ctx: Any) -> ToolResult:
        seen_actors.append(ctx.actor)
        return ToolResult(ok=True, data={"ok": True})

    spec = ToolSpec(
        name="bio_actor_probe",
        version="1.0",
        description="probe",
        effect=Effect.READ,
        trust_layer=TrustLayer.L2,
        output_data_class=DataClass.D0,
        input_model=_EmptyIn,
        typed_handler=handler,
    )
    tool = BuiltinChatBackend._wrap_legacy(
        "bio_actor_probe", "probe", spec, actor="alice_bio"
    )
    assert json.loads(tool.function())["ok"] is True
    assert seen_actors == ["alice_bio"]

    # Programmatic web_auth_enabled=True disables allow_arbitrary_paths even without env var.
    home = tmp_path / "home"
    home.mkdir()
    chat_cfg = WebChatConfig().builtin.model_copy(
        update={"allow_arbitrary_paths": True}
    )
    backend_auth = BuiltinChatBackend(
        home,
        _stub_engine(home),
        _llm_config("local"),
        chat_cfg,
        web_auth_enabled=True,
    )
    assert backend_auth._allow_arbitrary_paths(_ctx(), "local") is False
    backend_no_auth = BuiltinChatBackend(
        home,
        _stub_engine(home),
        _llm_config("local"),
        chat_cfg,
        web_auth_enabled=False,
    )
    assert backend_no_auth._allow_arbitrary_paths(_ctx(), "local") is True


def test_auto_interpret_resolves_actual_task_type_and_uses_rbac(
    tmp_path: Path,
) -> None:
    (tmp_path / "data").mkdir()
    db_path = tmp_path / "data" / "bacmap.sqlite"
    events_db = tmp_path / "tasks.sqlite"
    migrate(db_path, data_migrations())

    with sqlite3.connect(events_db) as conn:
        conn.execute(TASKS_DDL)
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, created_at, updated_at)"
            " VALUES ('t_mine_1', 'mine', 'succeeded', '2026-01-01', '2026-01-01')"
        )
    EventLog(events_db).append(
        EventType.TASK_STATE, task_id="t_mine_1", payload={"state": "succeeded"}
    )
    with ChatStore(db_path) as store:
        sess = store.create_session("local", backend_id="builtin")
        store.link_task(sess.session_id, "local", "t_mine_1")

    pending, _cursor = scan_pending(db_path, events_db, after=0)
    assert len(pending) == 1
    assert pending[0][1] == "t_mine_1"
    assert pending[0][2] == "mine"

    with UserService(db_path) as users:
        analyst = users.create("ana", "Str0ng!pass", Role.ANALYST)
        regular = users.create("usr", "Str0ng!pass", Role.USER)
    ana_actor = actor_for_owner(db_path, analyst.user_id)
    usr_actor = actor_for_owner(db_path, regular.user_id)
    assert ana_actor is not None
    assert ana_actor.can_read_all is True
    assert ana_actor.can_confirm_plans is True
    assert ana_actor.internal_role == ""
    assert usr_actor is not None
    assert usr_actor.can_read_all is False
    assert usr_actor.can_confirm_plans is False
    assert usr_actor.internal_role == ""
