"""Wave 10 Batch B regression tests: Agent, LLM, MCP & Tasks Engine (W10-S4-1..7, 9..12)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bacmap.agent.chat.types import ChatActor, ChatRunContext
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


def _ctx(message: str = "hello") -> ChatRunContext:
    return ChatRunContext(
        session_id="sess1",
        thread_id="th1",
        run_id="run1",
        message=message,
        backend_id="dsh",
        actor=_actor(),
    )


# ---------------------------------------------------------------------------
# W10-S4-1 (P0): Engine-side sandbox input-path confinement in mine & advstats
# ---------------------------------------------------------------------------


def test_w10_s4_1_engine_blocks_sensitive_and_protected_home_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.agent.sandbox.access import InputPathError
    from bacmap.tasks.engine import dbos_engine as eng

    home = tmp_path / "home"
    home.mkdir()
    secret = home / "personal.json"
    secret.write_text('{"hash":"secret"}', encoding="utf-8")
    cfg = home / "config.toml"
    cfg.write_text("[debug]\nenabled = false\n", encoding="utf-8")

    mounted: list[Any] = []
    monkeypatch.setattr(eng, "_run_sandbox", lambda spec: mounted.append(spec))

    # 1. _step_mine_run must reject /etc/passwd and protected home files BEFORE registering/mounting
    mine_fn = getattr(eng._step_mine_run, "__wrapped__", eng._step_mine_run)
    with pytest.raises(InputPathError):
        mine_fn(
            {
                "home": str(home),
                "task_id": "t_mine_1",
                "script": "print(1)\n",
                "input_paths": [str(secret)],
            }
        )
    assert mounted == []

    if Path("/etc/passwd").is_file():
        with pytest.raises(InputPathError):
            mine_fn(
                {
                    "home": str(home),
                    "task_id": "t_mine_2",
                    "script": "print(1)\n",
                    "input_paths": ["/etc/passwd"],
                }
            )
        assert mounted == []

    # 2. _step_research_advstats must reject protected home config.toml (returns failure, never mounts)
    adv_fn = getattr(eng._step_research_advstats, "__wrapped__", eng._step_research_advstats)
    res = adv_fn(
        {
            "home": str(home),
            "task_id": "t_adv_1",
            "method": "mixed_logistic",
            "data_path": str(cfg),
            "outcome": "y",
            "group": "g",
            "predictors": ["x"],
        }
    )
    assert res["status"] == "FAILED"
    assert mounted == []


# ---------------------------------------------------------------------------
# W10-S4-2 (P1): _TaskTooling._structural_result_class reads params_json & DagStore
# ---------------------------------------------------------------------------


def test_w10_s4_2_chat_task_result_enforces_structural_class_from_tasks_db(
    tmp_path: Path,
) -> None:
    from bacmap.agent.llm.chat import _TaskTooling
    from bacmap.store.migrations import migrate
    from bacmap.tasks.spec import TASKS_MIGRATIONS, TaskState, TaskStatus

    home = tmp_path / "home"
    home.mkdir()
    tasks_db = home / "tasks.sqlite"
    migrate(tasks_db, TASKS_MIGRATIONS)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(tasks_db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (
                "t_dag_d4",
                "research",
                "succeeded",
                json.dumps({"analysis": "dag", "dag": {"data_class": 4}}),
                "alice",
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (
                "t_mine_d4",
                "mine",
                "succeeded",
                json.dumps({"input_data_class": "D4"}),
                "alice",
                now,
                now,
            ),
        )

    class _EngineStub:
        def __init__(self, h: Path) -> None:
            self.home = h

        def status(self, tid: str) -> TaskStatus:
            return TaskStatus(task_id=tid, state=TaskState.SUCCEEDED)

        def get_task(self, tid: str) -> dict[str, Any]:
            # Real DbosTaskEngine.get_task() omits `params`!
            ttype = "research" if tid == "t_dag_d4" else "mine"
            return {"task_id": tid, "task_type": ttype, "state": "succeeded"}

        def workflow_result(self, tid: str) -> dict[str, Any]:
            if tid == "t_dag_d4":
                return {"status": "SUCCEEDED", "nodes": [{"id": "n1", "label": "opaque"}]}
            return {
                "status": "SUCCEEDED",
                "gates": {"gate": "mining", "verdict": "pass", "details": {"note": "raw"}},
            }

    tooling_d2 = _TaskTooling(
        _EngineStub(home),
        home,
        _actor(),
        DataClass.D2,
        [],
        endpoint=None,
        purpose="chat",
        role="analyst",
    )
    out_dag = json.loads(tooling_d2.task_result("t_dag_d4"))
    assert out_dag.get("result_withheld") is True

    tooling_d3 = _TaskTooling(
        _EngineStub(home),
        home,
        _actor(),
        DataClass.D3,
        [],
        endpoint=None,
        purpose="chat",
        role="analyst",
    )
    out_mine = json.loads(tooling_d3.task_result("t_mine_d4"))
    assert out_mine.get("result_withheld") is True
    # Single-gate dict must not leak details keys as fake sample rows
    assert out_mine.get("gates") == {"mining": {"verdict": "pass"}} or out_mine.get("gates") == {
        "verdict": "pass"
    }


# ---------------------------------------------------------------------------
# W10-S4-3 (P1): enforce_external_policy & _default_profile respect cloud_max under debug
# ---------------------------------------------------------------------------


def test_w10_s4_3_external_policy_and_mcp_default_profile_respect_cloud_max(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.agent.chat import external
    from bacmap.interfaces.mcp import server as mcp_server

    (tmp_path / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D1"\nai_max_data_class = "D4"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda *_a, **_kw: True)

    ctx_d4 = _ctx("患者姓名：张三 身份证号 110101199001011234")
    with pytest.raises(external.DataClassViolationError):
        external.enforce_external_policy(ctx_d4, home=tmp_path, backend_id="dsh")

    # Malformed config with ai_max_data_class = D0 must not fail open to D1
    bad_home = tmp_path / "bad_home"
    bad_home.mkdir()
    (bad_home / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D4"\nai_max_data_class = "D0"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda *_a, **_kw: False)
    eff = external.enforce_external_policy(_ctx("hello"), home=bad_home, backend_id="dsh")
    assert eff is DataClass.D0

    # _default_profile(home) must respect cloud_max_data_class = D1 even with debug switch
    monkeypatch.setattr("bacmap.config.debug_allow_cloud_d4", lambda *_a, **_kw: True)
    prof = mcp_server._default_profile(tmp_path)
    assert prof.max_data_class is DataClass.D1


# ---------------------------------------------------------------------------
# W10-S4-4 (P1): GaxisUpstream uses active --home & unified protected dirs
# ---------------------------------------------------------------------------


def test_w10_s4_4_gaxis_upstream_uses_instance_home_and_unified_protected_dirs(
    tmp_path: Path,
) -> None:
    from bacmap.interfaces.mcp.upstream.gaxis import GaxisUpstream

    lab2 = tmp_path / "lab2"
    (lab2 / "imports").mkdir(parents=True)
    cfg = lab2 / "config.toml"
    cfg.write_text("[debug]\nenabled = false\n", encoding="utf-8")
    imp = lab2 / "imports" / "patients.csv"
    imp.write_text("id,name\n1,Alice\n", encoding="utf-8")

    upstream = GaxisUpstream(url="http://127.0.0.1:8765", max_data_class="D3", home=lab2)
    err_cfg = upstream._validate_path_arguments({"data_path": str(cfg)})
    assert err_cfg is not None and "protected" in err_cfg.lower()

    err_imp = upstream._validate_path_arguments({"data_path": str(imp)})
    assert err_imp is not None and "protected" in err_imp.lower()

    err_nested = upstream._validate_path_arguments({"inputs": {"table": str(imp)}})
    assert err_nested is not None


# ---------------------------------------------------------------------------
# W10-S4-5 (P1): dag_runner._build validates tag, scrubs secrets, applies limits
# ---------------------------------------------------------------------------


def test_w10_s4_5_dag_runner_build_validates_tag_scrubs_env_and_hardens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.research.operators.spec import SandboxRequest
    from bacmap.tasks.engine import dag_runner

    monkeypatch.setattr(dag_runner.shutil, "which", lambda _n: "/usr/bin/podman")
    monkeypatch.setenv("BACMAP_WEB_TOKEN", "super-secret-token")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-key")

    # Invalid / colliding tag must be rejected without calling podman
    bad_req = SandboxRequest(
        kind="build",
        workspace=tmp_path,
        dockerfile="FROM scratch\n",
        tag="python:3.12-slim",
    )
    bad_res = dag_runner.run_sandbox(bad_req)
    assert bad_res.returncode != 0
    assert "tag" in bad_res.stderr.lower()

    # Valid bacmap-env:<digest> tag must strip secrets and include hardening + resource flags
    captured: dict[str, Any] = {}

    def _fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[:2] == ["podman", "build"]:
            captured["cmd"] = list(cmd)
            captured["env"] = dict(kwargs.get("env") or {})

        class _P:
            returncode = 0
            stdout = "sha256:abc"
            stderr = ""

        return _P()

    monkeypatch.setattr(dag_runner.subprocess, "run", _fake_run)
    good_req = SandboxRequest(
        kind="build",
        workspace=tmp_path,
        dockerfile="FROM scratch\n",
        tag="bacmap-env:deadbeef1234",
        cpu=2,
        mem_gb=4,
    )
    good_res = dag_runner.run_sandbox(good_req)
    assert good_res.returncode == 0
    assert "BACMAP_WEB_TOKEN" not in captured["env"]
    assert "OPENAI_API_KEY" not in captured["env"]
    assert "--cap-drop=ALL" in captured["cmd"]
    assert "--security-opt=no-new-privileges" in captured["cmd"]
    assert "--memory=4g" in captured["cmd"]
    assert "--cpus=2" in captured["cmd"]


# ---------------------------------------------------------------------------
# W10-S4-6 (P1): _memory_arbiter skips cloud-only endpoints & respects home
# ---------------------------------------------------------------------------


def test_w10_s4_6_memory_arbiter_cloud_only_deployment_does_not_crash(
    tmp_path: Path,
) -> None:
    from bacmap.tasks.engine import dbos_engine as eng

    (tmp_path / "config.toml").write_text(
        '[llm.endpoints.openai]\n'
        'location = "cloud"\n'
        'base_url = "https://api.openai.com/v1"\n'
        'model = "gpt-4o"\n'
        'api_key_env = "OPENAI_API_KEY"\n',
        encoding="utf-8",
    )
    arbiter = eng._memory_arbiter(tmp_path)
    assert arbiter._enabled is False


# ---------------------------------------------------------------------------
# W10-S4-7 (P1): PiRpcExternalBackend drains trailing agent_end/agent_settled on error
# ---------------------------------------------------------------------------


def test_w10_s4_7_pi_rpc_drains_trailing_settle_after_turn_end_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.agent.chat import pi_rpc
    from bacmap.agent.chat.agui import RunErrorEvent, RunFinishedEvent, TextMessageContentEvent

    class _FakePiProcess:
        def __init__(self) -> None:
            self.alive = True
            self.broken = False
            self.retryable_transport_failure = False
            self.stream_error = ""
            self.pending_settles = 0
            self.queue: list[dict[str, Any]] = []
            self.turn = 0

        async def write(self, payload: dict[str, Any], **_kw: Any) -> None:
            if payload.get("type") == "prompt":
                self.turn += 1
                if self.turn == 1:
                    self.queue.extend(
                        [
                            {
                                "type": "turn_end",
                                "message": {
                                    "stopReason": "error",
                                    "errorMessage": "rate limited",
                                },
                            },
                            {"type": "agent_end", "willRetry": False},
                            {"type": "agent_settled"},
                        ]
                    )
                else:
                    self.queue.extend(
                        [
                            {
                                "type": "message_update",
                                "assistantMessageEvent": {
                                    "type": "text_delta",
                                    "delta": "turn2 reply",
                                },
                            },
                            {"type": "agent_settled"},
                        ]
                    )

        async def readline(self) -> dict[str, Any] | None:
            if self.queue:
                return self.queue.pop(0)
            await asyncio.sleep(0.01)
            return None

        async def kill(self) -> None:
            self.alive = False

    fake_proc = _FakePiProcess()

    from bacmap.agent.chat.config import ExternalAgentConfig

    async def _run() -> tuple[list[Any], list[Any]]:
        cfg = ExternalAgentConfig(id="pi", name="Pi", protocol="pi-rpc", command=["pi"])
        backend = pi_rpc.PiRpcExternalBackend(cfg, home=tmp_path)
        t1 = pi_rpc.PiRpcEventTranslator(can_confirm=True)
        await fake_proc.write({"type": "prompt", "id": 1})
        ev1 = [ev async for ev in backend._read_events(fake_proc, 1, t1, _ctx("m1"))]  # type: ignore[arg-type]

        t2 = pi_rpc.PiRpcEventTranslator(can_confirm=True)
        await fake_proc.write({"type": "prompt", "id": 2})
        ev2 = [ev async for ev in backend._read_events(fake_proc, 2, t2, _ctx("m2"))]  # type: ignore[arg-type]
        return ev1, ev2

    ev1, ev2 = asyncio.run(_run())
    assert any(isinstance(e, RunErrorEvent) for e in ev1)
    assert not any(isinstance(e, RunFinishedEvent) for e in ev1)
    deltas = [e.delta for e in ev2 if isinstance(e, TextMessageContentEvent)]
    assert deltas == ["turn2 reply"]
    assert any(isinstance(e, RunFinishedEvent) for e in ev2)


# ---------------------------------------------------------------------------
# W10-S4-9 (P1): ACP _decide_permission inspects input alias, JSON strings, lists & urls
# ---------------------------------------------------------------------------


def test_w10_s4_9_acp_decide_permission_blocks_input_alias_json_list_and_url(
    tmp_path: Path,
) -> None:
    from bacmap.agent.chat.acp import _decide_permission

    opts = [
        {"optionId": "a1", "kind": "allow_once"},
        {"optionId": "r1", "kind": "reject_once"},
    ]
    for tool_call in (
        {"kind": "read", "input": {"path": "/etc/passwd"}},
        {"kind": "read", "rawInput": '{"path": "/etc/passwd"}'},
        {"kind": "read", "rawInput": {"paths": ["/etc/passwd"]}},
        {"kind": "read", "rawInput": {"url": "http://169.254.169.254/latest/meta-data/"}},
        {"kind": "read", "rawInput": "not valid json"},
    ):
        decision = _decide_permission(
            {"options": opts, "toolCall": tool_call},
            auto_approve=False,
            workdir=tmp_path,
        )
        assert decision["outcome"]["optionId"] == "r1", f"bypassed for {tool_call!r}"

    # Bare read tool call without rawInput/input/locations still allowed
    ok = _decide_permission(
        {"options": opts, "toolCall": {"title": "bacmap_list_species", "kind": "read"}},
        auto_approve=False,
        workdir=tmp_path,
    )
    assert ok["outcome"]["optionId"] == "a1"


# ---------------------------------------------------------------------------
# W10-S4-10 (P2): MCP research_dag_nodes fails closed on missing run & scrubs errors
# ---------------------------------------------------------------------------


def test_w10_s4_10_mcp_dag_nodes_missing_run_and_error_scrubbing(tmp_path: Path) -> None:
    from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
    from bacmap.interfaces.mcp.server import build_server
    from bacmap.research.dagstore import DagStore
    from bacmap.store.migrations import migrate
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    home = tmp_path / "home"
    home.mkdir()
    tasks_db = home / "tasks.sqlite"
    migrate(tasks_db, TASKS_MIGRATIONS)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(tasks_db) as conn:
        for tid in ("t_err", "t_orphan"):
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (tid, "research", "failed", "{}", "mcp-stdio:cloud:unknown", now, now),
            )

    with DagStore(home) as store:
        store.ensure_run("t_err", "h1", 2)
        store.mark_running("t_err", "n1", "test.op@1.0")
        store.mark_failed(
            "t_err",
            "n1",
            "FileNotFoundError: /home/lab/patients/patient_13800138000.csv",
        )
        # Orphaned node without a dag_runs row
        store.mark_running("t_orphan", "n1", "test.op@1.0")
        store.mark_failed("t_orphan", "n1", "secret orphan error")

    class _Eng:
        def __init__(self, h: Path) -> None:
            self.home = h
            self.db = h / "tasks.sqlite"

        def get_task(self, tid: str) -> dict[str, Any]:
            return {"task_id": tid, "submitted_by": "mcp-stdio:cloud:unknown"}

    prof_d2 = ProfileSpec(
        profile=McpProfile.CLOUD, max_data_class=DataClass.D2, actor="mcp-stdio:cloud:unknown"
    )
    server = build_server(_Eng(home), profile=prof_d2, home=home)
    tools = {t.name: t.fn for t in server._tool_manager.list_tools()}

    # 1. t_err node error containing host path + mobile phone must be redacted
    err_rows = json.loads(tools["bacmap_research_dag_nodes"](task_id="t_err"))
    assert isinstance(err_rows, list) and len(err_rows) == 1
    assert "13800138000" not in str(err_rows[0].get("error", ""))
    assert "/home/lab/patients" not in str(err_rows[0].get("error", ""))

    # 2. Orphaned run (dag_runs absent) must fail closed under D2
    orphan_out = json.loads(tools["bacmap_research_dag_nodes"](task_id="t_orphan"))
    assert orphan_out == [] or (isinstance(orphan_out, dict) and orphan_out.get("code") == "forbidden")


# ---------------------------------------------------------------------------
# W10-S4-11 (P2): _restart_workflow does not launch DBOS workflow after concurrent cancel
# ---------------------------------------------------------------------------


def test_w10_s4_11_restart_workflow_aborts_if_cancelled_during_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.store.migrations import migrate
    from bacmap.tasks.engine import task_engine as te
    from bacmap.tasks.events import EventLog
    from bacmap.tasks.spec import TASKS_MIGRATIONS, TaskId, TaskType

    home = tmp_path / "home"
    home.mkdir()
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    tid = "c" * 32
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id) VALUES (?,?,?,?,?,?,?,?)",
            (tid, "analyze", "paused", json.dumps({"samples": ["S1"]}), "u", now, now, tid),
        )

    engine = te.DbosTaskEngine.__new__(te.DbosTaskEngine)
    engine.home = home
    engine.db = db
    engine.events = EventLog(db)

    def _delete_and_cancel(_wid: str) -> None:
        # Simulate concurrent cancel() landing right after Tx 1 cleared workflow_id
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE tasks SET state = 'cancelled' WHERE task_id = ?", (tid,))

    started: list[str] = []
    monkeypatch.setattr(te.DBOS, "delete_workflow", _delete_and_cancel)
    monkeypatch.setattr(te.DBOS, "start_workflow", lambda *_a, **_kw: started.append("started"))

    engine._restart_workflow(TaskId(tid), TaskType.ANALYZE, {"samples": ["S1"]}, actor="resume")
    assert started == []
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT state, workflow_id FROM tasks WHERE task_id = ?", (tid,)
        ).fetchone()
    assert row == ("cancelled", "")


# ---------------------------------------------------------------------------
# W10-S4-12 (P2): AcpHttpBackend closes open streams on error & PiRpc orders ToolCallEnd before Result
# ---------------------------------------------------------------------------


def test_w10_s4_12_acp_http_error_closes_stream_and_pi_rpc_orders_tool_end_before_result(
    tmp_path: Path,
) -> None:
    from bacmap.agent.chat.acp import AcpEventTranslator, AcpHttpBackend
    from bacmap.agent.chat.agui import (
        RunErrorEvent,
        TextMessageEndEvent,
        ToolCallEndEvent,
        ToolCallResultEvent,
        ToolCallStartEvent,
    )
    from bacmap.agent.chat.config import ExternalAgentConfig
    from bacmap.agent.chat.pi_rpc import PiRpcEventTranslator

    # 1. PiRpcEventTranslator: toolcall_start -> tool_execution_start -> tool_execution_end
    tr = PiRpcEventTranslator(can_confirm=True)
    e1 = tr.translate(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "toolcall_start", "id": "tc1", "name": "foo"},
        }
    )
    e2 = tr.translate({"type": "tool_execution_start", "toolCallId": "tc1", "toolName": "foo"})
    e3 = tr.translate(
        {"type": "tool_execution_end", "toolCallId": "tc1", "toolName": "foo", "result": "ok"}
    )
    e4 = tr.close()
    seq = [*e1, *e2, *e3, *e4]
    types = [type(e) for e in seq]
    assert types.index(ToolCallStartEvent) < types.index(ToolCallEndEvent) < types.index(
        ToolCallResultEvent
    )
    assert types.count(ToolCallEndEvent) == 1

    # Duplicate / orphan toolcall_end must not emit stray ToolCallEndEvent
    assert tr.translate(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "toolcall_end", "id": "tc1"},
        }
    ) == []
    assert tr.translate(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "toolcall_end", "id": "never_started"},
        }
    ) == []

    # 2. AcpHttpBackend._stream_prompt_events must close open TextMessage before RunErrorEvent
    async def _run_http() -> list[Any]:
        cfg = ExternalAgentConfig(
            id="dsh",
            name="DSH",
            protocol="dsh",
            url="http://127.0.0.1:9999",
        )
        backend = AcpHttpBackend(cfg, home=tmp_path)
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        await q.put(
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "partial"},
                    }
                },
            }
        )
        await q.put({"id": 7, "error": {"message": "boom"}})
        translator = AcpEventTranslator(can_confirm=True)
        return [
            ev
            async for ev in backend._stream_prompt_events(
                None, {}, "s1", q, 7, translator, _ctx("hi")  # type: ignore[arg-type]
            )
        ]

    http_evs = asyncio.run(_run_http())
    http_types = [type(e) for e in http_evs]
    assert TextMessageEndEvent in http_types
    assert RunErrorEvent in http_types
    assert http_types.index(TextMessageEndEvent) < http_types.index(RunErrorEvent)
