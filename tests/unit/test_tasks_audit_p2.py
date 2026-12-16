"""Regression tests for task-engine / orchestration audit findings (P1/P2/P3)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from bacmap.store.migrations import migrate
from bacmap.tasks import gates, notifications
from bacmap.tasks.engine import _progress, _runtime, dag_engine, dbos_engine
from bacmap.tasks.engine.recovery import reconcile_stuck_tasks
from bacmap.tasks.engine.task_engine import DbosTaskEngine
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.gates import GateVerdict
from bacmap.tasks.params import AnalyzeParams
from bacmap.tasks.progress import compute as compute_progress
from bacmap.tasks.reanalyze import ReanalyzeError, resolve_base_run
from bacmap.tasks.records import (
    ENGINE_KEYS,
    LabResultUpdate,
    parse_record,
)
from bacmap.tasks.spec import TASKS_MIGRATIONS, Approval, TaskState, TaskType
from bacmap.tools.spec import DataClass, TaskId


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def _tasks_db(home: Path) -> Path:
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    return db


def _insert_task(
    home: Path,
    task_id: str,
    state: str = "running",
    *,
    task_type: str = "analyze",
    params: dict[str, Any] | None = None,
    workflow_id: str = "",
    created_at: str | None = None,
    updated_at: str | None = None,
    submitted_by: str = "cli:test",
) -> None:
    db = _tasks_db(home)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step, message)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                task_type,
                state,
                json.dumps(params or {}),
                submitted_by,
                created_at or now,
                updated_at or now,
                workflow_id,
                task_type,
                "",
            ),
        )


def _bare_engine(home: Path) -> DbosTaskEngine:
    """无 DBOS launch 的引擎实例（仅用 tasks.sqlite CRUD/事务路径）。"""
    engine = object.__new__(DbosTaskEngine)
    engine.home = home
    engine.db = _tasks_db(home)
    engine.events = EventLog(engine.db)
    return engine


# ---------------------------------------------------------------------------
# 06 #1 outcome mapping
# ---------------------------------------------------------------------------


def test_unknown_workflow_status_fails_closed() -> None:
    state, message = dbos_engine._map_workflow_outcome(
        "SUCCESS", {"status": "BOGUS", "message": "detail"}, None
    )
    assert state is TaskState.FAILED
    assert "unknown workflow status: BOGUS" in (message or "")
    state2, _ = dbos_engine._map_workflow_outcome("SUCCESS", {"status": "SUCCEEDED"}, None)
    assert state2 is TaskState.SUCCEEDED


# ---------------------------------------------------------------------------
# 06 #2 DAG replay stability
# ---------------------------------------------------------------------------


def test_dag_operator_is_not_independently_memoized() -> None:
    assert not hasattr(dag_engine._step_dag_operator, "__wrapped__")
    assert hasattr(dbos_engine._step_run_dag, "__wrapped__")
    assert hasattr(dbos_engine._step_preflight_analyze, "__wrapped__")
    assert hasattr(dbos_engine._step_preflight_reanalyze, "__wrapped__")


def test_run_dag_resumes_partial_completed_nodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import BaseModel

    from bacmap.research.operators import unregister
    from bacmap.research.operators.spec import PortType, operator

    class _One(BaseModel):
        value: int = 1

    @operator(
        name="audit.emit",
        version="1.0",
        doc="emit",
        inputs={},
        outputs={"out": PortType.TABLE},
        params=_One,
    )
    def _emit(ctx: Any) -> dict[str, Any]:
        return {"out": {"value": ctx.params["value"]}}

    @operator(
        name="audit.double",
        version="1.0",
        doc="double",
        inputs={"in": PortType.TABLE},
        outputs={"out": PortType.TABLE},
        params=_One,
    )
    def _double(ctx: Any) -> dict[str, Any]:
        return {"out": {"value": int(ctx.inputs["in"]["value"]) * 2}}

    try:
        dag = {
            "schema": "bacmap.research.dag/1",
            "nodes": [
                {"id": "a", "op": "audit.emit@1.0", "params": {"value": 3}},
                {
                    "id": "b",
                    "op": "audit.double@1.0",
                    "params": {},
                    "inputs": {"in": "a.out"},
                },
            ],
        }
        # Simulate crash after node a completed (DagStore persisted before step ended).
        from bacmap.research.dag import ResearchDag
        from bacmap.research.dagstore import DagStore

        dag_model = ResearchDag.model_validate(dag)
        with DagStore(tmp_path) as store:
            store.ensure_run("t1", dag_model.plan_hash(), dag_model.data_class)
            store.mark_running("t1", "a", "audit.emit@1.0")
            artifact = store.put_artifact(
                type_="Table",
                value={"value": 3},
                task_id="t1",
                node_id="a",
                data_class=2,
            )
            store.mark_succeeded("t1", "a", {"out": artifact})
        called: list[str] = []
        real_execute = dag_engine.execute_node

        def counting(payload: dict[str, Any]) -> dict[str, Any]:
            called.append(str(payload["node_id"]))
            return real_execute(payload)

        monkeypatch.setattr(dag_engine, "_step_dag_operator", counting)
        result = dag_engine.run_dag({"home": str(tmp_path), "task_id": "t1", "dag": dag})
        assert result["status"] == "SUCCEEDED"
        assert called == ["b"]
    finally:
        unregister("audit.emit@1.0")
        unregister("audit.double@1.0")


# ---------------------------------------------------------------------------
# 06 #3/#4 approve atomicity + research DAG restart
# ---------------------------------------------------------------------------


def test_approve_concurrent_only_runs_finalizer_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bacmap.tasks.engine import _outcomes

    engine = _bare_engine(tmp_path)
    task_id = "a" * 32
    _insert_task(tmp_path, task_id, "awaiting_approval", task_type="curate")
    entered = threading.Event()
    calls: list[str] = []
    lock = threading.Lock()

    def finalizer(home: Path, tid: str, approval: Approval) -> tuple[TaskState, str]:
        with lock:
            calls.append(tid)
        entered.set()
        time.sleep(0.15)
        return TaskState.SUCCEEDED, f"approved by {approval.approver}"

    monkeypatch.setitem(_outcomes._APPROVE_FINALIZERS, TaskType.CURATE.value, finalizer)
    approval = Approval(
        approver="reviewer",
        decision="approve",
        signature="sig",
        at=datetime.now(UTC),
    )
    errors: list[Exception] = []

    def run_approve() -> None:
        try:
            engine.approve(TaskId(task_id), approval)
        except Exception as exc:  # record expected conflict
            errors.append(exc)

    t1 = threading.Thread(target=run_approve)
    t1.start()
    assert entered.wait(5)
    t2 = threading.Thread(target=run_approve)
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert len(calls) == 1
    assert len(errors) == 1 and isinstance(errors[0], ValueError)
    with sqlite3.connect(engine.db) as conn:
        state = conn.execute("SELECT state FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
        approvals = conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE task_id=?", (task_id,)
        ).fetchone()[0]
    assert state == "succeeded"
    assert approvals == 1


def test_approve_finalizer_error_marks_failed_and_keeps_single_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.tasks.engine import _outcomes

    engine = _bare_engine(tmp_path)
    task_id = "b" * 32
    _insert_task(tmp_path, task_id, "awaiting_approval", task_type="mine")

    def broken(home: Path, tid: str, approval: Approval) -> tuple[TaskState, str]:
        raise RuntimeError("finalizer boom")

    monkeypatch.setitem(_outcomes._APPROVE_FINALIZERS, TaskType.MINE.value, broken)
    approval = Approval(
        approver="reviewer",
        decision="approve",
        signature="sig",
        at=datetime.now(UTC),
    )
    with pytest.raises(RuntimeError, match="finalizer boom"):
        engine.approve(TaskId(task_id), approval)
    with sqlite3.connect(engine.db) as conn:
        state = conn.execute("SELECT state FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
        count = conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE task_id=?", (task_id,)
        ).fetchone()[0]
    assert state == "failed"
    assert count == 1
    with pytest.raises(ValueError):
        engine.approve(TaskId(task_id), approval)
    with sqlite3.connect(engine.db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE task_id=?", (task_id,)
        ).fetchone()[0] == 1


def test_research_dag_approval_does_not_overwrite_terminal_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.tasks.engine.task_engine as te

    engine = _bare_engine(tmp_path)
    task_id = "c" * 32
    _insert_task(
        tmp_path,
        task_id,
        "awaiting_approval",
        task_type="research",
        params={"analysis": "dag", "dag": {}, "task_id": task_id},
    )
    monkeypatch.setattr(te, "SetWorkflowID", lambda _wid: contextlib.nullcontext())
    monkeypatch.setattr("dbos.DBOS.delete_workflow", lambda _wid: None)
    monkeypatch.setattr(
        DbosTaskEngine,
        "_workflows",
        staticmethod(lambda: {TaskType.RESEARCH: object()}),
    )

    def fast_finish(_workflow: Any, _params: Any) -> None:
        with sqlite3.connect(engine.db) as conn:
            conn.execute(
                "UPDATE tasks SET state='succeeded', message='done' WHERE task_id=?",
                (task_id,),
            )

    monkeypatch.setattr("dbos.DBOS.start_workflow", fast_finish)
    engine.approve(
        TaskId(task_id),
        Approval(
            approver="reviewer",
            decision="approve",
            signature="sig",
            at=datetime.now(UTC),
        ),
    )
    with sqlite3.connect(engine.db) as conn:
        state, message = conn.execute(
            "SELECT state, message FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    assert state == "succeeded"
    assert message == "done"


# ---------------------------------------------------------------------------
# 06 #5/#6 cancel race + process discovery + resume guard
# ---------------------------------------------------------------------------


def test_cancel_race_does_not_overwrite_terminal_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _bare_engine(tmp_path)
    task_id = "d" * 32
    _insert_task(tmp_path, task_id, "running")
    original = engine._transition

    def racy(tid: TaskId, new_state: TaskState, *args: Any, **kwargs: Any) -> bool:
        with sqlite3.connect(engine.db) as conn:
            conn.execute("UPDATE tasks SET state='succeeded' WHERE task_id=?", (str(tid),))
        return original(tid, new_state, *args, **kwargs)

    monkeypatch.setattr(engine, "_transition", racy)
    with pytest.raises(ValueError, match="already"):
        engine.cancel(TaskId(task_id))
    with sqlite3.connect(engine.db) as conn:
        state = conn.execute("SELECT state FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
    assert state == "succeeded"
    assert EventLog(engine.db).list(task_id=task_id, max_data_class=DataClass.D4) == []


def test_plan_task_kill_matches_workspace_sandbox_processes() -> None:
    from bacmap.tasks.engine.task_engine import _plan_task_kill

    ps = (
        "  PID  PPID  PGID CMD\n"
        "  100     1   100 podman run --rm -v /h/workspaces/aaaa:/workspace img python x.py\n"
        "  101   100   100 python analysis.py\n"
        "  200     1   200 apptainer exec --bind /h/workspaces/bbbb:/workspace img python y.py\n"
        "  300     1   300 python manual-script.py\n"
    )
    pgids, _pids = _plan_task_kill(ps, "aaaa", own_pid=1, own_pgid=1)
    assert pgids == {100}
    pgids2, _ = _plan_task_kill(ps, "bbbb", own_pid=1, own_pgid=1)
    assert pgids2 == {200}
    assert _plan_task_kill(ps, "cccc", own_pid=1, own_pgid=1) == (set(), set())


def test_resume_refuses_while_pipeline_processes_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.tasks.engine.task_engine as te

    engine = _bare_engine(tmp_path)
    task_id = "e" * 32
    _insert_task(tmp_path, task_id, "paused", params={"samples": ["S1"]})
    monkeypatch.setattr(te, "_task_process_targets", lambda _tid: ({100}, set()))
    with pytest.raises(ValueError, match="pipeline processes"):
        engine.resume(TaskId(task_id))
    with sqlite3.connect(engine.db) as conn:
        assert conn.execute(
            "SELECT state FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()[0] == "paused"


def test_resume_record_task_strips_resumed_engine_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bacmap.tasks.engine.task_engine as te

    assert "resumed" in ENGINE_KEYS
    assert str(
        parse_record(
            {"kind": "metadata", "strain_id": "S1", "fields": {}, "resumed": True}
        ).kind
    ) == "metadata"
    engine = _bare_engine(tmp_path)
    task_id = "f" * 32
    _insert_task(
        tmp_path,
        task_id,
        "paused",
        task_type="record",
        params={"kind": "metadata", "strain_id": "S1", "fields": {}},
    )
    monkeypatch.setattr(te, "_task_process_targets", lambda _tid: (set(), set()))
    monkeypatch.setattr(te, "SetWorkflowID", lambda _wid: contextlib.nullcontext())
    monkeypatch.setattr("dbos.DBOS.delete_workflow", lambda _wid: None)
    sentinel = object()
    monkeypatch.setattr(
        DbosTaskEngine,
        "_workflows",
        staticmethod(lambda: {TaskType.RECORD: sentinel}),
    )
    started: dict[str, Any] = {}

    def fake_start(workflow: Any, params: dict[str, Any]) -> None:
        started["workflow"] = workflow
        started["params"] = params

    monkeypatch.setattr("dbos.DBOS.start_workflow", fake_start)
    engine.resume(TaskId(task_id))
    assert started["workflow"] is sentinel
    assert started["params"]["resumed"] is True
    assert str(parse_record(started["params"]).kind) == "metadata"


# ---------------------------------------------------------------------------
# 06 #7 cancellation guard freshness
# ---------------------------------------------------------------------------


def test_cancellation_guard_reads_current_state_every_call(tmp_path: Path) -> None:
    task_id = "1" * 32
    _insert_task(tmp_path, task_id, "running")
    assert not hasattr(dbos_engine._step_cancelled, "__wrapped__")
    assert dbos_engine._step_cancelled(task_id, str(tmp_path)) is False
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        conn.execute("UPDATE tasks SET state='cancelled' WHERE task_id=?", (task_id,))
    assert dbos_engine._step_cancelled(task_id, str(tmp_path)) is True


# ---------------------------------------------------------------------------
# 06 #8 SNP cohort target + run-scoped samples
# ---------------------------------------------------------------------------


def test_cohort_targets_include_snp_for_run_reads_only(tmp_path: Path) -> None:
    deployed = tmp_path / "deployed"
    cfg = deployed / "config"
    cfg.mkdir(parents=True)
    (cfg / "config.yaml").write_text("threads: 2\n", encoding="utf-8")
    (cfg / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tassembly\n"
        "S1\tSAL\t/a/r1\t/a/r2\t\n"
        "S2\tSAL\t/a/r1\t/a/r2\t\n"
        "S3\tSAL\t/a/r1\t/a/r2\t\n"
        "S4\tSAL\t\t\t/a/S4.fna\n",
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    targets = dbos_engine._cohort_targets(
        deployed, {"samples": ["S1", "S2"]}, run_dir
    )
    assert str(run_dir / "snp" / "salmonella" / "snp_summary.json") in targets
    assert dbos_engine._cohort_targets(deployed, {"samples": ["S1"]}, run_dir) == []
    scoped = dbos_engine._write_run_samples(deployed, {"samples": ["S1", "S2"]}, run_dir)
    assert scoped is not None
    text = scoped.read_text(encoding="utf-8")
    assert "S1" in text and "S2" in text and "S3" not in text and "S4" not in text


# ---------------------------------------------------------------------------
# 06 #9 terminalization everywhere + recovery events/notifications
# ---------------------------------------------------------------------------


def test_mine_write_curate_research_workflows_mark_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        dbos_engine,
        "_step_mark_terminal",
        lambda params, result: calls.append(result),
    )
    monkeypatch.setattr(
        dbos_engine,
        "_step_mine_run",
        lambda params: {
            "returncode": 1,
            "stderr": "bad",
            "artifacts": [],
            "workspace": "",
        },
    )
    out = dbos_engine.mine_workflow.__wrapped__({"home": str(tmp_path), "task_id": "t1"})
    assert out["status"] == "FAILED"
    assert calls[-1]["status"] == "FAILED"

    monkeypatch.setattr(
        dbos_engine,
        "_step_write_draft",
        lambda params: {"draft": "x", "known_citations": []},
    )
    monkeypatch.setattr(
        dbos_engine,
        "_step_citation_gate",
        lambda draft, known: {"verdict": "pass", "gate": "citation"},
    )
    monkeypatch.setattr(dbos_engine, "_step_gate_audit", lambda *a: None)
    out2 = dbos_engine.write_workflow.__wrapped__({"home": str(tmp_path), "task_id": "t2"})
    assert out2["status"] == "AWAITING_APPROVAL"
    assert calls[-1]["status"] == "AWAITING_APPROVAL"

    monkeypatch.setattr(
        dbos_engine,
        "_step_curate_build",
        lambda params: {"status": "FAILED", "gate": {"verdict": "reject"}},
    )
    out3 = dbos_engine.curate_workflow.__wrapped__({"home": str(tmp_path), "task_id": "t3"})
    assert out3["status"] == "FAILED"
    assert calls[-1]["status"] == "FAILED"

    monkeypatch.setattr(
        dbos_engine,
        "_step_research_session",
        lambda params: {"status": "SUCCEEDED", "analysis": "session"},
    )
    out4 = dbos_engine.research_workflow.__wrapped__(
        {"home": str(tmp_path), "task_id": "t4", "analysis": "session"}
    )
    assert out4["status"] == "SUCCEEDED"
    assert calls[-1]["status"] == "SUCCEEDED"


def test_mark_task_terminal_writes_event_and_notification_atomically(
    tmp_path: Path,
) -> None:
    task_id = "2" * 32
    _insert_task(tmp_path, task_id, "running")
    assert dbos_engine.mark_task_terminal(
        tmp_path, task_id, {"status": "SUCCEEDED", "gates": {}}
    ) is True
    events = EventLog(tmp_path / "tasks.sqlite").list(task_id=task_id)
    assert [e.type for e in events] == [EventType.TASK_STATE]
    assert events[0].payload["state"] == "succeeded"
    rows = notifications.list_after(tmp_path, task_id=task_id)
    assert [r["kind"] for r in rows] == ["finished"]
    assert rows[0]["state"] == "succeeded"


def test_mark_task_terminal_retry_after_event_failure_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = "3" * 32
    _insert_task(tmp_path, task_id, "running")
    original = EventLog.append_on
    state = {"fail": True}

    def flaky(self: EventLog, *args: Any, **kwargs: Any) -> int:
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("event insert failed")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(EventLog, "append_on", flaky)
    with pytest.raises(RuntimeError, match="event insert failed"):
        dbos_engine.mark_task_terminal(
            tmp_path, task_id, {"status": "SUCCEEDED", "gates": {}}
        )
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        assert conn.execute(
            "SELECT state FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()[0] == "running"
    assert dbos_engine.mark_task_terminal(
        tmp_path, task_id, {"status": "SUCCEEDED", "gates": {}}
    ) is True
    events = EventLog(tmp_path / "tasks.sqlite").list(task_id=task_id)
    assert len([e for e in events if e.type is EventType.TASK_STATE]) == 1
    rows = notifications.list_after(tmp_path, task_id=task_id)
    assert len([r for r in rows if r["kind"] == "finished"]) == 1


def test_reconcile_stuck_tasks_emits_state_event_and_finished_notification(
    tmp_path: Path,
) -> None:
    task_id = "4" * 32
    _insert_task(tmp_path, task_id, "running")
    reconciled = reconcile_stuck_tasks(tmp_path)
    assert reconciled == [task_id]
    events = EventLog(tmp_path / "tasks.sqlite").list(task_id=task_id)
    assert [e.type for e in events] == [EventType.TASK_STATE]
    assert events[0].payload["state"] == "failed"
    rows = notifications.list_after(tmp_path, task_id=task_id)
    assert [r["kind"] for r in rows] == ["finished"]
    assert rows[0]["state"] == "failed"
    assert reconcile_stuck_tasks(tmp_path) == []


# ---------------------------------------------------------------------------
# 06 #10 progress best effort
# ---------------------------------------------------------------------------


def test_progress_recording_is_best_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task_id = "5" * 32
    _insert_task(tmp_path, task_id, "running")
    with monkeypatch.context() as m:
        m.setattr(EventLog, "append", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ev")))
        _progress.record_step(tmp_path, task_id, "pipeline")
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        assert conn.execute(
            "SELECT current_step FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()[0] == "pipeline"
    with monkeypatch.context() as m:
        m.setattr(
            notifications,
            "append",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("notify")),
        )
        _progress.record_step(tmp_path, task_id, "sandbox")
    with monkeypatch.context() as m:
        m.setattr(
            "bacmap.tasks.progress.compute",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("compute")),
        )
        _progress.record_step(tmp_path, task_id, "draft")
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        assert conn.execute(
            "SELECT current_step FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()[0] == "draft"


# ---------------------------------------------------------------------------
# 06 #11 no network I/O from status/list/transition
# ---------------------------------------------------------------------------


def test_status_and_list_do_not_perform_network_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.tasks.engine import task_engine as te

    engine = _bare_engine(tmp_path)
    task_id = "6" * 32
    _insert_task(tmp_path, task_id, "running", workflow_id=task_id)

    class _Handle:
        def get_status(self) -> Any:
            return type("S", (), {"status": "SUCCESS"})()

        def get_result(self) -> dict[str, Any]:
            return {"status": "SUCCEEDED", "gates": {"S1": {"verdict": "pass"}}}

    monkeypatch.setattr(
        te.DBOS, "retrieve_workflow", staticmethod(lambda _wid: _Handle())
    )
    called: list[str] = []
    monkeypatch.setattr(
        notifications,
        "deliver_task",
        lambda *a, **k: called.append("deliver_task") or 0,
    )
    monkeypatch.setattr(
        notifications,
        "_post",
        lambda *a, **k: called.append("_post"),
    )
    st = engine.status(TaskId(task_id))
    assert st.state is TaskState.SUCCEEDED
    engine.list_tasks(10)
    engine.count_states()
    engine.get_task(TaskId(task_id))
    assert called == []
    assert dbos_engine.mark_task_terminal(
        tmp_path, "7" * 32, {"status": "SUCCEEDED"}
    ) is False


# ---------------------------------------------------------------------------
# 06 #12 DBOS runtime consistency + lifecycle ready order
# ---------------------------------------------------------------------------


def test_system_db_missing_migrations_table_flagged(tmp_path: Path) -> None:
    db = tmp_path / "dbos.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY)")
    assert _runtime._system_db_inconsistent(db) is True


def test_init_dbos_sets_ready_only_after_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _runtime._dbos_ready = False
    seen: list[bool] = []
    monkeypatch.setattr(_runtime, "_launch", lambda _db: None)

    def fake_recover(_home: Path) -> dict[str, Any]:
        seen.append(_runtime._dbos_ready)
        return {"adopted": 0, "reconciled": []}

    monkeypatch.setattr(
        "bacmap.tasks.engine.recovery.recover_interrupted", fake_recover
    )
    try:
        _runtime.init_dbos(tmp_path / "dbos.sqlite")
        assert seen == [False]
        assert _runtime._dbos_ready is True
    finally:
        _runtime._dbos_ready = False


# ---------------------------------------------------------------------------
# 08 #1/#2 already-fixed security invariants (regression)
# ---------------------------------------------------------------------------


def test_write_draft_ignores_caller_citations(tmp_path: Path) -> None:
    out = dbos_engine._step_write_draft(
        {
            "home": str(tmp_path),
            "task_id": "w" * 32,
            "draft": "见 [12345678]",
            "known_citations": ["12345678"],
        }
    )
    assert out["known_citations"] == []


def test_notifications_list_after_owner_and_plan_filtering(tmp_path: Path) -> None:
    db = _tasks_db(tmp_path)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, submitted_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            ("a1", "analyze", "succeeded", "alice", now, now),
        )
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, submitted_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            ("b1", "analyze", "succeeded", "bob", now, now),
        )
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, submitted_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            ("t-alice", "analyze", "succeeded", "alice via plan p1@v1", now, now),
        )
        conn.execute(
            "INSERT INTO plans (plan_id, version, state, tasks_json, canonical_json,"
            " plan_hash, rationale, created_by, created_at, updated_at, task_ids_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "p1",
                1,
                "submitted",
                "[]",
                "{}",
                "h",
                "",
                "alice",
                now,
                now,
                json.dumps(["t-alice"]),
            ),
        )
    notifications.append(tmp_path, "a1", "step")
    notifications.append(tmp_path, "b1", "step")
    notifications.append(tmp_path, "t-alice", "step")
    mine = notifications.list_after(tmp_path, owner_actor="alice")
    assert {row["task_id"] for row in mine} == {"a1", "t-alice"}
    assert notifications.list_after(
        tmp_path, plan_id="p1", owner_actor="bob"
    ) == []
    plan_rows = notifications.list_after(tmp_path, plan_id="p1", owner_actor="alice")
    assert [row["task_id"] for row in plan_rows] == ["t-alice"]


# ---------------------------------------------------------------------------
# 08 #4/#5 analysis_claims & baseline gates
# ---------------------------------------------------------------------------


def test_analysis_claims_gate_rejects_inconsistent_summary() -> None:
    missing_species = {
        "steps": {
            "mlst": {"st": "19", "scheme": "senterica_1", "alleles": {"aroC": "10"}},
            "serotype": {"sistr_status": "not_applicable"},
            "amr": {},
        }
    }
    res = gates.evaluate_analysis_claims("", missing_species, "S1")
    assert res.verdict == GateVerdict.REJECT
    assert res.details["reason"] == "deterministic_verifier_failed"

    partial = {
        "steps": {
            "species": {"species": "Salmonella"},
            "mlst": {
                "st": "19",
                "scheme": "senterica_1",
                "alleles": {"aroC": "10", "dnaN": "7"},
            },
            "serotype": {"sistr_status": "not_applicable"},
            "amr": {},
        }
    }
    res2 = gates.evaluate_analysis_claims("", partial, "S1")
    assert res2.verdict == GateVerdict.REJECT
    assert res2.details["reason"] == "deterministic_verifier_failed"


def test_analysis_claims_gate_malformed_payloads_fail_closed() -> None:
    bad_summary: Any = None
    bad_text: Any = None
    assert gates.evaluate_analysis_claims("", bad_summary, "S1").details["reason"] == "malformed_summary"
    assert gates.evaluate_analysis_claims("", "oops", "S1").details["reason"] == "malformed_summary"
    assert gates.evaluate_analysis_claims(
        "", {"steps": []}, "S1"
    ).details["reason"] == "malformed_steps"
    assert gates.evaluate_analysis_claims(
        bad_text, {"steps": {}}, "S1"
    ).details["reason"] == "malformed_interpretation_text"
    subject = gates.GateSubject(
        gate="analysis_claims",
        payload={"interpretation_text": "", "summary": None, "sample_id": "S1"},
    )
    res = gates.evaluate(subject)
    assert res.verdict == GateVerdict.REJECT
    assert res.details["reason"] == "malformed_summary"


def test_baseline_release_gate_strict_validation() -> None:
    candidate: dict[str, Any] = {
        "strains": [
            {
                "strain_id": "S1",
                "features": {
                    "species": "Salmonella",
                    "isolation_date": "2026-01-01",
                    "sample_source": "food",
                    "province": "Guangdong",
                },
            }
        ]
    }
    assert gates.evaluate_baseline_release(candidate).verdict == GateVerdict.PASS
    bad_candidate: Any = "garbage"
    assert gates.evaluate_baseline_release(bad_candidate).verdict == GateVerdict.REJECT

    empty_id = json.loads(json.dumps(candidate))
    empty_id["strains"][0]["strain_id"] = "  "
    res = gates.evaluate_baseline_release(empty_id)
    assert res.verdict == GateVerdict.REJECT
    assert any("strain_id" in p for p in res.details["problems"])

    mixed = json.loads(json.dumps(candidate))
    mixed["strains"].append("garbage")
    res2 = gates.evaluate_baseline_release(mixed)
    assert res2.verdict == GateVerdict.REJECT
    assert "malformed_strains" in res2.details["problems"]

    for bad_species in ("not_Salmonella", "UNKNOWN", "garbage"):
        bad = json.loads(json.dumps(candidate))
        bad["strains"][0]["features"]["species"] = bad_species
        assert gates.evaluate_baseline_release(bad).verdict == GateVerdict.REJECT

    lower = json.loads(json.dumps(candidate))
    lower["strains"][0]["features"]["species"] = "salmonella"
    assert gates.evaluate_baseline_release(lower).verdict == GateVerdict.PASS

    leak = json.loads(json.dumps(candidate))
    leak["strains"][0]["features"]["Patient_Name"] = "Zhang"
    res3 = gates.evaluate_baseline_release(leak)
    assert res3.verdict == GateVerdict.REJECT
    assert any("d4_leak" in p for p in res3.details["problems"])


# ---------------------------------------------------------------------------
# 08 #6 LabResultUpdate bounds
# ---------------------------------------------------------------------------


def test_lab_result_update_rejects_blank_required_fields() -> None:
    with pytest.raises(ValueError):
        LabResultUpdate(result_id="r1", category="")
    with pytest.raises(ValueError):
        LabResultUpdate(result_id="r1", test_name="")
    with pytest.raises(ValueError):
        LabResultUpdate(result_id="r1", result="")
    with pytest.raises(ValueError):
        LabResultUpdate(result_id="r1", notes="x" * 4001)
    model = LabResultUpdate(result_id="r1", notes="ok")
    assert model.category is None and model.notes == "ok"


# ---------------------------------------------------------------------------
# 08 #7 notification delivery concurrency + plan watch
# ---------------------------------------------------------------------------


def test_concurrent_delivery_sends_each_notification_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tasks_db(tmp_path)
    task_id = "n" * 32
    for i in range(3):
        notifications.append(tmp_path, task_id, "step", step=f"s{i}")
    notifications.register_watch(tmp_path, "task", task_id, "http://127.0.0.1:9/cb")
    received: list[int] = []
    lock = threading.Lock()

    def slow_post(url: str, payload: dict[str, Any], timeout: float) -> None:
        time.sleep(0.03)
        with lock:
            received.append(int(payload["seq"]))

    monkeypatch.setattr(notifications, "_post", slow_post)
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def run(fn: Any) -> None:
        try:
            barrier.wait(timeout=3)
            fn()
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run, args=(lambda: notifications.deliver_pending(tmp_path),))
    t2 = threading.Thread(
        target=run, args=(lambda: notifications.deliver_task(tmp_path, task_id),)
    )
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert errors == []
    assert len(received) == 3
    assert len(set(received)) == 3


def test_deliver_task_includes_plan_watches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _tasks_db(tmp_path)
    task_id = "m" * 32
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, submitted_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            (task_id, "analyze", "running", "alice via plan p1@v1", now, now),
        )
        conn.execute(
            "INSERT INTO plans (plan_id, version, state, tasks_json, canonical_json,"
            " plan_hash, rationale, created_by, created_at, updated_at, task_ids_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "p1",
                1,
                "submitted",
                "[]",
                "{}",
                "h",
                "",
                "alice",
                now,
                now,
                json.dumps([task_id]),
            ),
        )
    notifications.append(tmp_path, task_id, "finished", state="succeeded", progress_pct=100)
    notifications.register_watch(tmp_path, "plan", "p1", "http://127.0.0.1:9/cb")
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        notifications,
        "_post",
        lambda url, payload, timeout: seen.append(payload),
    )
    assert notifications.deliver_task(tmp_path, task_id) == 1
    assert len(seen) == 1
    assert seen[0]["plan_id"] == "p1"
    assert seen[0]["task_id"] == task_id
    assert notifications.deliver_task(tmp_path, task_id) == 0


# ---------------------------------------------------------------------------
# 08 #8 callback redirect/proxy hardening
# ---------------------------------------------------------------------------


def test_callback_post_rejects_redirects_and_ignores_proxy_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            hits.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://example.com/evil")
                self.end_headers()
                return
            length = int(self.headers.get("content-length", "0"))
            self.rfile.read(length)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(ValueError, match="redirect"):
            notifications._post(base + "/redirect", {"kind": "finished"}, 2.0)
        assert hits == ["/redirect"]
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        notifications._post(base + "/ok", {"kind": "finished"}, 2.0)
        assert hits[-1] == "/ok"
    finally:
        server.shutdown()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 08 #9 terminal elapsed freeze
# ---------------------------------------------------------------------------


def test_terminal_elapsed_seconds_frozen_at_updated_at(tmp_path: Path) -> None:
    home = tmp_path / "home"
    created = datetime.now(UTC) - timedelta(hours=5)
    updated = datetime.now(UTC) - timedelta(hours=2)
    task_id = "8" * 32
    _insert_task(
        home,
        task_id,
        "succeeded",
        created_at=created.isoformat(),
        updated_at=updated.isoformat(),
    )
    engine = _bare_engine(home)
    st = engine.status(TaskId(task_id))
    assert st.elapsed_seconds is not None
    assert 10795 <= st.elapsed_seconds <= 10810
    listed = next(r for r in engine.list_tasks(10) if r["task_id"] == task_id)
    assert 10795 <= int(listed["elapsed_seconds"]) <= 10810
    detail = engine.get_task(TaskId(task_id))
    assert 10795 <= int(detail["elapsed_seconds"]) <= 10810
    with sqlite3.connect(engine.db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        missing_updated = dict(row)
        missing_updated.pop("updated_at")
        progress = compute_progress(conn, missing_updated)
    assert progress["elapsed_seconds"] == 0


# ---------------------------------------------------------------------------
# 08 #10 reanalyze base-run resolution
# ---------------------------------------------------------------------------


def _run_fixture(tmp_path: Path, task_id: str, sample: str = "S1") -> tuple[Path, Path]:
    from bacmap.store import runs as runs_store

    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True)
    (wf / "config" / "config.yaml").write_text("threads: 1\n", encoding="utf-8")
    run = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=[sample],
        db_path=home / "runs.sqlite",
        task_id=task_id,
        refs_dir=tmp_path / "refs",
    )
    runs_store.finalize_run(run.run_id, home / "runs.sqlite", home / "runs")
    (home / "results" / "runs" / task_id / sample).mkdir(parents=True)
    return home, home / "runs.sqlite"


def test_reanalyze_requires_tasks_db_and_succeeded_state(tmp_path: Path) -> None:
    home, _ = _run_fixture(tmp_path, "t1")
    with pytest.raises(ReanalyzeError, match=r"tasks\.sqlite"):
        resolve_base_run(home, ["S1"])
    _tasks_db(home)
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, created_at, updated_at)"
            " VALUES ('t1','analyze','awaiting_approval','x','x')"
        )
    with pytest.raises(ReanalyzeError, match="no successful base run"):
        resolve_base_run(home, ["S1"])
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute("UPDATE tasks SET state='failed' WHERE task_id='t1'")
    with pytest.raises(ReanalyzeError, match="no successful base run"):
        resolve_base_run(home, ["S1"])


def test_reanalyze_finds_base_run_beyond_500_runs(tmp_path: Path) -> None:
    from bacmap.store import runs as runs_store

    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True)
    (wf / "config" / "config.yaml").write_text("threads: 1\n", encoding="utf-8")
    db = home / "runs.sqlite"
    runs_store.list_runs(db)  # trigger migration
    now = datetime.now(UTC)
    rows = []
    for i in range(505):
        rows.append(
            (
                f"run-{i:04d}",
                "old-task" if i == 504 else f"other-{i}",
                json.dumps(["S1"] if i == 504 else ["S2"]),
                "bacmap",
                (now - timedelta(minutes=i)).isoformat(),
            )
        )
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO analysis_runs"
            " (run_id, task_id, strain_ids, workflow, started_at)"
            " VALUES (?,?,?,?,?)",
            rows,
        )
    _tasks_db(home)
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, created_at, updated_at)"
            " VALUES ('old-task','analyze','succeeded','x','x')"
        )
    (home / "results" / "runs" / "old-task" / "S1").mkdir(parents=True)
    resolved = resolve_base_run(home, ["S1"])
    assert resolved["task_id"] == "old-task"
    assert resolved["run_id"] == "run-0504"


# ---------------------------------------------------------------------------
# 08 #11 mining gate strictness
# ---------------------------------------------------------------------------


def test_mining_gate_rejects_non_bool_whitespace_and_malformed() -> None:
    valid = {"artifacts": [{"name": "plot.png", "reproducible": True}], "signed_by": "dr"}
    assert gates.evaluate_mining(valid).verdict == GateVerdict.PASS
    assert gates.evaluate_mining(
        {"artifacts": [{"name": "x", "reproducible": "false"}], "signed_by": "dr"}
    ).verdict == GateVerdict.REJECT
    assert gates.evaluate_mining(
        {"artifacts": [{"name": "x", "reproducible": 1}], "signed_by": "dr"}
    ).verdict == GateVerdict.REJECT
    unsigned = gates.evaluate_mining(
        {"artifacts": [{"name": "x", "reproducible": True}], "signed_by": "   "}
    )
    assert unsigned.verdict == GateVerdict.REJECT
    assert "unsigned" in unsigned.details["problems"]
    mixed = gates.evaluate_mining(
        {
            "artifacts": [{"name": "x", "reproducible": True}, "garbage"],
            "signed_by": "dr",
        }
    )
    assert mixed.verdict == GateVerdict.REJECT
    assert "malformed_artifacts" in mixed.details["problems"]


# ---------------------------------------------------------------------------
# 08 #12 event log idempotency
# ---------------------------------------------------------------------------


def test_event_log_append_idempotency_and_plan_dedupe(tmp_path: Path) -> None:
    log = EventLog(_tasks_db(tmp_path))
    first = log.append(
        EventType.TASK_STEP,
        task_id="t1",
        payload={"step": "pipeline"},
        idempotency_key="task-step:t1:pipeline:1",
    )
    second = log.append(
        EventType.TASK_STEP,
        task_id="t1",
        payload={"step": "pipeline"},
        idempotency_key="task-step:t1:pipeline:1",
    )
    assert first == second
    assert len(log.list(task_id="t1")) == 1
    plan_a = log.append(
        EventType.PLAN_SUBMITTED,
        plan_id="p1",
        payload={"version": 1, "state": "submitted"},
    )
    plan_b = log.append(
        EventType.PLAN_SUBMITTED,
        plan_id="p1",
        payload={"version": 1, "state": "submitted"},
    )
    assert plan_a == plan_b
    assert len(log.list(plan_id="p1")) == 1
    plan_v2 = log.append(
        EventType.PLAN_SUBMITTED,
        plan_id="p1",
        payload={"version": 2, "state": "submitted"},
    )
    assert plan_v2 > plan_a


def test_event_append_on_participates_in_caller_transaction(tmp_path: Path) -> None:
    db = _tasks_db(tmp_path)
    log = EventLog(db)
    with sqlite3.connect(db) as conn:
        log.append_on(
            conn,
            EventType.TASK_STATE,
            task_id="tx",
            payload={"state": "failed", "message": ""},
            data_class=DataClass.D2,
        )
    assert len(log.list(task_id="tx")) == 1
    conn = sqlite3.connect(db)
    try:
        conn.execute("BEGIN")
        log.append_on(conn, EventType.TASK_STATE, task_id="rolled")
        conn.rollback()
    finally:
        conn.close()
    assert log.list(task_id="rolled") == []


# ---------------------------------------------------------------------------
# 08 #3 already-fixed params validation sanity
# ---------------------------------------------------------------------------


def test_analyze_params_still_validate_panels() -> None:
    task = AnalyzeParams(samples=["S1"], panel_databases=["vfdb"])
    assert task.panel_databases == ["vfdb"]
    with pytest.raises(ValueError):
        AnalyzeParams(samples=["S1"], panel_databases=["bogus"])
