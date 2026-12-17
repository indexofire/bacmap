"""Regression tests for the remaining agent LLM layer audit findings (P1-P3)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel, ValidationError
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior

from bacmap.agent.chat.agui import CustomEvent
from bacmap.agent.chat.config import WebChatConfig
from bacmap.agent.chat.types import ChatActor, ChatAttachment, ChatRunContext
from bacmap.agent.llm.chat import BuiltinChatBackend, _GaxisChatTooling
from bacmap.agent.llm.concurrency import endpoint_limiter, reset_endpoint_limiters
from bacmap.agent.llm.endpoints import (
    DataPolicy,
    LlmConfig,
    LlmEndpoint,
    load_llm_config,
    resolve_effective_ceiling,
)
from bacmap.agent.llm.gateway import (
    DataClassViolationError,
    LlmGateway,
    LlmUnavailableError,
    StructuredGateway,
)
from bacmap.agent.llm.import_mapping import (
    MAX_PROMPT_CHARS,
    build_mapping_prompt,
)
from bacmap.tasks.records import BatchRecord, MetadataRecord
from bacmap.tools.spec import DataClass


@pytest.fixture(autouse=True)
def _clean_limiters():
    reset_endpoint_limiters()
    yield
    reset_endpoint_limiters()


class _Out(BaseModel):
    ok: bool = True


class _FakeResult:
    def __init__(self, output: Any) -> None:
        self.output = output


class _FakeAgent:
    def __init__(
        self,
        output: Any = None,
        *,
        fail_times: int = 0,
        exc: BaseException | None = None,
    ) -> None:
        self.calls = 0
        self._output = output
        self._fail_times = fail_times
        self._exc = exc

    def run_sync(self, prompt: str) -> _FakeResult:
        self.calls += 1
        if self.calls <= self._fail_times:
            raise self._exc or RuntimeError("boom")
        return _FakeResult(self._output)


def _endpoint(
    location: Literal["local", "lan", "cloud"] = "local",
    *,
    name: str = "e",
    base_url: str | None = None,
    max_concurrency: int = 1,
    request_timeout_s: int = 300,
    **extra: Any,
) -> LlmEndpoint:
    resolved_base_url = base_url or (
        "https://api.example.invalid/v1"
        if location == "cloud"
        else "http://127.0.0.1:9/v1"
    )
    return LlmEndpoint(
        name=name,
        location=location,
        base_url=resolved_base_url,
        model="m",
        max_concurrency=max_concurrency,
        request_timeout_s=request_timeout_s,
        **extra,
    )


def _config(
    *,
    endpoint: LlmEndpoint | None = None,
    routing: dict[str, str] | None = None,
    policy: DataPolicy | None = None,
) -> LlmConfig:
    ep = endpoint or _endpoint()
    return LlmConfig(
        endpoints={ep.name: ep},
        routing={"p": ep.name} if routing is None else routing,
        policy=policy or DataPolicy(),
    )


def _actor(**overrides: Any) -> ChatActor:
    base = {
        "user_id": "u_admin",
        "username": "admin",
        "role": "admin",
        "can_read_all": True,
        "can_confirm_plans": True,
        "is_admin": True,
    }
    base.update(overrides)
    return ChatActor(**base)


def _stub_engine(home: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        home=str(home),
        db=str(home / "tasks.sqlite"),
        list_tasks=lambda limit=20, **kw: [],
        get_task=lambda tid: (_ for _ in ()).throw(KeyError(tid)),
        status=lambda tid: (_ for _ in ()).throw(KeyError(tid)),
        workflow_result=lambda tid: None,
    )


def _chat_context(
    actor: ChatActor | None = None,
    *,
    session_id: str = "cs_1",
    attachments: list[ChatAttachment] | None = None,
) -> ChatRunContext:
    return ChatRunContext(
        session_id=session_id,
        thread_id="t1",
        run_id="r1",
        message="hello",
        history=[],
        actor=actor or _actor(),
        attachments=attachments or [],
    )


async def _collect(aiter: Any) -> list[Any]:
    return [event async for event in aiter]


# ---- Finding 10: single shared policy/ceiling + gateway protocol -----------------


def test_structured_gateway_protocol_is_shared():
    from bacmap.agent.llm import hotspot_query, import_mapping

    assert import_mapping.StructuredGateway is StructuredGateway
    assert hotspot_query.StructuredGateway is StructuredGateway


@pytest.mark.parametrize("location", ["local", "lan"])
def test_local_lan_ceiling_ignores_cloud_policy(location, monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda: False)
    ep = _endpoint(location)
    for ai_max in (DataClass.D0, DataClass.D1, DataClass.D2, DataClass.D3, DataClass.D4):
        policy = DataPolicy(
            cloud_max_data_class=DataClass.D1, ai_max_data_class=ai_max
        )
        assert resolve_effective_ceiling(ep, policy) == ai_max


@pytest.mark.parametrize(
    "cloud_level",
    [DataClass.D1, DataClass.D2, DataClass.D3, DataClass.D4],
)
@pytest.mark.parametrize("debug_allowed", [False, True])
def test_cloud_ceiling_table(cloud_level, debug_allowed, monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
    monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
    policy = DataPolicy(
        cloud_max_data_class=cloud_level, ai_max_data_class=DataClass.D4
    )
    if debug_allowed:
        expected = cloud_level
    else:
        # Runtime switch closed even for a config object loaded while debug was on.
        monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
        monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)
        expected = min(cloud_level, DataClass.D2)
    assert resolve_effective_ceiling(_endpoint("cloud"), policy) == expected


def test_effective_ceiling_applies_role_and_ai_caps(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda: False)
    ep = _endpoint()
    policy = DataPolicy(ai_max_data_class=DataClass.D4)
    assert resolve_effective_ceiling(ep, policy, "literature") == DataClass.D1
    tight = DataPolicy(ai_max_data_class=DataClass.D2)
    assert resolve_effective_ceiling(ep, tight) == DataClass.D2


def test_chat_cloud_ceiling_fails_closed_when_debug_switch_closes(tmp_path, monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
    monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
    cfg = _config(
        endpoint=_endpoint("cloud"),
        routing={"chat": "e"},
        policy=DataPolicy(
            cloud_max_data_class=DataClass.D4, ai_max_data_class=DataClass.D4
        ),
    )
    backend = BuiltinChatBackend(
        tmp_path, _stub_engine(tmp_path), cfg, WebChatConfig().builtin
    )
    assert backend.resolve_chat_endpoint()[1] == DataClass.D4
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)
    assert backend.resolve_chat_endpoint()[1] == DataClass.D2


# ---- Finding 1: cloud D3/D4 double-switch fail-closed in gateway -------------


def test_gateway_cloud_d3_fails_closed_without_debug_switch(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
    monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
    cfg = _config(
        endpoint=_endpoint("cloud"),
        policy=DataPolicy(cloud_max_data_class=DataClass.D3),
    )
    gw = LlmGateway(cfg, agent_factory=lambda ep, ot, i=None: _FakeAgent(_Out()))
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)
    with pytest.raises(DataClassViolationError):
        gw.structured("p", "x", _Out, data_class=DataClass.D3)


# ---- Finding 3: gaxis chat tooling receives attachments/session/opt-in --------


class _FakeUpstream:
    prefix = "bacmap_chart_"

    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._result = result or {"ok": True}

    def visible_specs(self) -> list[Any]:
        return [
            types.SimpleNamespace(
                name="render_chart_from_data",
                data_class="D1",
                summary="fake gaxis tool",
                side_effects=[],
                needs_network=False,
                input_schema={
                    "type": "object",
                    "properties": {"data_path": {"type": "string"}},
                },
            )
        ]

    async def call(self, name: str, kwargs: dict[str, Any]) -> str:
        self.calls.append((name, dict(kwargs)))
        return json.dumps(self._result)


def _install_fake_upstream(monkeypatch, upstream: _FakeUpstream) -> None:
    monkeypatch.setattr(_GaxisChatTooling, "_build", lambda self: upstream)


def test_build_tools_resolves_attachments_with_session_context(tmp_path, monkeypatch):
    from bacmap.agent.chat.attachments import ChatAttachmentStore

    home = tmp_path / "home"
    home.mkdir()
    store = ChatAttachmentStore(home)
    saved = store.save("cs_1", "data.csv", b"a,b\n1,2\n")
    attachment = ChatAttachment(
        attachment_id=saved.attachment_id,
        filename=saved.filename,
        path=saved.path,
        bytes=saved.bytes,
    )
    upstream = _FakeUpstream()
    _install_fake_upstream(monkeypatch, upstream)
    backend = BuiltinChatBackend(
        home, _stub_engine(home), _config(), WebChatConfig().builtin
    )
    ctx = _chat_context(attachments=[attachment])
    side: list[Any] = []
    tools = {t.name: t for t in backend._build_tools(ctx, DataClass.D4, side, "local")}
    tool = tools["bacmap_chart_render_chart_from_data"]
    raw = asyncio.run(
        tool.function(data_path=f"attachment:{saved.attachment_id}")
    )
    assert json.loads(raw)["ok"] is True
    assert upstream.calls[0][1]["data_path"] == saved.path

    denied = asyncio.run(tool.function(data_path="/etc/passwd"))
    assert "attachment:<id>" in json.loads(denied)["error"]
    assert len(upstream.calls) == 1


def test_build_tools_renders_figure_card_into_session(tmp_path, monkeypatch):
    from bacmap.agent.chat.attachments import ChatAttachmentStore

    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "source.png"
    source.write_bytes(b"png")
    upstream = _FakeUpstream(
        {
            "figure_id": "scatter-abc",
            "kind": "figure",
            "lint_ok": True,
            "outputs": [{"format": "png", "path": str(source)}],
        }
    )
    _install_fake_upstream(monkeypatch, upstream)
    backend = BuiltinChatBackend(
        home, _stub_engine(home), _config(), WebChatConfig().builtin
    )
    store = ChatAttachmentStore(home)
    saved = store.save("cs_1", "data.csv", b"a,b\n1,2\n")
    att = ChatAttachment(
        attachment_id=saved.attachment_id,
        filename=saved.filename,
        path=saved.path,
        bytes=saved.bytes,
    )
    side: list[Any] = []
    ctx = _chat_context(session_id="cs_1", attachments=[att])
    tools = {t.name: t for t in backend._build_tools(ctx, DataClass.D4, side, "local")}
    raw = asyncio.run(
        tools["bacmap_chart_render_chart_from_data"].function(
            data_path=f"attachment:{saved.attachment_id}"
        )
    )
    assert json.loads(raw)["figure_id"] == "scatter-abc"
    path = ChatAttachmentStore(home).figure_path("cs_1", "scatter-abc", "png")
    assert path is not None and path.read_bytes() == b"png"
    event = next(item for item in side if isinstance(item, CustomEvent))
    assert event.name == "bacmap.figure_ref"
    assert event.value["storage"] == "chat"


def test_build_tools_arbitrary_paths_require_effective_opt_in(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    upstream = _FakeUpstream()
    _install_fake_upstream(monkeypatch, upstream)
    backend = BuiltinChatBackend(
        home, _stub_engine(home), _config(), WebChatConfig().builtin
    )
    ctx = _chat_context()
    tools = {
        t.name: t for t in backend._build_tools(ctx, DataClass.D4, [], "local")
    }
    tool = tools["bacmap_chart_render_chart_from_data"]
    denied = asyncio.run(tool.function(data_path="/tmp/table.csv"))
    assert "attachment:<id>" in json.loads(denied)["error"]
    assert not upstream.calls

    backend._chat_config.allow_arbitrary_paths = True
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
    tools2 = {
        t.name: t for t in backend._build_tools(ctx, DataClass.D4, [], "local")
    }
    allowed = asyncio.run(
        tools2["bacmap_chart_render_chart_from_data"].function(
            data_path="/tmp/table.csv"
        )
    )
    assert json.loads(allowed)["ok"] is True
    assert upstream.calls[0][1]["data_path"] == "/tmp/table.csv"


# ---- Finding 7: AMR gaxis tool path allowlist ---------------------------------


def _patch_amr_render(monkeypatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def fake_render(args: dict[str, Any], home=None) -> str:
        assert home is not None
        calls.append(dict(args))
        return json.dumps({"figure_id": "composition-abc", "outputs": []})

    monkeypatch.setattr(
        "bacmap.interfaces.mcp.upstream.amr_figure._render", fake_render
    )
    return calls


def test_amr_tool_rejects_paths_without_opt_in(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    calls = _patch_amr_render(monkeypatch)
    tooling = _GaxisChatTooling(
        home, None, _actor(), DataClass.D4, [], [], session_id="cs_1"
    )
    tool = tooling._amr_tool()
    assert tool is not None

    denied = asyncio.run(
        tool.function(run_id="run1", tree_edges_path="/etc/passwd")
    )
    assert "attachment:<id>" in json.loads(denied)["error"]
    unknown = asyncio.run(
        tool.function(run_id="run1", tree_edges_path="attachment:nope")
    )
    assert "unknown attachment" in json.loads(unknown)["error"]
    escape = asyncio.run(
        tool.function(run_id="run1", out_dir=str(tmp_path / "outside"))
    )
    assert "BACMAP_HOME" in json.loads(escape)["error"]
    relative = asyncio.run(tool.function(run_id="run1", out_dir="relative"))
    assert "absolute" in json.loads(relative)["error"]
    assert calls == []

    allowed = asyncio.run(
        tool.function(run_id="run1", out_dir=str(home / "figures"))
    )
    assert json.loads(allowed)["figure_id"] == "composition-abc"
    assert calls and calls[0]["tree_edges_path"] is None
    assert calls[0]["out_dir"] == str((home / "figures").resolve())


def test_amr_tool_resolves_attachment_tree_path(tmp_path, monkeypatch):
    from bacmap.agent.chat.attachments import ChatAttachmentStore

    home = tmp_path / "home"
    home.mkdir()
    store = ChatAttachmentStore(home)
    saved = store.save("cs_1", "tree.csv", b"a,b\n1,2\n")
    att = ChatAttachment(
        attachment_id=saved.attachment_id,
        filename=saved.filename,
        path=saved.path,
        bytes=saved.bytes,
    )
    calls = _patch_amr_render(monkeypatch)
    tooling = _GaxisChatTooling(
        home, None, _actor(), DataClass.D4, [], [att], session_id="cs_1"
    )
    tool = tooling._amr_tool()
    assert tool is not None
    raw = asyncio.run(
        tool.function(
            run_id="run1", tree_edges_path=f"attachment:{saved.attachment_id}"
        )
    )
    assert json.loads(raw)["figure_id"] == "composition-abc"
    assert calls[0]["tree_edges_path"] == saved.path


# ---- Finding 4: credential failures degrade as LlmUnavailableError ------------


@pytest.mark.parametrize("credential_kind", ["env", "file"])
def test_missing_credentials_raise_llm_unavailable(
    credential_kind, tmp_path, monkeypatch
):
    if credential_kind == "env":
        monkeypatch.delenv("BACMAP_AUDIT_MISSING_KEY", raising=False)
        ep = _endpoint(api_key_env="BACMAP_AUDIT_MISSING_KEY")
        needle = "BACMAP_AUDIT_MISSING_KEY"
    else:
        ep = _endpoint(api_key_file=str(tmp_path / "missing.key"))
        needle = "读取失败"
    gw = LlmGateway(_config(endpoint=ep))
    with pytest.raises(LlmUnavailableError) as excinfo:
        gw.structured("p", "x", _Out)
    assert needle in str(excinfo.value)


def test_interpretation_degrades_to_none_on_missing_credentials(monkeypatch):
    from bacmap.agent.interpret import generate_interpretation

    monkeypatch.delenv("BACMAP_AUDIT_MISSING_KEY", raising=False)
    ep = _endpoint(api_key_env="BACMAP_AUDIT_MISSING_KEY")
    gw = LlmGateway(_config(endpoint=ep, routing={"interpretation": "e"}))
    assert generate_interpretation({}, "SAM-1", gw) is None


# ---- Finding 5: chat applies endpoint request timeout -------------------------


def test_chat_agent_receives_endpoint_timeout(tmp_path, monkeypatch):
    from pydantic_ai.models.function import FunctionModel

    import bacmap.agent.llm.chat as chat_mod

    home = tmp_path / "home"
    home.mkdir()

    async def stream_fn(messages, info):
        yield "hi"

    cfg = _config(endpoint=_endpoint(request_timeout_s=77))
    backend = BuiltinChatBackend(
        home,
        _stub_engine(home),
        cfg,
        WebChatConfig().builtin,
        model_override=FunctionModel(stream_function=stream_fn),
    )
    monkeypatch.setattr(_GaxisChatTooling, "_build", lambda self: None)
    captured: dict[str, Any] = {}
    real_agent = chat_mod.Agent

    def spy(*args: Any, **kwargs: Any) -> Any:
        captured["model_settings"] = kwargs.get("model_settings")
        return real_agent(*args, **kwargs)

    monkeypatch.setattr(chat_mod, "Agent", spy)
    events = asyncio.run(_collect(backend.run_stream(_chat_context())))
    assert events[-1].type == "RUN_FINISHED"
    settings = captured["model_settings"]
    assert settings is not None and settings.get("timeout") == 77.0


# ---- Finding 6: shared concurrency across gateways and chat ------------------


def test_two_gateway_instances_share_max_concurrency():
    cfg = _config(
        endpoint=_endpoint(max_concurrency=1, base_url="http://127.0.0.1:9/gw")
    )
    lock = threading.Lock()
    active = 0
    peak = 0

    class _SlowAgent:
        def run_sync(self, prompt: str) -> _FakeResult:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.15)
                return _FakeResult(_Out())
            finally:
                with lock:
                    active -= 1

    def factory(ep, ot, i=None):
        return _SlowAgent()

    gw1 = LlmGateway(cfg, agent_factory=factory)
    gw2 = LlmGateway(cfg, agent_factory=factory)
    barrier = threading.Barrier(2)

    def call(gw: LlmGateway) -> BaseModel:
        barrier.wait(timeout=2)
        return gw.structured("p", "x", _Out)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(call, gw1)
        f2 = pool.submit(call, gw2)
        assert f1.result(timeout=5).ok is True
        assert f2.result(timeout=5).ok is True
    assert peak == 1


def test_chat_and_gateway_contend_for_same_endpoint_slot(tmp_path, monkeypatch):
    from pydantic_ai.models.function import FunctionModel

    home = tmp_path / "home"
    home.mkdir()
    cfg = _config(
        endpoint=_endpoint(max_concurrency=1, base_url="http://127.0.0.1:9/chat")
    )
    chat_entered = threading.Event()
    release_chat = threading.Event()
    gateway_entered = threading.Event()

    async def stream_fn(messages, info):
        chat_entered.set()
        while not release_chat.is_set():
            await asyncio.sleep(0.01)
        yield "ok"

    backend = BuiltinChatBackend(
        home,
        _stub_engine(home),
        cfg,
        WebChatConfig().builtin,
        model_override=FunctionModel(stream_function=stream_fn),
    )
    monkeypatch.setattr(_GaxisChatTooling, "_build", lambda self: None)

    class _GatewayAgent:
        def run_sync(self, prompt: str) -> _FakeResult:
            gateway_entered.set()
            return _FakeResult(_Out())

    gw = LlmGateway(cfg, agent_factory=lambda ep, ot, i=None: _GatewayAgent())
    with ThreadPoolExecutor(max_workers=2) as pool:
        chat_future = pool.submit(
            lambda: asyncio.run(_collect(backend.run_stream(_chat_context())))
        )
        assert chat_entered.wait(timeout=3)
        gateway_future = pool.submit(gw.structured, "p", "x", _Out)
        try:
            time.sleep(0.15)
            assert not gateway_entered.is_set()
        finally:
            release_chat.set()
        events = chat_future.result(timeout=5)
        assert gateway_future.result(timeout=5).ok is True
        assert events[-1].type == "RUN_FINISHED"
        assert gateway_entered.is_set()


def test_endpoint_limiter_is_stable_across_endpoint_instances():
    ep1 = _endpoint(name="stable", base_url="http://127.0.0.1:9/stable")
    ep2 = _endpoint(name="stable", base_url="http://127.0.0.1:9/stable")
    assert endpoint_limiter(ep1) is endpoint_limiter(ep2)


# ---- Finding 8: single retry budget + transient classification --------------


def test_default_agent_factory_disables_internal_retries(monkeypatch):
    from bacmap.agent.llm.gateway import _default_agent_factory

    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        "bacmap.agent.llm.endpoints.build_openai_model", lambda ep: object()
    )

    class _FakePAAgent:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

    monkeypatch.setattr("pydantic_ai.Agent", _FakePAAgent)
    _default_agent_factory(
        _endpoint(request_timeout_s=123), _Out, instructions="sys"
    )
    assert captured["retries"] == 0
    assert captured["model_settings"].get("timeout") == 123.0


def test_validation_failure_is_retried_once_then_succeeds(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    agent = _FakeAgent(
        output=_Out(),
        fail_times=1,
        exc=UnexpectedModelBehavior("invalid structured output"),
    )
    gw = LlmGateway(_config(), agent_factory=lambda ep, ot, i=None: agent)
    out = gw.structured("p", "x", _Out)
    assert out.ok is True
    assert agent.calls == 2


def test_transient_rate_limit_retried_and_permanent_http_fails_fast(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    rate_limit = ModelHTTPError(429, "m", body={"error": "slow down"})
    agent = _FakeAgent(output=_Out(), fail_times=1, exc=rate_limit)
    gw = LlmGateway(_config(), agent_factory=lambda ep, ot, i=None: agent)
    assert gw.structured("p", "x", _Out).ok is True
    assert agent.calls == 2

    bad_request = ModelHTTPError(400, "m", body={"error": "bad request"})
    agent2 = _FakeAgent(fail_times=99, exc=bad_request)
    gw2 = LlmGateway(_config(), agent_factory=lambda ep, ot, i=None: agent2)
    with pytest.raises(LlmUnavailableError, match="non-retryable"):
        gw2.structured("p", "x", _Out)
    assert agent2.calls == 1


# ---- Finding 9: import mapping prompt is valid bounded JSON ------------------


def test_large_import_mapping_prompt_is_valid_json_with_truncation_marker():
    extra = {f"extra_col_{i:03d}": f"value-{i:03d}" for i in range(200)}
    record = BatchRecord(
        rows=[
            MetadataRecord(
                strain_id="ISO-1",
                fields={"province": "广东"},
                extra=extra,
            )
        ]
    )
    prompt = build_mapping_prompt(record, include_values=True)
    payload_text = prompt.split("批次（JSON）：\n", 1)[1].strip()
    assert len(payload_text) <= MAX_PROMPT_CHARS
    payload = json.loads(payload_text)
    assert payload["truncated"] is True
    assert sum(payload["omitted_columns"].values()) > 0
    assert payload["layers"]["isolate"]["rows"] == 1


def test_small_import_mapping_prompt_reports_not_truncated():
    record = BatchRecord(
        rows=[MetadataRecord(strain_id="ISO-1", fields={"province": "广东"})]
    )
    payload_text = build_mapping_prompt(record, include_values=False).split(
        "批次（JSON）：\n", 1
    )[1].strip()
    payload = json.loads(payload_text)
    assert payload["truncated"] is False


# ---- Finding 11: streaming text deltas without PartStart ---------------------


def test_text_delta_without_start_event_lazily_opens_segment(tmp_path):
    from pydantic_ai import PartDeltaEvent, PartEndEvent
    from pydantic_ai.messages import TextPart, TextPartDelta

    home = tmp_path / "home"
    home.mkdir()
    backend = BuiltinChatBackend(
        home, _stub_engine(home), _config(), WebChatConfig().builtin
    )

    async def req_stream():
        yield PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="he"))
        yield PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="llo"))
        yield PartEndEvent(index=0, part=TextPart(content="hello"))

    events = asyncio.run(
        _collect(backend._stream_model_events(req_stream(), _chat_context()))
    )
    types_seen = [event.type for event in events]
    assert types_seen == [
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
    ]
    assert events[0].message_id == events[-1].message_id
    assert "".join(
        event.delta for event in events if event.type == "TEXT_MESSAGE_CONTENT"
    ) == "hello"


# ---- Finding 12: strict LLM config validation --------------------------------


def test_load_config_rejects_duplicate_endpoint_name(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        """
[llm.endpoints.strata]
name = "other"
base_url = "http://x/v1"
model = "m"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must not define 'name'"):
        load_llm_config(cfg_file)


@pytest.mark.parametrize(
    "snippet",
    [
        'routing = "not-a-map"',
        'routing = { interpretation = 1 }',
    ],
)
def test_load_config_rejects_malformed_routing(tmp_path, snippet):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f"""
[llm]
{snippet}

[llm.endpoints.x]
base_url = "http://x/v1"
model = "m"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_llm_config(cfg_file)


def test_load_config_rejects_unknown_llm_top_level_key(tmp_path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        """
[llm]
bogus = 1

[llm.endpoints.x]
base_url = "http://x/v1"
model = "m"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_llm_config(cfg_file)
    with pytest.raises(ValidationError):
        LlmConfig(bogus=1)


@pytest.mark.parametrize("timeout", [0, -5])
def test_non_positive_request_timeout_rejected(timeout):
    with pytest.raises(ValidationError):
        _endpoint(request_timeout_s=timeout)
