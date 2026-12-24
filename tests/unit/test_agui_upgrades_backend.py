"""Unit tests for AG-UI backend capability upgrades.

Covers:
1. Rich bidirectional PageContext + AG-UI RunBody (context/state/tools) & D0/D1 redaction
2. Allowlisted read-only / prefill frontend UI tools (bacmap.ui_action) & collector security
3. Live RFC 6902 STATE_DELTA, STEP_*, queue delta, HITL plan interrupt & auto-interpret chat.message
4. Generative domain UI cards (bacmap.data_card: table / entities / curate_preview)
"""

from __future__ import annotations

import asyncio
import json
import os
import types
from pathlib import Path
from typing import Any, Literal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.agent.chat.agui import (
    CustomEvent,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    encode_sse,
)
from bacmap.agent.chat.auto_interpret import AutoInterpreter
from bacmap.agent.chat.config import WebChatConfig, load_chat_config
from bacmap.agent.chat.external import validate_data_card, validate_ui_action
from bacmap.agent.chat.service import ChatOrchestrator, _RunCollector
from bacmap.agent.chat.types import ChatActor, ChatRunContext, PageContext
from bacmap.agent.llm.chat import BuiltinChatBackend
from bacmap.agent.llm.concurrency import endpoint_limiter
from bacmap.agent.llm.endpoints import DataPolicy, LlmConfig, LlmEndpoint
from bacmap.interfaces.web import create_app
from bacmap.interfaces.web.chat import RunBody
from bacmap.store.chat import ChatStore
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.tasks.events import EventLog, EventType
from bacmap.tools.spec import DataClass


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _collect(stream: Any) -> list[Any]:
    return [ev async for ev in stream]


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


def _user_actor() -> ChatActor:
    return _actor(
        user_id="u_alice",
        username="alice",
        role="user",
        can_read_all=False,
        can_confirm_plans=False,
        is_admin=False,
    )


def _llm_config(
    location: Literal["local", "lan", "cloud"] = "local",
    cloud_max: DataClass = DataClass.D1,
    *,
    name: str = "ep-upgrade",
    max_concurrency: int = 1,
) -> LlmConfig:
    ep = LlmEndpoint(
        name=name,
        base_url=(
            "https://api.example.invalid/v1"
            if location == "cloud"
            else "http://127.0.0.1:9/v1"
        ),
        model="test-model",
        location=location,
        max_concurrency=max_concurrency,
    )
    return LlmConfig(
        endpoints={name: ep},
        routing={"chat": name},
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


def _apply_json_patch(state: dict[str, Any], events: list[Any]) -> dict[str, Any]:
    out = dict(state)
    for ev in events:
        if isinstance(ev, StateDeltaEvent):
            for op in ev.delta:
                if op.get("op") == "replace":
                    key = str(op["path"]).lstrip("/")
                    out[key] = op["value"]
    return out


def _prompt_text(messages: list[Any]) -> str:
    chunks: list[str] = []
    for msg in messages:
        inst = getattr(msg, "instructions", None)
        if isinstance(inst, str):
            chunks.append(inst)
        for part in getattr(msg, "parts", []) or []:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                chunks.append(content)
    return "\n".join(chunks)


# ---- 1. Rich Bidirectional Page Context & AG-UI RunBody ----------------------


class TestRichPageContext:
    def test_page_context_model_validation(self) -> None:
        ctx = PageContext(
            route="/samples",
            title="测序数据",
            filters={"species": "SAL", "q": "S1"},
            selected_ids=["S1", " S2 ", ""],
            summary={"total": 42, "failed": 2},
            data_class="d1",
        )
        assert ctx.data_class == "D1"
        assert ctx.selected_ids == ["S1", "S2"]
        assert ctx.filters["species"] == "SAL"
        assert ctx.summary["total"] == 42

        with pytest.raises(ValidationError):
            PageContext.model_validate({"route": "/samples", "data_class": "D99"})

    def test_cloud_d1_preserves_safe_metadata_and_redacts_d2_fields(
        self, tmp_path: Path
    ) -> None:
        from pydantic_ai.models.function import FunctionModel

        captured: dict[str, Any] = {}

        async def stream_fn(messages: Any, info: Any) -> Any:
            captured["prompt"] = _prompt_text(messages)
            yield "ok"

        home = tmp_path / "home"
        home.mkdir()
        backend = BuiltinChatBackend(
            home,
            _stub_engine(home),
            _llm_config(location="cloud", cloud_max=DataClass.D1),
            WebChatConfig().builtin,
            model_override=FunctionModel(stream_function=stream_fn),
        )
        ctx = ChatRunContext(
            session_id="cs_1",
            thread_id="cs_1",
            run_id="run_1",
            message="请解释下这个页面怎么筛选",
            actor=_actor(),
            page_context=PageContext(
                route="/samples/S1",
                entity_type="sample",
                entity_id="S1",
                title="样本列表",
                filters={"species": "SAL", "q": "patient Zhang", "hospital": "First"},
                selected_ids=["S1", "S2"],
                summary={"total": 42, "last_sample": "S1"},
                data_class="D2",
            ),
            client_context=[
                {"description": "ui_theme", "value": "ink"},
                {"description": "active_sample", "value": "SAM-001"},
            ],
        )
        events = _run(_collect(backend.run_stream(ctx)))
        assert events[-1].type == "RUN_FINISHED"

        prompt = captured["prompt"]
        # D0/D1-safe metadata preserved
        assert "/samples" in prompt
        assert "样本列表" in prompt
        assert '"species": "SAL"' in prompt
        assert '"total": 42' in prompt
        assert "ui_theme: ink" in prompt
        # D2+ fields redacted
        assert "S1" not in prompt
        assert "S2" not in prompt
        assert "SAM-001" not in prompt
        assert "patient Zhang" not in prompt
        assert "hospital" not in prompt
        assert "last_sample" not in prompt

        snap = next(e for e in events if isinstance(e, StateSnapshotEvent))
        assert snap.snapshot["active_route"] == "/samples"
        assert snap.snapshot["phase"] == "policy"
        assert snap.snapshot["context_redacted"] is False

        final_state = _apply_json_patch(snap.snapshot, events)
        assert final_state["context_redacted"] is True
        assert final_state["phase"] == "done"

    def test_cloud_d1_no_redaction_when_only_safe_fields(self, tmp_path: Path) -> None:
        from pydantic_ai.models.function import FunctionModel

        async def stream_fn(messages: Any, info: Any) -> Any:
            yield "ok"

        home = tmp_path / "home"
        home.mkdir()
        backend = BuiltinChatBackend(
            home,
            _stub_engine(home),
            _llm_config(location="cloud", cloud_max=DataClass.D1),
            WebChatConfig().builtin,
            model_override=FunctionModel(stream_function=stream_fn),
        )
        ctx = ChatRunContext(
            session_id="cs_1",
            thread_id="cs_1",
            run_id="run_1",
            message="你好",
            actor=_actor(),
            page_context=PageContext(
                route="/samples",
                title="测序数据",
                filters={"species": "SAL"},
                summary={"total": 12},
            ),
        )
        events = _run(_collect(backend.run_stream(ctx)))
        snap = next(e for e in events if isinstance(e, StateSnapshotEvent))
        final_state = _apply_json_patch(snap.snapshot, events)
        assert final_state["context_redacted"] is False
        assert final_state["active_route"] == "/samples"

    def test_web_run_body_accepts_agui_context_state_tools(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bacmap.tasks.engine import task_engine

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        body = RunBody.model_validate(
            {
                "message": "hello",
                "context": [{"description": "panel", "value": "samples"}],
                "state": {"tab": "amr"},
                "tools": [{"name": "ui_navigate", "description": "nav"}],
            }
        )
        assert body.context == [{"description": "panel", "value": "samples"}]
        assert body.state == {"tab": "amr"}
        assert body.tools == [{"name": "ui_navigate", "description": "nav"}]

        home = tmp_path / "home"
        home.mkdir()
        cfg = home / "config.toml"
        cfg.write_text('[web.chat]\nmode = "builtin"\n', encoding="utf-8")
        monkeypatch.setenv("BACMAP_CONFIG", str(cfg))
        seen_ctx: list[ChatRunContext] = []

        class _SpyBackend:
            async def run_stream(self, ctx: ChatRunContext) -> Any:
                seen_ctx.append(ctx)
                yield RunStartedEvent(threadId=ctx.thread_id, runId=ctx.run_id)
                yield RunFinishedEvent(threadId=ctx.thread_id, runId=ctx.run_id)

        try:
            engine = eng.DbosTaskEngine(home)
            app = create_app(engine)
            app.state.chat_orchestrator = ChatOrchestrator(
                home,
                engine,
                load_chat_config(cfg),
                builtin_backend_factory=lambda: _SpyBackend(),
            )
            client = TestClient(app, base_url="http://127.0.0.1:8800")
            sid = client.post("/api/v1/chat/sessions", json={}).json()["session_id"]
            resp = client.post(
                f"/api/v1/chat/sessions/{sid}/run",
                json={
                    "message": "check",
                    "page_context": {
                        "route": "/samples",
                        "filters": {"species": "SAL"},
                        "selected_ids": ["S1"],
                        "summary": {"total": 5},
                    },
                    "context": [{"description": "view\nmode", "value": "table\x00x"}],
                    "state": {"drawer": True},
                    "tools": [{"name": "ui_navigate", "description": "go"}],
                },
            )
            assert resp.status_code == 200
            assert len(seen_ctx) == 1
            got = seen_ctx[0]
            assert got.client_context == [{"description": "view mode", "value": "table x"}]
            assert got.client_state == {"drawer": True}
            assert got.client_tools == [{"name": "ui_navigate", "description": "go"}]
            assert got.page_context is not None
            assert got.page_context.selected_ids == ["S1"]
        finally:
            eng.shutdown_dbos()


# ---- 2. Allowlisted Read-Only / Prefill Frontend UI Tools --------------------


class TestUiActionToolsAndValidation:
    def test_validate_ui_action_allowlist_and_rejections(self) -> None:
        ok_nav = validate_ui_action(
            {
                "action": "ui_navigate",
                "label": "Open samples",
                "route": "/samples",
                "query": {"species": "SAL"},
            }
        )
        assert ok_nav == {
            "action": "ui_navigate",
            "label": "Open samples",
            "route": "/samples",
            "query": {"species": "SAL"},
        }
        assert validate_ui_action({"action": "ui_navigate", "label": "Home", "route": "/"}) == {
            "action": "ui_navigate",
            "label": "Home",
            "route": "/",
        }
        # Unsafe routes rejected
        for bad_route in (
            "//evil.com",
            "https://evil.com/samples",
            "javascript:alert(1)",
            "/samples/../admin",
            "/samples/%2e%2e/etc",
            "/admin",
            "/samples\x00x",
            "/samples?a=1",
            "samples",
        ):
            assert (
                validate_ui_action(
                    {"action": "ui_navigate", "label": "bad", "route": bad_route}
                )
                is None
            ), f"expected rejection for route {bad_route!r}"

        # Entity open validation
        assert validate_ui_action(
            {
                "action": "ui_open_entity",
                "label": "View S1",
                "entity_type": "sample",
                "entity_id": "S1",
            }
        ) is not None
        assert (
            validate_ui_action(
                {
                    "action": "ui_open_entity",
                    "label": "Bad",
                    "entity_type": "user",
                    "entity_id": "u1",
                }
            )
            is None
        )
        assert (
            validate_ui_action(
                {
                    "action": "ui_open_entity",
                    "label": "Bad",
                    "entity_type": "sample",
                    "entity_id": "../etc",
                }
            )
            is None
        )

        # Prefill task drawer: analyze for all, curate only for can_read_all
        assert (
            validate_ui_action(
                {
                    "action": "ui_prefill_task_drawer",
                    "label": "Prefill analyze",
                    "task_type": "analyze",
                    "scope": {"samples": ["S1"]},
                },
                can_read_all=False,
            )
            is not None
        )
        assert (
            validate_ui_action(
                {
                    "action": "ui_prefill_task_drawer",
                    "label": "Prefill curate",
                    "task_type": "curate",
                    "scope": {"pathogen": "SAL"},
                },
                can_read_all=False,
            )
            is None
        )
        assert (
            validate_ui_action(
                {
                    "action": "ui_prefill_task_drawer",
                    "label": "Prefill curate",
                    "task_type": "curate",
                    "scope": {"pathogen": "SAL"},
                },
                can_read_all=True,
            )
            is not None
        )
        # Never allow write/confirm actions
        for forbidden in ("ui_confirm_plan", "ui_submit_task", "ui_delete_sample"):
            assert (
                validate_ui_action({"action": forbidden, "label": "bad", "plan_id": "p1"})
                is None
            )

    def test_ui_action_tools_emit_and_persist_via_orchestrator(self, tmp_path: Path) -> None:
        from pydantic_ai.models.function import DeltaToolCall, FunctionModel

        async def stream_fn(messages: Any, info: Any) -> Any:
            has_return = any(
                getattr(p, "part_kind", "") == "tool-return"
                for m in messages
                for p in getattr(m, "parts", [])
            )
            if has_return:
                yield "已为您生成快捷跳转卡片"
            else:
                yield {
                    0: DeltaToolCall(
                        name="bacmap_ui_navigate",
                        json_args=json.dumps(
                            {"route": "/samples", "label": "打开样本页", "query": {"species": "SAL"}}
                        ),
                    ),
                    1: DeltaToolCall(
                        name="bacmap_ui_open_entity",
                        json_args=json.dumps(
                            {"entity_type": "sample", "entity_id": "S1", "label": "查看 S1"}
                        ),
                    ),
                }

        home = tmp_path / "home"
        home.mkdir()
        engine = _stub_engine(home)
        backend = BuiltinChatBackend(
            home,
            engine,
            _llm_config(),
            WebChatConfig().builtin,
            model_override=FunctionModel(stream_function=stream_fn),
        )
        orch = ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=lambda: backend,
        )
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)

        events = _run(_collect(orch.stream_run(session.session_id, "打开样本", actor)))
        ui_events = [e for e in events if isinstance(e, CustomEvent) and e.name == "bacmap.ui_action"]
        assert len(ui_events) == 2
        assert {e.value["action"] for e in ui_events} == {"ui_navigate", "ui_open_entity"}

        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            msgs = store.list_messages(session.session_id, actor.user_id)
        persisted = [c for c in msgs[-1].cards if c.get("kind") == "bacmap.ui_action"]
        assert len(persisted) == 2
        by_action = {c["action"]: c for c in persisted}
        assert by_action["ui_navigate"]["route"] == "/samples"
        assert by_action["ui_open_entity"]["entity_id"] == "S1"

    def test_user_role_blocked_from_curate_prefill_in_tool_and_collector(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        engine = _stub_engine(home)
        backend = BuiltinChatBackend(
            home, engine, _llm_config(), WebChatConfig().builtin
        )
        side: list[Any] = []
        user = _user_actor()
        ctx = ChatRunContext(
            session_id="cs_1", thread_id="cs_1", run_id="r1", message="hi", actor=user
        )
        tools = {t.name: t for t in backend._build_tools(ctx, DataClass.D4, side)}
        res = json.loads(
            tools["bacmap_ui_prefill_task_drawer"].function(
                task_type="curate", label="Curate"
            )
        )
        assert "error" in res
        assert side == []

        collector = _RunCollector(
            home / "data" / "bacmap.sqlite", "cs_1", user.user_id, actor=user, home=home
        )
        dropped = collector.collect(
            CustomEvent(
                name="bacmap.ui_action",
                value={
                    "action": "ui_prefill_task_drawer",
                    "label": "Curate",
                    "task_type": "curate",
                },
            )
        )
        assert dropped is None


# ---- 3. Live STATE_DELTA, STEP_*, Queue Delta, HITL Interrupt, Auto-Interpret


class TestLifecycleAndHitlInterrupt:
    def test_run_finished_wire_format_compat_and_interrupt(self) -> None:
        normal = RunFinishedEvent(threadId="t1", runId="r1", timestamp=100)
        normal_json = json.loads(encode_sse(normal)[len("data: ") :])
        assert normal_json == {
            "type": "RUN_FINISHED",
            "timestamp": 100,
            "threadId": "t1",
            "runId": "r1",
        }

        interrupted = RunFinishedEvent(
            threadId="t1",
            runId="r1",
            timestamp=101,
            outcome="interrupt",
            interrupt={
                "type": "plan_confirmation",
                "plan_id": "plan_1",
                "version": 1,
                "plan_hash": "abc123",
            },
        )
        interrupted_json = json.loads(encode_sse(interrupted)[len("data: ") :])
        assert interrupted_json["outcome"] == "interrupt"
        assert interrupted_json["interrupt"]["plan_id"] == "plan_1"

    def test_steps_state_deltas_and_hitl_plan_interrupt(self, tmp_path: Path) -> None:
        from pydantic_ai.models.function import DeltaToolCall, FunctionModel

        async def stream_fn(messages: Any, info: Any) -> Any:
            has_return = any(
                getattr(p, "part_kind", "") == "tool-return"
                for m in messages
                for p in getattr(m, "parts", [])
            )
            if has_return:
                yield "请确认该分析计划"
            else:
                yield {
                    0: DeltaToolCall(
                        name="bacmap_create_plan",
                        json_args=json.dumps(
                            {
                                "tasks": [{"task_type": "analyze", "samples": ["S1"]}],
                                "rationale": "run S1",
                            }
                        ),
                    )
                }

        home = tmp_path / "home"
        home.mkdir()
        engine = _stub_engine(home)
        backend = BuiltinChatBackend(
            home,
            engine,
            _llm_config(),
            WebChatConfig().builtin,
            model_override=FunctionModel(stream_function=stream_fn),
        )
        orch = ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=lambda: backend,
        )
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)

        events = _run(_collect(orch.stream_run(session.session_id, "分析 S1", actor)))

        step_pairs = [
            (e.type, e.step_name)
            for e in events
            if isinstance(e, (StepStartedEvent, StepFinishedEvent))
        ]
        assert ("STEP_STARTED", "policy_check") in step_pairs
        assert ("STEP_FINISHED", "policy_check") in step_pairs
        assert ("STEP_STARTED", "model_turn") in step_pairs
        assert ("STEP_FINISHED", "model_turn") in step_pairs
        assert ("STEP_STARTED", "tool_execution") in step_pairs
        assert ("STEP_FINISHED", "tool_execution") in step_pairs

        phases = [
            op["value"]
            for e in events
            if isinstance(e, StateDeltaEvent)
            for op in e.delta
            if op.get("path") == "/phase"
        ]
        assert phases == ["running", "tools", "running", "done"]

        finished = events[-1]
        assert isinstance(finished, RunFinishedEvent)
        assert finished.outcome == "interrupt"
        assert finished.interrupt is not None
        assert finished.interrupt["type"] == "plan_confirmation"
        assert finished.interrupt["version"] == 1
        assert finished.interrupt["plan_id"]
        assert finished.interrupt["plan_hash"]

    def test_queue_waiting_emits_both_state_delta_and_queue_status(
        self, tmp_path: Path
    ) -> None:
        from pydantic_ai.models.function import FunctionModel

        async def stream_fn(messages: Any, info: Any) -> Any:
            yield "ok"

        home = tmp_path / "home"
        home.mkdir()
        cfg = _llm_config(name="ep-queue-delta-test", max_concurrency=1)
        ep = cfg.endpoints["ep-queue-delta-test"]
        backend = BuiltinChatBackend(
            home,
            _stub_engine(home),
            cfg,
            WebChatConfig().builtin,
            model_override=FunctionModel(stream_function=stream_fn),
        )
        ctx = ChatRunContext(
            session_id="cs_q", thread_id="cs_q", run_id="r_q", message="hi", actor=_actor()
        )

        async def run_with_contention() -> list[Any]:
            limiter = endpoint_limiter(ep)
            async with limiter.async_slot(acquire_timeout=5.0):
                # Hold the only slot briefly so the chat run observes is_full() == True.
                task = asyncio.create_task(_collect(backend.run_stream(ctx)))
                await asyncio.sleep(0.05)
            return await task

        events = _run(run_with_contention())
        queue_custom = [
            e.value["queued"]
            for e in events
            if isinstance(e, CustomEvent) and e.name == "bacmap.queue_status"
        ]
        assert queue_custom == [True, False]

        queue_deltas = [
            op["value"]
            for e in events
            if isinstance(e, StateDeltaEvent)
            for op in e.delta
            if op.get("path") == "/queue_waiting"
        ]
        assert queue_deltas == [True, False]

        phases = [
            op["value"]
            for e in events
            if isinstance(e, StateDeltaEvent)
            for op in e.delta
            if op.get("path") == "/phase"
        ]
        assert phases[0] == "queued"
        assert "running" in phases
        assert phases[-1] == "done"

    def test_auto_interpret_emits_chat_message_event_on_success(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        (home / "data").mkdir(parents=True)
        events_db = home / "tasks.sqlite"
        EventLog(events_db)  # ensure schema migrated

        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session("local", backend_id="builtin")
            store.link_task(session.session_id, "local", "task_ok")
            store.link_task(session.session_id, "local", "task_err")

        class _OkOrch:
            _config = WebChatConfig(mode="builtin")

            @staticmethod
            def is_session_active(session_id: str) -> bool:
                return False

            async def stream_run(self, session_id: str, prompt: str, actor: ChatActor) -> Any:
                yield RunStartedEvent(threadId=session_id, runId="r1")
                yield RunFinishedEvent(threadId=session_id, runId="r1")

        class _ErrOrch(_OkOrch):
            async def stream_run(self, session_id: str, prompt: str, actor: ChatActor) -> Any:
                yield RunStartedEvent(threadId=session_id, runId="r2")
                yield RunErrorEvent(message="boom")

        ok_orch: Any = _OkOrch()
        interp_ok = AutoInterpreter(home, lambda: ok_orch)
        interp_ok._interpret(session.session_id, "task_ok", "analyze", "local")

        err_orch: Any = _ErrOrch()
        interp_err = AutoInterpreter(home, lambda: err_orch)
        interp_err._interpret(session.session_id, "task_err", "analyze", "local")

        logged = EventLog(events_db).list(after=0, limit=50)
        chat_events = [e for e in logged if e.type is EventType.CHAT_MESSAGE]
        assert len(chat_events) == 1
        ev = chat_events[0]
        assert ev.actor == "auto_interpret"
        assert ev.task_id == "task_ok"
        assert ev.data_class is DataClass.D2
        assert ev.payload == {
            "session_id": session.session_id,
            "task_id": "task_ok",
            "owner_user_id": "local",
            "role": "assistant",
        }


# ---- 4. Generative Domain UI Cards (bacmap.data_card) ------------------------


class TestDataCards:
    def test_validate_data_card_sanitization_and_limits(self) -> None:
        table = validate_data_card(
            {
                "kind": "table",
                "title": "Species summary",
                "columns": ["Species", "Count"],
                "rows": [["Salmonella", 12], ["Shigella"]],
                "note": "Aggregated counts",
            }
        )
        assert table is not None
        assert table["rows"] == [["Salmonella", 12], ["Shigella", None]]

        # Reject >20 columns, >100 rows, non-finite float
        assert (
            validate_data_card(
                {"kind": "table", "title": "Wide", "columns": [f"c{i}" for i in range(21)], "rows": []}
            )
            is None
        )
        assert (
            validate_data_card(
                {
                    "kind": "table",
                    "title": "Tall",
                    "columns": ["a"],
                    "rows": [[i] for i in range(101)],
                }
            )
            is None
        )
        assert (
            validate_data_card(
                {"kind": "table", "title": "Inf", "columns": ["a"], "rows": [[float("inf")]]}
            )
            is None
        )

        # Entities card
        ent = validate_data_card(
            {
                "kind": "entities",
                "title": "Top hits",
                "items": [{"entity_type": "sample", "entity_id": "S1", "badge": "ST11"}],
            }
        )
        assert ent is not None and ent["items"][0]["entity_id"] == "S1"
        assert (
            validate_data_card(
                {
                    "kind": "entities",
                    "title": "Bad",
                    "items": [{"entity_type": "invalid", "entity_id": "S1"}],
                }
            )
            is None
        )

        # curate_preview rejected for can_read_all=False and strips unknown/D4 keys
        raw_curate = {
            "kind": "curate_preview",
            "title": "Preview",
            "scope": {"pathogen": "Salmonella"},
            "candidate": {
                "n_scanned": 1,
                "n_strains": 1,
                "n_excluded": 0,
                "n_superseded": 0,
                "gate": {"gate": "baseline_release", "verdict": "pass", "problems": []},
                "strains": [
                    {
                        "strain_id": "S1",
                        "isolate_id": "ISO1",
                        "species": "Salmonella",
                        "patient_name": "LEAKED_PII",
                    }
                ],
                "excluded": [],
                "superseded": [],
                "representative_runs": {},
            },
        }
        assert validate_data_card(raw_curate, can_read_all=False) is None
        sanitized = validate_data_card(raw_curate, can_read_all=True)
        assert sanitized is not None
        assert "patient_name" not in sanitized["candidate"]["strains"][0]
        assert "LEAKED_PII" not in json.dumps(sanitized)

    def test_present_table_and_entities_emit_persist_and_obey_ceiling(
        self, tmp_path: Path
    ) -> None:
        from pydantic_ai.models.function import DeltaToolCall, FunctionModel

        async def stream_fn(messages: Any, info: Any) -> Any:
            has_return = any(
                getattr(p, "part_kind", "") == "tool-return"
                for m in messages
                for p in getattr(m, "parts", [])
            )
            if has_return:
                yield "已渲染表格与实体卡片"
            else:
                yield {
                    0: DeltaToolCall(
                        name="bacmap_present_table",
                        json_args=json.dumps(
                            {
                                "title": "物种统计",
                                "columns": ["物种", "数量"],
                                "rows": [["Salmonella", 5]],
                                "note": "仅聚合",
                            }
                        ),
                    ),
                    1: DeltaToolCall(
                        name="bacmap_present_entities",
                        json_args=json.dumps(
                            {
                                "title": "相关样本",
                                "items": [
                                    {"entity_type": "sample", "entity_id": "S1", "badge": "SAL"}
                                ],
                            }
                        ),
                    ),
                }

        home = tmp_path / "home"
        home.mkdir()
        engine = _stub_engine(home)
        backend = BuiltinChatBackend(
            home,
            engine,
            _llm_config(),
            WebChatConfig().builtin,
            model_override=FunctionModel(stream_function=stream_fn),
        )
        orch = ChatOrchestrator(
            home,
            engine,
            WebChatConfig(mode="builtin"),
            builtin_backend_factory=lambda: backend,
        )
        actor = _actor()
        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            session = store.create_session(actor.user_id)

        events = _run(_collect(orch.stream_run(session.session_id, "展示表格", actor)))
        data_events = [
            e for e in events if isinstance(e, CustomEvent) and e.name == "bacmap.data_card"
        ]
        assert [e.value["kind"] for e in data_events] == ["table", "entities"]

        with ChatStore(home / "data" / "bacmap.sqlite") as store:
            msgs = store.list_messages(session.session_id, actor.user_id)
        persisted = [c for c in msgs[-1].cards if c.get("type") == "bacmap.data_card"]
        assert [c["kind"] for c in persisted] == ["table", "entities"]

        # Ceiling enforcement on cloud D1: PII/sample-id table withheld, D0 table allowed
        cloud_backend = BuiltinChatBackend(
            home,
            engine,
            _llm_config(location="cloud", cloud_max=DataClass.D1),
            WebChatConfig().builtin,
        )
        side: list[Any] = []
        ctx = ChatRunContext(
            session_id="cs_1", thread_id="cs_1", run_id="r1", message="hi", actor=actor
        )
        d1_tools = {t.name: t for t in cloud_backend._build_tools(ctx, DataClass.D1, side)}
        assert "bacmap_preview_curate_candidate" not in d1_tools

        withheld = json.loads(
            d1_tools["bacmap_present_table"].function(
                title="Patients", columns=["Name"], rows=[["患者张三 13800000000"]]
            )
        )
        assert withheld["withheld"] is True
        assert side == []

        allowed = json.loads(
            d1_tools["bacmap_present_table"].function(
                title="Aggregate", columns=["Species", "Count"], rows=[["Salmonella", 3]]
            )
        )
        assert allowed["ok"] is True
        assert len(side) == 1 and side[0].value["kind"] == "table"

    def test_preview_curate_candidate_readonly_and_role_gated(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        (home / "data").mkdir(parents=True)
        # Seed one passing sample and one missing-metadata sample
        s1_dir = home / "results" / "S1" / "report"
        s1_dir.mkdir(parents=True)
        (s1_dir / "S1_summary.json").write_text(
            json.dumps(
                {
                    "sample": "S1",
                    "input_type": "assembly_only",
                    "steps": {
                        "species": {"verdict": "Salmonella_enterica"},
                        "serotype": {"value": "Typhimurium"},
                        "mlst": "FILE\tSCHEME\tST\nS1\tsalmonella\t19\n",
                        "amr": {},
                        "plasmid": {},
                    },
                }
            ),
            encoding="utf-8",
        )
        s2_dir = home / "results" / "S2" / "report"
        s2_dir.mkdir(parents=True)
        (s2_dir / "S2_summary.json").write_text(
            json.dumps(
                {
                    "sample": "S2",
                    "input_type": "assembly_only",
                    "steps": {
                        "species": {"verdict": "Salmonella_enterica"},
                    },
                }
            ),
            encoding="utf-8",
        )
        with StrainMetadataService(home / "data" / "bacmap.sqlite") as meta_svc:
            meta_svc.upsert(
                "S1",
                {
                    "sample_id": "S1",
                    "isolation_date": "2026-01-15",
                    "province": "Guangdong",
                    "sample_source": "food",
                    "patient_name": "SHOULD_NOT_LEAK",
                },
            )

        engine = _stub_engine(home)
        backend = BuiltinChatBackend(home, engine, _llm_config(), WebChatConfig().builtin)

        # Role.USER does not see bacmap_preview_curate_candidate
        user_ctx = ChatRunContext(
            session_id="cs_u", thread_id="cs_u", run_id="r1", message="hi", actor=_user_actor()
        )
        user_tools = {t.name for t in backend._build_tools(user_ctx, DataClass.D4, [])}
        assert "bacmap_preview_curate_candidate" not in user_tools

        # Admin at D2+ gets tool and produces read-only preview card
        side: list[Any] = []
        admin_ctx = ChatRunContext(
            session_id="cs_a", thread_id="cs_a", run_id="r2", message="hi", actor=_actor()
        )
        admin_tools = {
            t.name: t for t in backend._build_tools(admin_ctx, DataClass.D2, side)
        }
        assert "bacmap_preview_curate_candidate" in admin_tools

        raw = admin_tools["bacmap_preview_curate_candidate"].function(pathogen="Salmonella")
        res = json.loads(raw)
        assert res["ok"] is True
        assert res["n_strains"] == 1
        assert res["n_excluded"] == 1
        assert res["gate_verdict"] == "pass"
        # Pure read-only: baseline.sqlite must NOT be created!
        assert not (home / "baseline.sqlite").exists()

        assert len(side) == 1
        card_ev = side[0]
        assert isinstance(card_ev, CustomEvent) and card_ev.name == "bacmap.data_card"
        assert card_ev.value["kind"] == "curate_preview"
        cand = card_ev.value["candidate"]
        assert cand["schema"] == "bacmap.curate_candidate_view/1"
        assert cand["n_strains"] == 1
        assert cand["strains"][0]["strain_id"] == "S1"
        assert cand["excluded"][0]["strain_id"] == "S2"
        assert "isolation_date" in cand["excluded"][0]["missing"]
        assert "SHOULD_NOT_LEAK" not in json.dumps(card_ev.value)
