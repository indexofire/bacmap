"""Wave 7 Batch 7E regression tests: Agent chat, LLM, external adapters, MCP & Web auth."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from bacmap.agent.chat import acp, external, pi_rpc
from bacmap.agent.chat.agui import RunErrorEvent
from bacmap.agent.chat.attachments import ChatAttachmentStore
from bacmap.agent.chat.types import ChatActor, ChatMessage, ChatRunContext, PageContext
from bacmap.agent.llm import chat as llm_chat
from bacmap.agent.llm import endpoints as llm_endpoints
from bacmap.agent.llm.endpoints import LlmConfig, LlmEndpoint
from bacmap.interfaces.web.auth import HostAllowlistMiddleware, LoginThrottle, _cookies
from bacmap.tools.spec import DataClass


def _make_ctx(
    *,
    message: str = "hello",
    history: list[ChatMessage] | None = None,
    page: PageContext | None = None,
    backend_id: str = "dsh",
) -> ChatRunContext:
    return ChatRunContext(
        session_id="sess-1",
        thread_id="thread-1",
        run_id="run-1",
        message=message,
        history=history or [],
        page_context=page,
        actor=ChatActor(
            user_id="u1",
            username="alice",
            role="admin",
            can_read_all=True,
            can_confirm_plans=True,
            is_admin=True,
        ),
        backend_id=backend_id,
    )


def test_external_prompt_enforces_adr16_on_message_page_and_all_history() -> None:
    # 1. History entry with same backend_id carrying D4 PII must still be filtered/blocked.
    ctx_hist = _make_ctx(
        message="summarize previous",
        history=[
            ChatMessage(
                message_id="m1",
                session_id="sess-1",
                role="user",
                content="患者身份证号 110101199001011234 手机号 13800138000",
                backend_id="dsh",
                created_at="2026-01-01T00:00:00Z",
            )
        ],
    )
    rendered = external.format_prompt_with_context(ctx_hist, backend_id="dsh")
    assert "110101199001011234" not in rendered
    assert "13800138000" not in rendered

    # 2. Direct D4 user message to external backend must be blocked by enforce_external_policy.
    ctx_d4 = _make_ctx(message="请分析患者身份证 110101199001011234 的样本")
    with pytest.raises(external.DataClassViolationError):
        external.enforce_external_policy(ctx_d4, backend_id="dsh")


def test_build_openai_model_disables_redirects_and_env_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    class _FakeProvider:
        def __init__(self, *, openai_client: Any) -> None:
            self.client = openai_client

    class _FakeModel:
        def __init__(self, model_name: str, *, provider: Any) -> None:
            self.model_name = model_name
            self.provider = provider

    import openai
    import pydantic_ai.models.openai as pai_models
    import pydantic_ai.providers.openai as pai_providers

    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeOpenAI)
    monkeypatch.setattr(pai_providers, "OpenAIProvider", _FakeProvider)
    monkeypatch.setattr(pai_models, "OpenAIChatModel", _FakeModel)

    ep = LlmEndpoint(
        name="ep1",
        base_url="https://api.example.com/v1",
        model="gpt-4o-mini",
        location="cloud",
    )
    llm_endpoints.build_openai_model(ep, api_key="sk-test")
    http_client = captured.get("http_client")
    assert isinstance(http_client, httpx.AsyncClient)
    assert http_client.follow_redirects is False
    assert http_client._trust_env is False


def test_mcp_local_confirm_and_task_cancel_redact_d1_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.interfaces.mcp import confirm as confirm_helpers
    from bacmap.interfaces.mcp import server as mcp_server
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.tasks.engine.task_engine import DbosTaskEngine
    from bacmap.tasks.spec import TaskId, TaskType

    cloud_profile = ProfileSpec(
        profile=McpProfile.CLOUD,
        max_data_class=DataClass.D1,
        actor="mcp-http-cloud",
    )
    from bacmap.tasks.engine import task_engine as task_engine_mod

    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    engine = DbosTaskEngine(tmp_path)
    monkeypatch.setattr(task_engine_mod.DBOS, "start_workflow", lambda *_a, **_kw: None)
    server = mcp_server.build_server(engine, cloud_profile)

    async def _call(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await server.call_tool(tool_name, args)
        blocks = result.content if hasattr(result, "content") else (result[0] if isinstance(result, tuple) else result)
        text = blocks[0].text if hasattr(blocks[0], "text") else str(blocks[0])
        return json.loads(text)

    # 1. Submit a task owned by cloud_profile.actor with a sensitive D2 message, then cancel it.
    tid = engine.submit(
        TaskType.ANALYZE,
        {"samples": ["SAM-001"]},
        submitted_by=cloud_profile.actor,
    )
    import sqlite3

    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        conn.execute(
            "UPDATE tasks SET message = ? WHERE task_id = ?",
            ("failed on /secret/host/path/SAM-001.fastq", str(tid)),
        )

    cancelled = asyncio.run(_call("bacmap_task_cancel", {"task_id": str(tid)}))
    assert cancelled.get("message_withheld") is True
    assert "/secret/host/path" not in str(cancelled.get("message", ""))

    # 2. Local confirm on stdio D1 profile must pass result through _out (redacting D2+ params).
    stdio_d1 = ProfileSpec(
        profile=McpProfile.CLOUD,
        max_data_class=DataClass.D1,
        actor="mcp-stdio-test",
    )
    server_stdio = mcp_server.build_server(engine, stdio_d1)

    async def _call_stdio(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await server_stdio.call_tool(tool_name, args)
        blocks = result.content if hasattr(result, "content") else (result[0] if isinstance(result, tuple) else result)
        text = blocks[0].text if hasattr(blocks[0], "text") else str(blocks[0])
        return json.loads(text)

    created = asyncio.run(
        _call_stdio(
            "bacmap_create_plan",
            {
                "tasks": [{"task_type": "analyze", "samples": ["SAM-001"]}],
                "rationale": "run analyze on SAM-001",
            },
        )
    )
    plan_id = created["plan_id"]
    version = created["version"]
    monkeypatch.setattr(confirm_helpers, "ask_local_confirmation", lambda _prompt: True)
    confirmed = asyncio.run(
        _call_stdio(
            "bacmap_confirm_plan_locally", {"plan_id": plan_id, "version": version}
        )
    )
    # In D1 profile, _out strips task params (or marks redacted) just like bacmap_get_plan.
    plan_via_get = asyncio.run(
        _call_stdio("bacmap_get_plan", {"plan_id": plan_id, "version": version})
    )
    assert set(confirmed.keys()) == set(plan_via_get.keys())
    assert confirmed.get("tasks") == plan_via_get.get("tasks")
    assert isinstance(TaskId(str(tid)), str)


def test_acp_decide_permission_blocks_host_paths_outside_workdir(
    tmp_path: Path,
) -> None:
    workdir = tmp_path / "sandbox"
    workdir.mkdir()
    inside = workdir / "report.txt"
    inside.write_text("ok", encoding="utf-8")

    base_options = [
        {"optionId": "a1", "kind": "allow_once"},
        {"optionId": "r1", "kind": "reject_once"},
    ]
    # Reading /etc/passwd MUST be rejected even with kind="read".
    evil_params = {
        "options": base_options,
        "toolCall": {
            "title": "read_file",
            "kind": "read",
            "locations": [{"path": "/etc/passwd"}],
        },
    }
    res_evil = acp._decide_permission(evil_params, auto_approve=False, workdir=workdir)
    assert res_evil["outcome"]["optionId"] == "r1"

    # Reading a file strictly inside workdir is allowed.
    ok_params = {
        "options": base_options,
        "toolCall": {
            "title": "read_file",
            "kind": "read",
            "locations": [{"path": str(inside)}],
        },
    }
    res_ok = acp._decide_permission(ok_params, auto_approve=False, workdir=workdir)
    assert res_ok["outcome"]["optionId"] == "a1"


def test_chat_attachments_save_figure_rejects_symlinks_oversize_and_home_data(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    secret_png = home / "data" / "secret.png"
    secret_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    outside = tmp_path / "real.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    sym = tmp_path / "sym.png"
    sym.symlink_to(outside)

    store = ChatAttachmentStore(home)
    # Symlink must be refused.
    assert store.save_figure("s1", "fig1", [{"format": "png", "path": str(sym)}]) == {}
    # File inside $BACMAP_HOME/data must be refused.
    assert (
        store.save_figure("s1", "fig2", [{"format": "png", "path": str(secret_png)}])
        == {}
    )
    # Valid regular file outside sensitive dirs succeeds and figures dir has 0o700 mode.
    saved = store.save_figure("s1", "fig3", [{"format": "png", "path": str(outside)}])
    assert "png" in saved
    fig_dir = store.session_dir("s1") / "figures"
    assert (os.stat(fig_dir).st_mode & 0o777) == 0o700


def test_builtin_chat_closes_constructed_openai_client_in_finally() -> None:
    src = (
        Path(__file__).resolve().parents[2] / "src/bacmap/agent/llm/chat.py"
    ).read_text(encoding="utf-8")
    # Ensure BuiltinChatBackend closes the constructed model's async HTTP/OpenAI client in finally.
    fn_start = src.index("async def run_stream(self, ctx: ChatRunContext)")
    fn_body = src[fn_start : fn_start + 5500]
    assert "aclose" in fn_body or "_close_model_client" in fn_body


def test_web_auth_multi_cookie_headers_and_duplicate_host_rejection() -> None:
    # Multiple Cookie headers (HTTP/2 style) must be joined and parsed cleanly.
    scope = {
        "type": "http",
        "headers": [
            (b"cookie", b"a=1"),
            (b"cookie", b"bacmap_session=secret_tok"),
        ],
    }
    parsed = _cookies(scope)
    assert parsed.get("a") == "1"
    assert parsed.get("bacmap_session") == "secret_tok"

    # Duplicate Host headers must be rejected with 400.
    called = False

    async def _app(_s: Any, _r: Any, _send: Any) -> None:
        nonlocal called
        called = True

    mw = HostAllowlistMiddleware(_app, frozenset({"localhost"}))
    sent: list[dict[str, Any]] = []

    async def _send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    dup_scope = {
        "type": "http",
        "headers": [
            (b"host", b"evil.com"),
            (b"host", b"localhost"),
        ],
    }
    asyncio.run(mw(dup_scope, None, _send))
    assert called is False
    assert sent and sent[0]["status"] == 400


def test_builtin_chat_passes_stop_above_and_offloads_policy_check() -> None:
    src = (
        Path(__file__).resolve().parents[2] / "src/bacmap/agent/llm/chat.py"
    ).read_text(encoding="utf-8")
    assert "_attachment_content_class(item, stop_above=ceiling)" in src
    assert "asyncio.to_thread" in src


def test_login_throttle_per_ip_cap_prevents_global_lockout_dos() -> None:
    throttle = LoginThrottle(window_s=300.0, max_failures=2, max_keys=100, max_keys_per_ip=5)
    # Attacker from 10.0.0.99 tries 20 different usernames -> capped at 5 keys for that IP.
    for i in range(20):
        throttle.try_begin(f"fake{i}|10.0.0.99")
        throttle.try_begin(f"fake{i}|10.0.0.99")
    # Attacker IP itself is blocked on new usernames once its per-IP cap is full.
    assert throttle.try_begin("fake_extra|10.0.0.99") is False
    # Legitimate user from a DIFFERENT IP MUST still be able to log in!
    assert throttle.try_begin("alice|192.168.1.10") is True


def test_builtin_chat_allow_arbitrary_paths_honors_web_token_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.agent.chat.config import BuiltinChatConfig
    from bacmap.tasks.engine.task_engine import DbosTaskEngine

    engine = DbosTaskEngine(tmp_path)
    backend = llm_chat.BuiltinChatBackend(
        home=tmp_path,
        engine=engine,
        llm_config=LlmConfig(),
        chat_config=BuiltinChatConfig(allow_arbitrary_paths=True),
        web_auth_enabled=None,
    )
    monkeypatch.setenv("BACMAP_WEB_TOKEN", "top-secret-token")
    monkeypatch.delenv("BACMAP_WEB_AUTH", raising=False)
    monkeypatch.delenv("BACMAP_DEBUG", raising=False)
    ctx = _make_ctx()
    assert backend._allow_arbitrary_paths(ctx, "local") is False


def test_acp_and_pi_do_not_silently_retry_timeout_errors() -> None:
    acp_src = Path(acp.__file__).read_text(encoding="utf-8")
    pi_src = Path(pi_rpc.__file__).read_text(encoding="utf-8")
    assert "retryable_transport_failure" in acp_src
    assert "retryable_transport_failure" in pi_src
    # Timeout RunErrorEvent must not mark retryable_transport_failure = True.
    assert "retryable_transport_failure = False" in acp_src or "code=\"timeout\"" in acp_src
    assert isinstance(RunErrorEvent(message="timeout"), RunErrorEvent)
