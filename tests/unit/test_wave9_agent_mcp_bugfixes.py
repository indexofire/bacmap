"""Wave 9 Batch 9D — Agent, LLM, Chat & MCP regression tests (W9-S1-1..W9-S1-12)."""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from bacmap.agent.chat.types import ChatActor, ChatMessage, ChatRunContext, PageContext
from bacmap.tools.spec import DataClass


def _actor(username: str = "alice", role: str = "analyst") -> ChatActor:
    return ChatActor(
        user_id=f"u_{username}",
        username=username,
        role=role,
        can_read_all=role in {"admin", "analyst", "researcher"},
        can_confirm_plans=role in {"admin", "analyst"},
        is_admin=role == "admin",
    )


def _make_ctx(
    message: str = "hello",
    *,
    backend_id: str = "dsh",
    history: list[ChatMessage] | None = None,
    page_context: PageContext | None = None,
) -> ChatRunContext:
    return ChatRunContext(
        session_id="sess1",
        thread_id="th1",
        run_id="run1",
        message=message,
        backend_id=backend_id,
        actor=_actor("alice", "analyst"),
        history=history or [],
        page_context=page_context,
    )


# ---------------------------------------------------------------------------
# W9-S1-1 (P0): enforce_external_policy respects home config + ai_max cap &
#               all 3 external backends pass home=self._home
# ---------------------------------------------------------------------------


def test_w9_s1_1_external_policy_passes_home_and_caps_debug_d4_by_ai_max(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.agent.chat import acp, external, pi_rpc

    # All 3 call sites must pass home=self._home.
    assert "home=self._home" in inspect.getsource(acp.AcpStdioBackend._prompt)
    assert "home=self._home" in inspect.getsource(acp.AcpHttpBackend._run_session)
    assert "home=self._home" in inspect.getsource(pi_rpc.PiRpcExternalBackend._prompt)

    # Default cloud_max_data_class=D1 must block D2 prompt when home is provided.
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda: False)
    ctx_d2 = _make_ctx(message="请查一下样本 SAM-001 的耐药情况")
    with pytest.raises(external.DataClassViolationError):
        external.enforce_external_policy(ctx_d2, home=tmp_path, backend_id="dsh")

    # Even with debug_allow_cloud_d4=True, ai_max_data_class=D1 must remain a hard cap.
    (tmp_path / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D2"\nai_max_data_class = "D1"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda: True)
    with pytest.raises(external.DataClassViolationError):
        external.enforce_external_policy(ctx_d2, home=tmp_path, backend_id="dsh")


# ---------------------------------------------------------------------------
# W9-S1-2 (P0): bacmap_research_evidence works on sessions without AttributeError
#               and fails closed on unmapped/D3+ edges
# ---------------------------------------------------------------------------


def test_w9_s1_2_research_evidence_handles_sessions_and_fails_closed(
    tmp_path: Path,
) -> None:
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.server import _evidence_item_class
    from bacmap.research.service import ResearchObjectService
    from bacmap.research.store import ResearchObjectStore, ResearchStore

    obj_svc = ResearchObjectService(tmp_path)
    study_d2 = obj_svc.create_study("D2 study", data_class=2, actor="u")
    study_d4 = obj_svc.create_study("D4 study", data_class=4, actor="u")

    from bacmap.research.models import ResearchProfile, SessionStatus

    with ResearchStore(tmp_path) as rstore:
        sess_d4 = rstore.create_session(
            session_id="sess_d4_test",
            run_id="r1",
            gene="blaKPC",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            status=next(iter(SessionStatus)),
            data_class=4,
            created_by="u",
            study_id=study_d4.study_id,
        )
    with ResearchObjectStore(tmp_path) as ostore:
        ostore.add_edge(
            "session",
            sess_d4.session_id,
            "PART_OF",
            "study",
            study_d2.study_id,
            reason="linked",
            actor="u",
        )
        # Must NOT raise AttributeError on "session"!
        cls = _evidence_item_class(ostore, tmp_path, "session", sess_d4.session_id)
        assert cls == 4
        # Unknown/unmapped edge type must NOT silently return D0/None-as-allowed:
        # verify server.py's research_evidence fails closed on unknown types.
        cls_unknown = _evidence_item_class(ostore, tmp_path, "unknown_future_type", "x1")
        assert cls_unknown is None or cls_unknown >= 4

    # End-to-end tool call via MCP server on D2 profile must succeed without crash
    # and filter out the D4 session edge.
    from types import SimpleNamespace

    from bacmap.interfaces.mcp import server as mcp_server

    class _FakeServer:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self, *, name: str, description: str = "") -> Any:
            def _dec(fn: Any) -> Any:
                self.tools[name] = fn
                return fn

            return _dec

    fake_srv = _FakeServer()
    profile = ProfileSpec(
        profile=McpProfile.CLOUD,
        max_data_class=DataClass.D2,
        actor="mcp:cloud",
    )
    mcp_server._register_evidence_tools(
        fake_srv,  # type: ignore[arg-type]
        SimpleNamespace(home=tmp_path),
        None,
        profile,
    )
    # Querying the D4 session directly must return forbidden (not AttributeError!).
    res_sess = json.loads(fake_srv.tools["bacmap_research_evidence"](sess_d4.session_id))
    assert res_sess.get("code") == "forbidden"
    # Querying the D2 study must succeed and omit the edge pointing to the D4 session.
    res_study = json.loads(fake_srv.tools["bacmap_research_evidence"](study_d2.study_id))
    assert isinstance(res_study, list)
    assert all(e.get("src_id") != sess_d4.session_id for e in res_study)


# ---------------------------------------------------------------------------
# W9-S1-3 (P1): AcpHttpBackend passes workdir & _read_paths_allowed blocks
#               file:// URIs and sensitive extensions
# ---------------------------------------------------------------------------


def test_w9_s1_3_acp_permission_blocks_file_uri_and_http_threads_workdir(
    tmp_path: Path,
) -> None:
    from bacmap.agent.chat import acp

    workdir = tmp_path / "work"
    workdir.mkdir()

    # file:///etc/passwd must be denied even with workdir!
    assert not acp._read_paths_allowed(["file:///etc/passwd"], workdir)
    assert not acp._read_paths_allowed(["file://localhost/etc/passwd"], workdir)
    assert not acp._read_paths_allowed(["http://127.0.0.1/secret"], workdir)
    assert not acp._read_paths_allowed([str(workdir / "DATA.SQLITE-SHM")], workdir)
    assert not acp._read_paths_allowed([str(workdir / "personal.json")], workdir)
    assert not acp._read_paths_allowed([str(workdir / "config.toml")], workdir)
    assert acp._read_paths_allowed([f"file://{workdir / 'notes.txt'}"], workdir)

    # _extract_permission_paths must extract rawInput.file / dir / directory / uri.
    extracted = acp._extract_permission_paths(
        {}, {"rawInput": {"file": "/etc/shadow", "uri": "file:///etc/passwd"}}
    )
    assert "/etc/shadow" in extracted
    assert "file:///etc/passwd" in extracted

    # AcpHttpBackend._answer_http_server_request must pass workdir into _decide_permission.
    src = inspect.getsource(acp.AcpHttpBackend._answer_http_server_request)
    assert "workdir=" in src


# ---------------------------------------------------------------------------
# W9-S1-4 (P1): Plan task host-path validation covers ResearchParams.source
#               (MCP + Web chat) and sample_sheet_id for Role.USER
# ---------------------------------------------------------------------------


def test_w9_s1_4_plan_task_validation_blocks_research_source_and_chat_host_paths(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from bacmap.agent.llm.chat import _PlanTooling
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.server import _register_plan_tools
    from bacmap.store.migrations import migrate
    from bacmap.tasks.params import AnalyzeParams, ResearchParams
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    migrate(tmp_path / "tasks.sqlite", TASKS_MIGRATIONS)
    (tmp_path / "personal.json").write_text("{}", encoding="utf-8")

    # 1. MCP _register_plan_tools create_plan must reject ResearchParams.source pointing
    #    to BACMAP_HOME/personal.json or /etc/passwd.
    class _FakeServer:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self, *, name: str, description: str = "") -> Any:
            def _dec(fn: Any) -> Any:
                self.tools[name] = fn
                return fn

            return _dec

    fake_srv = _FakeServer()
    fake_engine = SimpleNamespace(home=tmp_path, db=tmp_path / "tasks.sqlite")
    profile = ProfileSpec(
        profile=McpProfile.LOCAL_TRUSTED,
        max_data_class=DataClass.D4,
        actor="mcp:local",
    )
    _register_plan_tools(fake_srv, fake_engine, profile)  # type: ignore[arg-type]
    bad_task = ResearchParams(
        analysis="gaxis",
        gaxis_action="ingest",
        source=str(tmp_path / "personal.json"),
    )
    res = json.loads(fake_srv.tools["bacmap_create_plan"]([bad_task], rationale="test"))
    assert "error" in res or res.get("code") == "invalid_argument"

    # 2. Web chat _PlanTooling._check_user_tasks must reject dangerous host paths even for admin
    #    and reject unowned sample_sheet_id for Role.USER.
    admin_actor = _actor("admin", "admin")
    tooling_admin = _PlanTooling(
        None,
        fake_engine,
        admin_actor,
        SimpleNamespace(push=lambda _e: None),
    )
    err_admin = tooling_admin._check_user_tasks([bad_task])
    assert err_admin is not None

    user_actor = _actor("bob", "user")
    tooling_user = _PlanTooling(
        None,
        fake_engine,
        user_actor,
        SimpleNamespace(push=lambda _e: None),
    )
    sheet_task = AnalyzeParams(sample_sheet_id="a" * 32)
    err_user = tooling_user._check_user_tasks([sheet_task])
    assert err_user is not None


# ---------------------------------------------------------------------------
# W9-S1-5 (P1): bacmap_research_dag_nodes & artifacts enforce DataClass ceiling
# ---------------------------------------------------------------------------


def test_w9_s1_5_mcp_research_dag_nodes_and_artifacts_enforce_data_class(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from bacmap.interfaces.mcp import server as mcp_server
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.research.dagstore import DagStore
    from bacmap.store.migrations import migrate
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    migrate(tmp_path / "tasks.sqlite", TASKS_MIGRATIONS)
    with DagStore(tmp_path) as store:
        store.ensure_run("t-d4", "h1", 4)
        store.mark_running("t-d4", "n1", "op@1.0")
        aid = store.put_artifact(
            type_="Table", value={"secret": 1}, task_id="t-d4", node_id="n1", data_class=4
        )
        store.mark_succeeded("t-d4", "n1", {"out": aid})

        store.ensure_run("t-d2", "h2", 2)
        store.mark_running("t-d2", "n1", "op@1.0")
        aid2 = store.put_artifact(
            type_="Table", value={"ok": 1}, task_id="t-d2", node_id="n1", data_class=2
        )
        store.mark_succeeded("t-d2", "n1", {"out": aid2})

    class _FakeServer:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self, *, name: str, description: str = "") -> Any:
            def _dec(fn: Any) -> Any:
                self.tools[name] = fn
                return fn

            return _dec

    fake_srv = _FakeServer()
    profile = ProfileSpec(
        profile=McpProfile.CLOUD,
        max_data_class=DataClass.D2,
        actor="mcp:cloud",
    )
    fake_engine = SimpleNamespace(
        home=tmp_path,
        get_task=lambda tid: {"task_id": str(tid), "submitted_by": "mcp:cloud"},
        status=lambda tid: SimpleNamespace(submitted_by="mcp:cloud"),
    )
    mcp_server._register_dag_tools(fake_srv, fake_engine, profile)  # type: ignore[arg-type]

    nodes_d4 = json.loads(fake_srv.tools["bacmap_research_dag_nodes"]("t-d4"))
    assert isinstance(nodes_d4, dict) and nodes_d4.get("code") == "forbidden"
    arts_d4 = json.loads(fake_srv.tools["bacmap_research_dag_artifacts"]("t-d4"))
    assert isinstance(arts_d4, dict) and arts_d4.get("code") == "forbidden"

    arts_d2 = json.loads(fake_srv.tools["bacmap_research_dag_artifacts"]("t-d2"))
    assert isinstance(arts_d2, list) and len(arts_d2) == 1
    assert "path" not in arts_d2[0]  # host path omitted below D3


# ---------------------------------------------------------------------------
# W9-S1-6 (P1): GaxisUpstream.call rejects unvalidated host file paths
# ---------------------------------------------------------------------------


def test_w9_s1_6_gaxis_upstream_rejects_unvalidated_host_paths(tmp_path: Path) -> None:
    from bacmap.interfaces.mcp.upstream.gaxis import GaxisUpstream

    up_d1 = GaxisUpstream(url="http://127.0.0.1:19999", max_data_class="D1")
    out_d1 = asyncio.run(
        up_d1.call("search_chart_assets", {"schema_path": "/etc/passwd"})
    )
    parsed_d1 = json.loads(out_d1)
    assert "error" in parsed_d1
    assert "unreachable" not in parsed_d1["error"].lower()

    up_d3 = GaxisUpstream(url="http://127.0.0.1:19999", max_data_class="D3")
    out_d3 = asyncio.run(
        up_d3.call("describe_data_schema", {"data_path": "/etc/passwd"})
    )
    parsed_d3 = json.loads(out_d3)
    assert "error" in parsed_d3
    assert "unreachable" not in parsed_d3["error"].lower()


# ---------------------------------------------------------------------------
# W9-S1-7 (P1): format_prompt_with_context blocks D2 PageContext under D1
#               ceiling and skips untagged legacy history messages
# ---------------------------------------------------------------------------


def test_w9_s1_7_format_prompt_with_context_blocks_d2_page_under_d1_and_untagged_history() -> None:
    from bacmap.agent.chat.external import format_prompt_with_context

    ctx = _make_ctx(
        message="请帮我解释耐药机制",
        backend_id="dsh",
        page_context=PageContext(
            route="/samples/kp_01",
            entity_type="sample",
            entity_id="kp_01",
            data_class="D2",
        ),
        history=[
            ChatMessage(
                message_id="m1",
                session_id="sess1",
                role="user",
                content="untagged secret note kp_01",
                backend_id="",
                created_at="2026-01-01T00:00:00Z",
            ),
            ChatMessage(
                message_id="m2",
                session_id="sess1",
                role="user",
                content="tagged dsh question",
                backend_id="dsh",
                created_at="2026-01-01T00:00:01Z",
            ),
        ],
    )
    rendered = format_prompt_with_context(
        ctx, backend_id="dsh", max_data_class=DataClass.D1
    )
    assert "kp_01" not in rendered
    assert "untagged secret note" not in rendered
    assert "tagged dsh question" in rendered


# ---------------------------------------------------------------------------
# W9-S1-8 (P1): LlmGateway._agent_for partitions cache per thread &
#               build_openai_model disables keep-alive socket leaks
# ---------------------------------------------------------------------------


def test_w9_s1_8_llm_gateway_agent_cache_is_thread_scoped() -> None:
    from pydantic import BaseModel

    from bacmap.agent.llm.endpoints import LlmConfig, LlmEndpoint
    from bacmap.agent.llm.gateway import LlmGateway

    class _Out(BaseModel):
        ok: bool = True

    ep = LlmEndpoint(name="local", base_url="http://127.0.0.1:8080/v1", model="m")
    cfg = LlmConfig(endpoints={"local": ep})
    created: list[int] = []

    def _factory(_ep: LlmEndpoint, _ot: type[BaseModel], _ins: str | None) -> object:
        tid = threading.get_ident()
        created.append(tid)
        return object()

    gw = LlmGateway(cfg, agent_factory=_factory)
    a1 = gw._agent_for(ep, _Out)
    a2 = gw._agent_for(ep, _Out)
    assert a1 is a2  # same thread hits cache

    other: list[object] = []
    t = threading.Thread(target=lambda: other.append(gw._agent_for(ep, _Out)))
    t.start()
    t.join(timeout=5)
    assert len(other) == 1
    assert other[0] is not a1  # different thread gets its own agent/event-loop client


# ---------------------------------------------------------------------------
# W9-S1-9 (P2): ChatAttachmentStore.save_figure uses allowlist & blocks
#               ancestor symlinks
# ---------------------------------------------------------------------------


def test_w9_s1_9_save_figure_enforces_allowed_roots_and_ancestor_symlinks(
    tmp_path: Path,
) -> None:
    from bacmap.agent.chat.attachments import ChatAttachmentStore

    home = tmp_path / "home"
    allowed = tmp_path / "allowed_renders"
    outside = tmp_path / "private_docs"
    allowed.mkdir(parents=True)
    outside.mkdir(parents=True)

    private_pdf = outside / "private.pdf"
    private_pdf.write_bytes(b"%PDF-1.4\nbody")
    ok_png = allowed / "chart.png"
    ok_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)

    # Ancestor symlink inside allowed pointing outside must be rejected.
    sym_dir = allowed / "link_dir"
    sym_dir.symlink_to(outside)

    store = ChatAttachmentStore(home, allowed_figure_roots=(allowed,))
    assert store.save_figure("s1", "f1", [{"format": "pdf", "path": str(private_pdf)}]) == {}
    assert (
        store.save_figure("s1", "f2", [{"format": "pdf", "path": str(sym_dir / "private.pdf")}])
        == {}
    )
    saved = store.save_figure("s1", "f3", [{"format": "png", "path": str(ok_png)}])
    assert "png" in saved


# ---------------------------------------------------------------------------
# W9-S1-10 (P2): AG-UI lifecycle cleanup on mid-stream errors & Pi RPC close
# ---------------------------------------------------------------------------


def test_w9_s1_10_agui_midstream_error_closes_open_events_and_pi_stops_after_error() -> None:
    from pydantic_ai.messages import PartStartEvent, TextPart

    from bacmap.agent.chat.pi_rpc import PiRpcEventTranslator
    from bacmap.agent.llm.chat import BuiltinChatBackend

    # 1. PiRpcEventTranslator.close() must close open tool calls.
    tr = PiRpcEventTranslator(can_confirm=False)
    tr.translate(
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "toolcall_start",
                "contentIndex": 0,
                "partial": {
                    "content": [{"type": "toolCall", "id": "tc1", "name": "bio_x"}]
                },
            },
        }
    )
    closed = tr.close()
    assert any(getattr(ev, "type", "") == "TOOL_CALL_END" for ev in closed)

    # 2. BuiltinChatBackend._stream_model_events must close open TextMessageStart on error.
    class _ExplodingStream:
        def __init__(self) -> None:
            self._step = 0

        def __aiter__(self) -> _ExplodingStream:
            return self

        async def __anext__(self) -> Any:
            if self._step == 0:
                self._step = 1
                return PartStartEvent(index=0, part=TextPart(content="partial"))
            raise RuntimeError("upstream reset")

    async def _collect_until_err() -> list[Any]:
        events: list[Any] = []
        backend = BuiltinChatBackend.__new__(BuiltinChatBackend)
        with pytest.raises(RuntimeError, match="upstream reset"):
            async for ev in backend._stream_model_events(_ExplodingStream(), _make_ctx()):
                events.append(ev)
        return events

    evs = asyncio.run(_collect_until_err())
    types = [getattr(e, "type", "") for e in evs]
    assert "TEXT_MESSAGE_START" in types
    assert "TEXT_MESSAGE_END" in types


# ---------------------------------------------------------------------------
# W9-S1-11 (P2): MCP redaction gaps (_serialize_task_status, database_status)
#                and DataClassViolationError handling in bacmap_research_plan
# ---------------------------------------------------------------------------


def test_w9_s1_11_mcp_redacts_d4_task_message_scrubs_db_paths_and_catches_policy_err(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from pydantic import BaseModel

    from bacmap.agent.llm.gateway import DataClassViolationError
    from bacmap.interfaces.mcp import server as mcp_server
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec

    class _Status(BaseModel):
        task_id: str = "t1"
        state: str = "failed"
        message: str = "患者身份证 110101199001011234 failed at /home/mark/.bacmap/results/x"

    profile_d2 = ProfileSpec(
        profile=McpProfile.CLOUD, max_data_class=DataClass.D2, actor="mcp:cloud"
    )
    serialized = json.loads(mcp_server._serialize_task_status(_Status(), profile_d2))
    assert "110101199001011234" not in serialized["message"]
    assert serialized.get("message_withheld") is True

    # bacmap_database_status on D1 must scrub absolute home path from install commands.
    class _FakeServer:
        def __init__(self) -> None:
            self.tools: dict[str, Any] = {}

        def tool(self, *, name: str, description: str = "") -> Any:
            def _dec(fn: Any) -> Any:
                self.tools[name] = fn
                return fn

            return _dec

    fake_srv = _FakeServer()
    profile_d1 = ProfileSpec(
        profile=McpProfile.CLOUD, max_data_class=DataClass.D1, actor="mcp:cloud"
    )
    fake_engine = SimpleNamespace(home=tmp_path)
    mcp_server._register_database_tool(fake_srv, fake_engine, profile_d1)  # type: ignore[arg-type]

    fake_report = SimpleNamespace(
        ok=False,
        missing=[
            SimpleNamespace(
                name="ref",
                kind="reference",
                install=f"put fasta in {tmp_path}/data/reference/genomes",
            )
        ],
        checked=[],
        skipped=[],
        decisions=[],
        warning="",
    )
    monkeypatch.setattr(
        "bacmap.core.pipeline.resources.preflight_resources",
        lambda *_a, **_kw: fake_report,
    )
    db_out = json.loads(fake_srv.tools["bacmap_database_status"](["S1"]))
    assert str(tmp_path) not in db_out["missing"][0]["install"]

    # bacmap_research_plan must catch DataClassViolationError and return JSON error.
    fake_srv2 = _FakeServer()
    mcp_server._register_dag_tools(fake_srv2, fake_engine, profile_d2)  # type: ignore[arg-type]
    monkeypatch.setattr(
        "bacmap.agent.planner.propose_dag",
        lambda *_a, **_kw: (_ for _ in ()).throw(DataClassViolationError("blocked D4")),
    )
    plan_out = json.loads(fake_srv2.tools["bacmap_research_plan"]("sensitive question"))
    assert plan_out.get("code") == "data_policy"


# ---------------------------------------------------------------------------
# W9-S1-12 (P2): UTF-8 BOM CSV header classification & _safe_research_input_path
#                blocks .sqlite-wal / .sqlite-shm / config.local.yaml
# ---------------------------------------------------------------------------


def test_w9_s1_12_bom_csv_header_classification_and_safe_research_input_path(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from bacmap.agent.llm.chat import _attachment_content_class
    from bacmap.interfaces.mcp.server import _safe_research_input_path

    bom_d4 = tmp_path / "d4_bom.csv"
    bom_d4.write_bytes("\ufeffphone,val\nabc,1\n".encode("utf-8"))
    assert _attachment_content_class(SimpleNamespace(path=str(bom_d4))) == DataClass.D4

    bom_d3 = tmp_path / "d3_bom.csv"
    bom_d3.write_bytes("\ufefffasta,val\nx,1\n".encode("utf-8"))
    assert _attachment_content_class(SimpleNamespace(path=str(bom_d3))) == DataClass.D3

    for forbidden in ("gom.sqlite-wal", "gom.sqlite-shm", "config.local.yaml"):
        f = tmp_path / forbidden
        f.write_text("x", encoding="utf-8")
        with pytest.raises(ValueError, match="protected"):
            _safe_research_input_path(tmp_path, str(f), "data")
