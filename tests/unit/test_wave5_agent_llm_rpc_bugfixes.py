"""Wave 5 Batch 5A regression tests: Agent Chat, External RPC, LLM & Sandbox env_build."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from bacmap.agent.chat import acp, auto_interpret, external, pi_rpc
from bacmap.agent.chat.config import ExternalAgentConfig, WebChatConfig
from bacmap.agent.chat.service import ChatOrchestrator
from bacmap.agent.chat.types import ChatActor, ChatMessage, ChatRunContext, PageContext
from bacmap.agent.interpret import InterpretationOutput, generate_interpretation_result
from bacmap.agent.llm.concurrency import EndpointLimiter
from bacmap.agent.llm.endpoints import DataPolicy, LlmConfig, LlmEndpoint
from bacmap.agent.llm.gateway import DataClassViolationError, LlmGateway
from bacmap.agent.sandbox.env_build import validate_env_build_mirrors
from bacmap.store.chat import ChatStore
from bacmap.store.users import UserService
from bacmap.tasks.events import EventLog, EventType
from bacmap.tools.spec import DataClass


class _DummyOut(BaseModel):
    ok: bool = True


def _actor() -> ChatActor:
    return ChatActor(
        user_id="u1",
        username="alice",
        role="analyst",
        can_read_all=True,
        can_confirm_plans=False,
        is_admin=False,
    )


# ---------------------------------------------------------------------------
# W5-S1-1 (P0): _classify_outbound_prompt ADR-16 bypass in gateway.py
# ---------------------------------------------------------------------------


def test_w5_s1_1_import_mapping_prefix_and_extra_keys_cannot_bypass_adr16() -> None:
    calls: list[str] = []

    class _StubAgent:
        def run_sync(self, prompt: str) -> Any:
            calls.append(prompt)

            class _Res:
                output = _DummyOut()

            return _Res()

    cfg = LlmConfig(
        endpoints={
            "cloud": LlmEndpoint(
                name="cloud",
                model="gpt-4o-mini",
                base_url="https://api.example.com/v1",
                location="cloud",
            )
        },
        routing={"import_mapping": "cloud"},
        policy=DataPolicy(
            cloud_max_data_class=DataClass.D1, ai_max_data_class=DataClass.D4
        ),
    )
    gw = LlmGateway(cfg, agent_factory=lambda _ep, _ot: _StubAgent())

    # 1. D4 PII smuggled in prefix before 批次（JSON）：
    smuggled_prefix = (
        "患者张三 13800138000\n批次（JSON）：\n"
        '{"scope":"schema-and-aggregates","layers":{}}'
    )
    with pytest.raises(DataClassViolationError):
        gw.structured("import_mapping", smuggled_prefix, _DummyOut, data_class=DataClass.D1)

    # 2. D4 PII smuggled inside target_fields / extra JSON keys
    smuggled_fields = (
        "你是湿实验表格字段映射顾问。\n批次（JSON）：\n"
        + json.dumps(
            {
                "scope": "schema-and-aggregates",
                "target_fields": {"isolate": ["13800138000"]},
                "truncated": False,
                "layers": {},
            },
            ensure_ascii=False,
        )
    )
    with pytest.raises(DataClassViolationError):
        gw.structured("import_mapping", smuggled_fields, _DummyOut, data_class=DataClass.D1)

    assert calls == []


# ---------------------------------------------------------------------------
# W5-S1-2 (P0): AutoInterpreter unattended external harness execution
# ---------------------------------------------------------------------------


def test_w5_s1_2_auto_interpreter_never_executes_external_harness(tmp_path: Path) -> None:
    home = tmp_path
    db = home / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    events_db = home / "tasks.sqlite"
    with UserService(db) as users:
        u = users.create("alice", "password123", role="admin")

    ext_calls: list[str] = []

    class _CountingExternal:
        async def run_stream(self, ctx: ChatRunContext) -> Any:
            ext_calls.append(ctx.session_id)
            from bacmap.agent.chat.agui import RunFinishedEvent

            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    class _StubBuiltin:
        async def run_stream(self, ctx: ChatRunContext) -> Any:
            from bacmap.agent.chat.agui import RunFinishedEvent

            yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

    chat_cfg = WebChatConfig(
        mode="both",
        default_backend="dsh",
        external=[
            ExternalAgentConfig(
                id="dsh",
                name="DSH",
                protocol="dsh",
                url="http://127.0.0.1:3080/",
            )
        ],
    )

    with ChatStore(db) as store:
        # Case A: empty backend_id under default_backend="dsh"
        sess_empty = store.create_session(
            owner_user_id=u.user_id,
            title="t1",
            backend_id="",
        )
        store.link_task(sess_empty.session_id, u.user_id, "task-a")
        # Case B: initially builtin, switched to dsh before _interpret executes (TOCTOU)
        sess_switched = store.create_session(
            owner_user_id=u.user_id,
            title="t2",
            backend_id="builtin",
        )
        store.link_task(sess_switched.session_id, u.user_id, "task-b")

    EventLog(events_db).append(
        EventType.TASK_STATE,
        task_id="task-a",
        payload={"state": "succeeded", "task_type": "analyze"},
    )
    EventLog(events_db).append(
        EventType.TASK_STATE,
        task_id="task-b",
        payload={"state": "succeeded", "task_type": "analyze"},
    )

    def _make_orch() -> ChatOrchestrator:
        return ChatOrchestrator(
            home,
            None,
            chat_cfg,
            builtin_backend_factory=lambda: _StubBuiltin(),
            external_backend_factory=lambda _bid: _CountingExternal(),
            check_builtin_availability=False,
        )

    interp = auto_interpret.AutoInterpreter(home, _make_orch)
    # Switch sess_switched to "dsh" before _interpret runs (simulates TOCTOU)
    with ChatStore(db) as store:
        store.update_session(sess_switched.session_id, u.user_id, backend_id="dsh")

    interp._interpret(sess_switched.session_id, "task-b", "analyze", u.user_id)
    assert ext_calls == []


# ---------------------------------------------------------------------------
# W5-S1-3 (P1): AcpHttpBackend must set trust_env=False and follow_redirects=False
# ---------------------------------------------------------------------------


def test_w5_s1_3_acp_http_backend_disables_trust_env_and_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_kwargs: list[dict[str, Any]] = []
    real_async_client = httpx.AsyncClient

    class _SpyClient(real_async_client):  # type: ignore[misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured_kwargs.append(dict(kwargs))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(acp.httpx, "AsyncClient", _SpyClient)
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:8080")

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "stop"}})

    cfg = ExternalAgentConfig(
        id="dsh",
        name="DSH",
        protocol="dsh",
        url="http://127.0.0.1:3080/",
    )
    backend = acp.AcpHttpBackend(cfg, tmp_path, transport=httpx.MockTransport(_handler))
    ctx = ChatRunContext(
        session_id="s1",
        thread_id="t1",
        run_id="r1",
        message="hi",
        actor=_actor(),
        backend_id="dsh",
    )

    async def _run() -> None:
        async for _ in backend.run_stream(ctx):
            pass

    asyncio.run(_run())
    assert captured_kwargs
    assert captured_kwargs[0].get("trust_env") is False
    assert captured_kwargs[0].get("follow_redirects") is False


# ---------------------------------------------------------------------------
# W5-S1-4 (P1): env_build.py proxy & mirror URL shell/Dockerfile injection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mirrors": [], "needs_base": True, "proxy": 'http://p:8080";$(id)'},
        {"mirrors": [], "needs_base": True, "proxy": "file:///etc/passwd"},
        {"mirrors": ['https://mirror.local/pypi";$(id)'], "needs_pip": True},
        {"mirrors": ["http://:8080/pypi"], "needs_pip": True},
        {"mirrors": ["https://user:pass@mirror.local/pypi"], "needs_pip": True},
        {"mirrors": ["https://mirror.local/pypi\x7f"], "needs_pip": True},
    ],
)
def test_w5_s1_4_env_build_rejects_unsafe_mirror_and_proxy_urls(
    kwargs: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        validate_env_build_mirrors(**kwargs)


# ---------------------------------------------------------------------------
# W5-S1-5 (P1): key_findings must be checked by C5 analysis_claims gate
# ---------------------------------------------------------------------------


def test_w5_s1_5_interpret_gates_key_findings_against_hallucinations() -> None:
    class _StubGateway:
        def structured(self, **_kwargs: Any) -> InterpretationOutput:
            return InterpretationOutput(
                interpretation_text="The isolate is Salmonella enterica ST11.",
                key_findings=["Carries blaKPC-2 resistance gene and MLST ST999."],
            )

        def routing_info(self, _purpose: str) -> dict[str, str]:
            return {"endpoint": "local", "model": "qwen", "location": "local"}

    summary = {
        "sample": "S1",
        "steps": {
            "species": {"species": "Salmonella enterica"},
            "mlst": {
                "st": "11",
                "alleles": {
                    "aroC": "10",
                    "dnaN": "7",
                    "hemD": "12",
                    "hisD": "9",
                    "purE": "5",
                    "sucA": "9",
                    "thrA": "2",
                },
            },
            "serotype": {"value": "Typhimurium"},
            "amr": {"status": "ran", "card": []},
        },
    }
    res = generate_interpretation_result(summary, "S1", _StubGateway())  # type: ignore[arg-type]
    assert res is not None
    assert res.displayable is False
    assert res.output is None


# ---------------------------------------------------------------------------
# W5-S1-6 (P1): Infinite spawn loop on immediately exiting subprocesses
# ---------------------------------------------------------------------------


def test_w5_s1_6_immediately_dead_subprocess_does_not_loop_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = ChatRunContext(
        session_id="s-dead",
        thread_id="t1",
        run_id="r1",
        message="hello",
        actor=_actor(),
        backend_id="pi",
    )

    # 1. PiRpcExternalBackend
    pi_cfg = ExternalAgentConfig(id="pi", name="Pi", protocol="pi-rpc", command=["pi"])
    pi_backend = pi_rpc.PiRpcExternalBackend(pi_cfg, tmp_path)
    pi_acquires = 0

    async def _fake_pi_acquire(_ctx: ChatRunContext) -> Any:
        nonlocal pi_acquires
        pi_acquires += 1
        await asyncio.sleep(0)
        if pi_acquires > 5:
            raise AssertionError("PiRpcExternalBackend entered infinite spawn loop")
        proc = pi_rpc._PiProcess(["pi"], tmp_path)
        proc.broken = True
        return ("pi", "s-dead", asyncio.get_running_loop()), pi_rpc._PiPoolEntry(proc), True

    monkeypatch.setattr(pi_backend, "_acquire", _fake_pi_acquire)

    async def _collect_pi() -> list[Any]:
        return [ev async for ev in pi_backend.run_stream(ctx)]

    pi_events = asyncio.run(asyncio.wait_for(_collect_pi(), timeout=1.0))
    assert pi_acquires == 1
    assert any(getattr(ev, "type", "") == "RUN_ERROR" for ev in pi_events)

    # 2. AcpStdioBackend
    acp_cfg = ExternalAgentConfig(id="dsh", name="DSH", protocol="dsh", command=["dsh"])
    acp_backend = acp.AcpStdioBackend(acp_cfg, tmp_path)
    acp_acquires = 0

    async def _fake_acp_acquire(_ctx: ChatRunContext) -> Any:
        nonlocal acp_acquires
        acp_acquires += 1
        await asyncio.sleep(0)
        if acp_acquires > 5:
            raise AssertionError("AcpStdioBackend entered infinite spawn loop")
        proc = acp._AcpProcess(["dsh"], tmp_path)
        proc.broken = True
        return ("dsh", "s-dead", asyncio.get_running_loop()), acp._PoolEntry(proc), True

    monkeypatch.setattr(acp_backend, "_acquire", _fake_acp_acquire)

    async def _collect_acp() -> list[Any]:
        return [ev async for ev in acp_backend.run_stream(ctx)]

    acp_events = asyncio.run(asyncio.wait_for(_collect_acp(), timeout=1.0))
    assert acp_acquires == 1
    assert any(getattr(ev, "type", "") == "RUN_ERROR" for ev in acp_events)


# ---------------------------------------------------------------------------
# W5-S1-7 (P1): PiRpcExternalBackend._agent_end_events stream desync
# ---------------------------------------------------------------------------


def test_w5_s1_7_pi_agent_end_drains_intermediate_records_before_settled(
    tmp_path: Path,
) -> None:
    cfg = ExternalAgentConfig(id="pi", name="Pi", protocol="pi-rpc", command=["pi"])
    backend = pi_rpc.PiRpcExternalBackend(cfg, tmp_path)
    proc = pi_rpc._PiProcess(["pi"], tmp_path)
    ctx1 = ChatRunContext(
        session_id="s-sync",
        thread_id="t1",
        run_id="r1",
        message="turn 1",
        actor=_actor(),
        backend_id="pi",
    )
    ctx2 = ChatRunContext(
        session_id="s-sync",
        thread_id="t1",
        run_id="r2",
        message="turn 2",
        actor=_actor(),
        backend_id="pi",
    )

    async def _run() -> tuple[list[Any], list[Any]]:
        turn1_records = [
            {"type": "response", "command": "prompt", "success": True},
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "turn1-text"},
            },
            {"type": "agent_end", "willRetry": False},
            {"type": "turn_end"},
            {"type": "agent_settled"},
            # Turn 2:
            {"type": "response", "command": "prompt", "success": True},
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "turn2-text"},
            },
            {"type": "agent_end", "willRetry": False},
            {"type": "agent_settled"},
        ]
        for rec in turn1_records:
            await proc._records.put(rec)

        t1 = pi_rpc.PiRpcEventTranslator(can_confirm=False)
        ev1 = [ev async for ev in backend._read_events(proc, 1, t1, ctx1)]
        t2 = pi_rpc.PiRpcEventTranslator(can_confirm=False)
        ev2 = [ev async for ev in backend._read_events(proc, 2, t2, ctx2)]
        return ev1, ev2

    ev1, ev2 = asyncio.run(_run())
    deltas1 = [
        getattr(e, "delta", "")
        for e in ev1
        if getattr(e, "type", "") == "TEXT_MESSAGE_CONTENT"
    ]
    deltas2 = [
        getattr(e, "delta", "")
        for e in ev2
        if getattr(e, "type", "") == "TEXT_MESSAGE_CONTENT"
    ]
    assert "".join(deltas1) == "turn1-text"
    assert "".join(deltas2) == "turn2-text"


# ---------------------------------------------------------------------------
# W5-S1-8 (P1): EndpointLimiter concurrency violation on dynamic set_limit
# ---------------------------------------------------------------------------


def test_w5_s1_8_endpoint_limiter_enforces_in_use_across_limit_changes() -> None:
    lim = EndpointLimiter(2)
    assert lim._try_acquire() is True
    assert lim._try_acquire() is True
    lim.set_limit(1)
    lim._release()  # 1 slot still active; limit is 1 -> must NOT admit another
    assert lim._try_acquire() is False
    # Raising limit back to 2 while 1 is active allows exactly 1 more (total 2), not 2 more
    lim.set_limit(2)
    assert lim._try_acquire() is True
    assert lim._try_acquire() is False


# ---------------------------------------------------------------------------
# W5-S1-9 (P1): ADR-16 D3/D4 PageContext & untagged history egress to external
# ---------------------------------------------------------------------------


def test_w5_s1_9_external_prompt_filters_d3_d4_page_context_and_untagged_history() -> None:
    ctx = ChatRunContext(
        session_id="s-ext",
        thread_id="t1",
        run_id="r1",
        message="请帮我看一下",
        actor=_actor(),
        backend_id="dsh",
        page_context=PageContext(
            route="/specimens/P-001",
            entity_type="specimen",
            entity_id="P-001",
            data_class="D4",
        ),
        history=[
            ChatMessage(
                message_id="m1",
                session_id="s-ext",
                role="user",
                content="患者张三 13800138000",
                backend_id="",
                created_at="2026-01-01T00:00:00Z",
            ),
            ChatMessage(
                message_id="m2",
                session_id="s-ext",
                role="user",
                content="继续分析",
                backend_id="",
                created_at="2026-01-01T00:00:01Z",
            ),
            ChatMessage(
                message_id="m3",
                session_id="s-ext",
                role="assistant",
                content="已分析",
                backend_id="builtin",
                created_at="2026-01-01T00:00:02Z",
            ),
        ],
    )
    rendered = external.format_prompt_with_context(ctx, backend_id="dsh")
    assert "P-001" not in rendered
    assert "13800138000" not in rendered
    assert "患者张三" not in rendered


# ---------------------------------------------------------------------------
# W5-S1-10 (P1): AcpHttpBackend._pump_stream unbounded SSE line/frame DoS
# ---------------------------------------------------------------------------


def test_w5_s1_10_acp_http_sse_enforces_line_and_frame_byte_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acp, "_SUBPROCESS_STREAM_LIMIT", 1024)

    class _OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield b"data: " + b"x" * 2048 + b"\n\n"

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, stream=_OversizedStream())
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    cfg = ExternalAgentConfig(id="dsh", name="DSH", protocol="dsh", url="http://127.0.0.1:3080/")
    backend = acp.AcpHttpBackend(cfg, tmp_path, transport=httpx.MockTransport(_handler))

    async def _run() -> tuple[list[str], list[Any]]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=16)
        ready = asyncio.Event()
        errors: list[str] = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_handler), trust_env=False
        ) as client:
            await backend._pump_stream(client, {}, q, ready, errors)
        items: list[Any] = []
        while not q.empty():
            items.append(q.get_nowait())
        return errors, items

    errors, items = asyncio.run(_run())
    assert errors, "oversized SSE line/frame must record an error instead of buffering unboundedly"
    assert items == [None]


# ---------------------------------------------------------------------------
# W5-S1-11 (P2): Malformed ACP JSON-RPC payloads must not raise AttributeError
# ---------------------------------------------------------------------------


def test_w5_s1_11_malformed_acp_jsonrpc_payloads_handled_safely() -> None:
    res1 = acp._decide_permission(["not-a-dict"], auto_approve=False)  # type: ignore[arg-type]
    assert res1 == {"outcome": {"outcome": "cancelled"}}
    res2 = acp._decide_permission(
        {"toolCall": "bash", "options": ["bad", {"kind": "reject_once", "optionId": "no"}]},
        auto_approve=False,
    )
    assert res2["outcome"]["outcome"] == "selected"
    assert res2["outcome"]["optionId"] == "no"

    class _FakeProc:
        def __init__(self) -> None:
            self.broken = False
            self._msgs: list[dict[str, Any]] = [
                {"jsonrpc": "2.0", "method": "session/update", "params": ["not-a-dict"]},
                {"jsonrpc": "2.0", "id": 1, "result": {}},
            ]

        async def _readline(self) -> dict[str, Any] | None:
            return self._msgs.pop(0) if self._msgs else None

    ctx = ChatRunContext(
        session_id="s1",
        thread_id="t1",
        run_id="r1",
        message="hi",
        actor=_actor(),
        backend_id="dsh",
    )

    backend = acp.AcpStdioBackend(
        ExternalAgentConfig(id="dsh", name="DSH", protocol="dsh", command=["dsh"]),
        Path("/tmp"),
    )

    async def _run() -> list[Any]:
        return [
            ev
            async for ev in backend._read_prompt_events(
                _FakeProc(),  # type: ignore[arg-type]
                1,
                acp.AcpEventTranslator(can_confirm=False),
                ctx=ctx,
            )
        ]

    events = asyncio.run(_run())
    assert any(getattr(e, "type", "") == "RUN_FINISHED" for e in events)


# ---------------------------------------------------------------------------
# W5-S1-12 (P2): Lock map leak on failed startup & closed-loop pool eviction
# ---------------------------------------------------------------------------


def test_w5_s1_12_pool_lock_cleanup_and_closed_loop_eviction(tmp_path: Path) -> None:
    acp._ACP_POOL.clear()
    acp._ACP_POOL_LOCKS.clear()
    pi_rpc._PI_POOL.clear()
    pi_rpc._PI_POOL_LOCKS.clear()

    ctx = ChatRunContext(
        session_id="s-fail",
        thread_id="t1",
        run_id="r1",
        message="hi",
        actor=_actor(),
        backend_id="dsh",
    )
    bad_acp = ExternalAgentConfig(
        id="dsh", name="DSH", protocol="dsh", command=["/nonexistent-bacmap-bin-xyz"]
    )
    bad_pi = ExternalAgentConfig(
        id="pi", name="Pi", protocol="pi-rpc", command=["/nonexistent-bacmap-bin-xyz"]
    )

    async def _fail_both() -> None:
        async for _ in acp.AcpStdioBackend(bad_acp, tmp_path).run_stream(ctx):
            pass
        async for _ in pi_rpc.PiRpcExternalBackend(bad_pi, tmp_path).run_stream(ctx):
            pass

    asyncio.run(_fail_both())
    assert len(acp._ACP_POOL_LOCKS) == 0
    assert len(pi_rpc._PI_POOL_LOCKS) == 0

    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    acp_key = ("dsh", "old", closed_loop)
    pi_key = ("pi", "old", closed_loop)
    acp._ACP_POOL[acp_key] = acp._PoolEntry(acp._AcpProcess(["dsh"], tmp_path))
    pi_rpc._PI_POOL[pi_key] = pi_rpc._PiPoolEntry(pi_rpc._PiProcess(["pi"], tmp_path))

    async def _evict() -> None:
        await acp._evict_acp_pool()
        await pi_rpc._evict_pi_pool()

    asyncio.run(_evict())
    assert acp_key not in acp._ACP_POOL
    assert pi_key not in pi_rpc._PI_POOL
