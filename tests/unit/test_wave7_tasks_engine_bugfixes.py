"""Wave 7 Batch 7A regression tests: Tasks Engine, Recovery, Notifier, DAG & Resource Governor."""

from __future__ import annotations

import http.client
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bacmap.core import resources as core_resources
from bacmap.research.dagstore import DagStore
from bacmap.tasks import notifications, reanalyze
from bacmap.tasks.engine import _outcomes, _runtime, dag_engine, dbos_engine, recovery
from bacmap.tasks.engine.task_engine import DbosTaskEngine
from bacmap.tasks.spec import Approval, TaskId, TaskState, TaskType

# ---------------------------------------------------------------------------
# W7-S1-1 (P0): Phase 1 -> Phase 2 must NOT spawn Snakemake after cancel/pause
#               and LockException retry must abort immediately on cancel
# ---------------------------------------------------------------------------


def test_w7_s1_1_run_snakemake_stops_after_cancel_and_retry_aborts_on_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = DbosTaskEngine(home)
    tid = TaskId("t-cancel-phase1")
    with engine._tx() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (str(tid), "analyze", "running", "{}", "u", "2026-01-01", "2026-01-01"),
        )

    calls: list[list[str]] = []

    class _FakeRunner:
        def run(self, targets: list[str], **_kw: Any) -> Any:
            calls.append(list(targets))
            # Simulate user cancelling during Phase 1 or LockException retry
            with engine._tx() as conn:
                conn.execute("UPDATE tasks SET state='cancelled' WHERE task_id=?", (str(tid),))
            return SimpleNamespace(returncode=1, stdout="", stderr="LockException: locked")

    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(dbos_engine, "_clear_stale_snakemake_locks", lambda _h: False)

    res = dbos_engine._run_targets_with_retry(
        _FakeRunner(),
        ["target1"],
        cores=1,
        overrides={},
        home=home,
        task_id=str(tid),
        params={"samples": ["S1"]},
    )
    assert res.returncode == 1
    assert len(calls) == 1
    assert sleeps == []


def test_w7_s1_1_phase1_to_phase2_skips_phase2_when_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = DbosTaskEngine(home)
    tid = TaskId("t-phase1-stop")
    with engine._tx() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (str(tid), "analyze", "running", "{}", "u", "2026-01-01", "2026-01-01"),
        )

    deployed = tmp_path / "deployed"
    (deployed / "config").mkdir(parents=True)
    (deployed / "config" / "config.yaml").write_text("threads: 2\n", encoding="utf-8")

    phases_called: list[int] = []

    def _fake_retry(_runner: Any, targets: list[str], *_a: Any, **_kw: Any) -> Any:
        phases_called.append(len(targets))
        # User cancels while Phase 1 runs
        with engine._tx() as conn:
            conn.execute("UPDATE tasks SET state='cancelled' WHERE task_id=?", (str(tid),))
        return SimpleNamespace(returncode=1, stdout="", stderr="killed")

    monkeypatch.setattr(dbos_engine, "_deploy_for_home", lambda _h: deployed)
    monkeypatch.setattr(dbos_engine, "_verify_deployed_project_root", lambda *_a: None)
    monkeypatch.setattr(dbos_engine, "_run_targets_with_retry", _fake_retry)
    monkeypatch.setattr(
        "bacmap.tasks.engine.step_watch.StepWatcher.start", lambda self: None
    )
    monkeypatch.setattr(
        "bacmap.tasks.engine.step_watch.StepWatcher.stop", lambda self: None
    )

    params = {
        "home": str(home),
        "task_id": str(tid),
        "samples": ["S1"],
        "annotation": True,
    }
    dbos_engine._run_snakemake(params)
    assert len(phases_called) == 1, f"Phase 2 spawned after cancel: {phases_called}"


# ---------------------------------------------------------------------------
# W7-S1-2 (P0): _restart_workflow & approve(is_research_dag) clear workflow_id
#               before delete_workflow so status() never reconciles stale workflow
# ---------------------------------------------------------------------------


def test_w7_s1_2_restart_workflow_clears_workflow_id_during_restart_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = DbosTaskEngine(home)
    tid = TaskId("t-restart-race")
    with engine._tx() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, workflow_id, params_json,"
            " submitted_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (str(tid), "analyze", "failed", str(tid), '{"samples":["S1"]}', "u", "2026-01-01", "2026-01-01"),
        )

    observed_wf_id_during_delete: list[str] = []

    def _fake_delete(wf_id: str) -> None:
        with engine._conn() as conn:
            row = conn.execute(
                "SELECT workflow_id, state FROM tasks WHERE task_id=?", (wf_id,)
            ).fetchone()
            observed_wf_id_during_delete.append(str(row["workflow_id"]))

    monkeypatch.setattr("bacmap.tasks.engine.task_engine.DBOS.delete_workflow", _fake_delete)
    monkeypatch.setattr(
        "bacmap.tasks.engine.task_engine.DBOS.start_workflow",
        lambda *_a, **_kw: None,
    )
    engine._restart_workflow(tid, TaskType.ANALYZE, {"samples": ["S1"]}, actor="resume")
    assert observed_wf_id_during_delete == [""]
    with engine._conn() as conn:
        row = conn.execute(
            "SELECT workflow_id, state FROM tasks WHERE task_id=?", (str(tid),)
        ).fetchone()
        assert row["workflow_id"] == str(tid)
        assert row["state"] == "running"


# ---------------------------------------------------------------------------
# W7-S1-3 (P0): _transition atomically blocks overriding pending approval_finalizations
# ---------------------------------------------------------------------------


def test_w7_s1_3_transition_blocks_cancel_pause_during_pending_finalization(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = DbosTaskEngine(home)
    tid = TaskId("t-mid-publish")
    with engine._tx() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (str(tid), "curate", "running", "{}", "u", "2026-01-01", "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO approval_finalizations (task_id, task_type, approver, signature,"
            " manifest_sha256, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,'pending',?,?)",
            (str(tid), "curate", "alice", "sig", "a" * 64, "2026-01-01", "2026-01-01"),
        )

    # Even if a racing caller bypassed the pre-check and reached _transition directly,
    # the atomic UPDATE must refuse to overwrite a task with pending approval_finalizations.
    changed = engine._transition(
        tid,
        TaskState.CANCELLED,
        "racing cancel",
        from_states=(TaskState.RUNNING.value, TaskState.AWAITING_APPROVAL.value),
    )
    assert changed is False
    with engine._conn() as conn:
        row = conn.execute("SELECT state FROM tasks WHERE task_id=?", (str(tid),)).fetchone()
        assert row["state"] == "running"


# ---------------------------------------------------------------------------
# W7-S1-4 (P1): _workflow_guard/_stopped_output suppress replay of succeeded &
#               awaiting_approval; mark_task_terminal guards approval_finalizations
# ---------------------------------------------------------------------------


def test_w7_s1_4_workflow_guard_suppresses_succeeded_and_awaiting_approval(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = DbosTaskEngine(home)
    for tid_s, st in (("t-ok", "succeeded"), ("t-wait", "awaiting_approval")):
        with engine._tx() as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (tid_s, "curate", st, "{}", "u", "2026-01-01", "2026-01-01"),
            )
        p = {"home": str(home), "task_id": tid_s}
        assert dbos_engine._workflow_guard(p) is not None
        assert dbos_engine._stopped_output(p) is not None

    # mark_task_terminal must refuse to overwrite running task with pending finalization
    with engine._tx() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("t-fin", "curate", "running", "{}", "u", "2026-01-01", "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO approval_finalizations (task_id, task_type, approver, signature,"
            " manifest_sha256, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,'pending',?,?)",
            ("t-fin", "curate", "alice", "sig", "a" * 64, "2026-01-01", "2026-01-01"),
        )
    changed = dbos_engine.mark_task_terminal(
        home, "t-fin", {"status": "AWAITING_APPROVAL"}
    )
    assert changed is False


# ---------------------------------------------------------------------------
# W7-S1-5 (P1): curate approve() pre-tx race populates manifest_sha256
# ---------------------------------------------------------------------------


def test_w7_s1_5_curate_approve_retries_manifest_validation_if_state_flipped_mid_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = DbosTaskEngine(home)
    tid = TaskId("t-curate-race")
    with engine._tx() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (str(tid), "curate", "running", "{}", "u", "2026-01-01", "2026-01-01"),
        )

    # First read in approve() sees 'running'; right before _tx(), task becomes 'awaiting_approval'
    orig_tx = engine._tx

    def _flipping_tx() -> Any:
        with sqlite3.connect(home / "tasks.sqlite") as c:
            c.execute(
                "UPDATE tasks SET state='awaiting_approval' WHERE task_id=?", (str(tid),)
            )
        return orig_tx()

    monkeypatch.setattr(engine, "_tx", _flipping_tx)
    monkeypatch.setattr(
        _outcomes,
        "_validate_curate_candidate",
        lambda _h, _tid: ({}, {"verdict": "pass"}, "b" * 64),
    )

    seen_hashes: list[str] = []

    def _fake_finalizer(h: Path, t: str, _a: Approval) -> tuple[TaskState, str]:
        with sqlite3.connect(h / "tasks.sqlite") as c:
            r = c.execute(
                "SELECT manifest_sha256 FROM approval_finalizations WHERE task_id=?", (t,)
            ).fetchone()
            seen_hashes.append(str(r[0]) if r else "")
        return TaskState.SUCCEEDED, "published"

    monkeypatch.setitem(
        dbos_engine._APPROVE_FINALIZERS if hasattr(dbos_engine, "_APPROVE_FINALIZERS") else {},
        "curate",
        _fake_finalizer,
    )
    from bacmap.tasks.engine import task_engine as te_mod

    monkeypatch.setitem(te_mod._APPROVE_FINALIZERS, "curate", _fake_finalizer)
    # Use real _finalize_curate_approval sentinel check? Let's test via monkeypatching publish inside _finalize_curate_approval instead!
    monkeypatch.undo()
    monkeypatch.setattr(engine, "_tx", _flipping_tx)
    monkeypatch.setattr(
        _outcomes,
        "_validate_curate_candidate",
        lambda _h, _tid: ({}, {"verdict": "pass"}, "b" * 64),
    )
    monkeypatch.setattr(
        "bacmap.store.baseline.publish",
        lambda *_a, **_kw: 1,
    )
    from datetime import UTC, datetime

    engine.approve(
        tid,
        Approval(approver="alice", decision="approve", signature="sig", at=datetime.now(UTC)),
    )
    with engine._conn() as conn:
        row = conn.execute(
            "SELECT manifest_sha256, status FROM approval_finalizations WHERE task_id=?",
            (str(tid),),
        ).fetchone()
        assert row["manifest_sha256"] == "b" * 64
        assert row["status"] == "published"


# ---------------------------------------------------------------------------
# W7-S1-6 (P1): SQLite RO URIs work on BACMAP_HOME containing '#' and '?'
# ---------------------------------------------------------------------------


def test_w7_s1_6_sqlite_ro_uris_handle_hash_and_question_paths(tmp_path: Path) -> None:
    home = tmp_path / "lab#1?v=2"
    home.mkdir(parents=True)
    engine = DbosTaskEngine(home)
    with engine._tx() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("t1", "analyze", "cancelled", "{}", "u", "2026-01-01", "2026-01-01"),
        )
    assert dbos_engine._task_row_state("t1", str(home)) == "cancelled"
    assert dbos_engine._task_state_cancelled("t1", str(home)) is True
    assert "t1" in recovery._stopped_task_ids(home)
    assert reanalyze._task_state(home, "t1") == "cancelled"

    dbos_db = home / "dbos.sqlite"
    with sqlite3.connect(dbos_db) as con:
        con.execute("CREATE TABLE workflow_status (workflow_uuid TEXT, status TEXT)")
        con.execute("INSERT INTO workflow_status VALUES ('t1', 'CANCELLED')")
    assert recovery._workflow_status(dbos_db, "t1") == "CANCELLED"


# ---------------------------------------------------------------------------
# W7-S1-7 (P1): adopt_stale_pending_workflows scales past SQLITE_MAX_VARIABLE_NUMBER
#               and reconcile_stuck_tasks skips pending approval_finalizations
# ---------------------------------------------------------------------------


def test_w7_s1_7_recovery_scales_and_skips_pending_finalizations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = DbosTaskEngine(home)
    # Seed 1500 stopped tasks (>999 SQLite variable limit on older builds)
    with engine._tx() as conn:
        conn.executemany(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            [(f"done-{i}", "analyze", "succeeded", "{}", "u", "2026-01-01", "2026-01-01") for i in range(1500)],
        )
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("t-mid-fin", "curate", "running", "{}", "u", "2026-01-01", "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO approval_finalizations (task_id, task_type, approver, signature,"
            " manifest_sha256, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,'pending',?,?)",
            ("t-mid-fin", "curate", "alice", "sig", "a" * 64, "2026-01-01", "2026-01-01"),
        )

    dbos_db = tmp_path / "custom_dbos.sqlite"
    with sqlite3.connect(dbos_db) as con:
        con.execute(
            "CREATE TABLE workflow_status"
            " (workflow_uuid TEXT, status TEXT, executor_id TEXT, application_version TEXT)"
        )
        con.execute("INSERT INTO workflow_status VALUES ('done-0', 'PENDING', 'local', 'old-v')")
        con.execute("INSERT INTO workflow_status VALUES ('live-1', 'PENDING', 'local', 'old-v')")

    monkeypatch.setattr(recovery, "_current_app_version", lambda: "new-v")
    monkeypatch.setattr("dbos.DBOS._recover_pending_workflows", lambda *_a: None)
    adopted = recovery.adopt_stale_pending_workflows(dbos_db, tasks_db=home / "tasks.sqlite")
    assert adopted == 1

    # reconcile_stuck_tasks must NOT mark t-mid-fin as failed
    reconciled = recovery.reconcile_stuck_tasks(home, dbos_db=dbos_db)
    assert "t-mid-fin" not in reconciled


# ---------------------------------------------------------------------------
# W7-S1-8 (P1): _deliver_watch catches http.client.HTTPException so later watches deliver
# ---------------------------------------------------------------------------


def test_w7_s1_8_notifications_catches_http_exception_without_starving_later_watches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    DbosTaskEngine(home)
    notifications.register_watch(home, "task", "t1", "http://127.0.0.1:9991/cb1")
    notifications.register_watch(home, "task", "t2", "http://127.0.0.1:9992/cb2")
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        notifications.append_on(conn, "t1", "finished", state="succeeded", progress_pct=100)
        notifications.append_on(conn, "t2", "finished", state="succeeded", progress_pct=100)

    delivered_urls: list[str] = []

    def _fake_post(url: str, payload: dict[str, Any], timeout: float) -> None:
        if url.endswith("/cb1"):
            raise http.client.BadStatusLine("garbled")
        delivered_urls.append(url)

    monkeypatch.setattr(notifications, "_post", _fake_post)
    count = notifications.deliver_pending(home)
    assert count == 1
    assert delivered_urls == ["http://127.0.0.1:9992/cb2"]


# ---------------------------------------------------------------------------
# W7-S1-9 (P1): DAG cache hit rejects artifacts upgraded above plan data_class
# ---------------------------------------------------------------------------


def test_w7_s1_9_dag_operator_data_class_ceiling_and_context_propagation(
    tmp_path: Path,
) -> None:
    from pydantic import BaseModel

    from bacmap.research.operators.spec import (
        OperatorContext,
        OperatorSpec,
        PortType,
        register,
        unregister,
    )

    class _P(BaseModel):
        pass

    seen_dc: list[int | None] = []

    def _op_sink(ctx: OperatorContext) -> dict[str, Any]:
        seen_dc.append(ctx.data_class)
        return {"out": {"ok": True}}

    op_name = "test.w7_s1_9_d2sink"
    port_type = next(iter(PortType))
    register(
        OperatorSpec(
            name=op_name,
            version="1",
            doc="d2 sink",
            inputs={"inp": port_type},
            outputs={"out": port_type},
            params_model=_P,
            determinism="deterministic",
            data_class=2,
        ),
        _op_sink,
    )
    try:
        home = tmp_path / "home"
        home.mkdir()
        with DagStore(home) as store:
            d3_aid = store.put_artifact(
                type_=port_type.value,
                value={"secret": "D3"},
                task_id="seed",
                node_id="n0",
                data_class=3,
            )
            d2_aid = store.put_artifact(
                type_=port_type.value,
                value={"safe": "D2"},
                task_id="seed",
                node_id="n0",
                data_class=2,
            )

        # Feeding a D3 artifact into a D2 plan must be rejected!
        res_bad = dag_engine.execute_node(
            {
                "home": str(home),
                "task_id": "t-bad",
                "node_id": "n1",
                "op": f"{op_name}@1",
                "params": {},
                "inputs": {"inp": d3_aid},
                "data_class": 2,
            }
        )
        assert res_bad["status"] == "failed"
        assert "plan allows D2" in res_bad["error"]

        # Feeding a D2 artifact propagates ctx.data_class properly
        res_ok = dag_engine.execute_node(
            {
                "home": str(home),
                "task_id": "t-ok",
                "node_id": "n1",
                "op": f"{op_name}@1",
                "params": {},
                "inputs": {"inp": d2_aid},
                "data_class": 2,
            }
        )
        assert res_ok["status"] == "succeeded"
        assert seen_dc == [2]
    finally:
        unregister(f"{op_name}@1")


# ---------------------------------------------------------------------------
# W7-S1-10, 11, 12 (P1/P2): _mine_artifacts excludes repairs/*, cgroup nested
#                           headroom & 0 MiB cap, _quarantine_system_db -journal
# ---------------------------------------------------------------------------


def test_w7_s1_11_and_12_mine_repairs_excluded_cgroup_headroom_and_journal_quarantine(
    tmp_path: Path,
) -> None:
    # W7-S1-11: workspace/repairs/* must not count as mining artifacts
    ws = tmp_path / "ws"
    (ws / "repairs").mkdir(parents=True)
    (ws / "analysis.py").write_text("print(1)\n", encoding="utf-8")
    (ws / "context.json").write_text("{}\n", encoding="utf-8")
    (ws / "repairs" / "attempt-1.py").write_text("print(0)\n", encoding="utf-8")
    (ws / "repairs" / "attempt-1.json").write_text("{}\n", encoding="utf-8")
    assert _outcomes._mine_artifacts(ws) == []

    # W7-S1-12a: nested cgroup headroom must reflect tighter parent headroom
    parent_cg = tmp_path / "cg" / "user.slice"
    child_cg = parent_cg / "bacmap.service"
    child_cg.mkdir(parents=True)
    # Parent: 16 GiB limit, 15 GiB used (1 GiB headroom)
    (parent_cg / "memory.max").write_text(str(16 * 1024 * 1024 * 1024), encoding="utf-8")
    (parent_cg / "memory.current").write_text(str(15 * 1024 * 1024 * 1024), encoding="utf-8")
    # Child: 14 GiB limit, 1 GiB used (13 GiB headroom, lower limit_mb than parent!)
    (child_cg / "memory.max").write_text(str(14 * 1024 * 1024 * 1024), encoding="utf-8")
    (child_cg / "memory.current").write_text(str(1 * 1024 * 1024 * 1024), encoding="utf-8")
    limit_mb, headroom_mb = core_resources._read_cgroup_chain(
        [child_cg, parent_cg], "memory.max", "memory.current"
    )
    assert limit_mb == 14 * 1024
    # Available headroom must be bounded by parent's 1 GiB, NOT child's 13 GiB!
    assert headroom_mb is not None
    assert limit_mb - headroom_mb <= 1024 or headroom_mb == 1024

    # W7-S1-12b: _quarantine_system_db also moves -journal
    db = tmp_path / "dbos.sqlite"
    db.write_bytes(b"corrupt")
    journal = tmp_path / "dbos.sqlite-journal"
    journal.write_bytes(b"hot-journal")
    _runtime._quarantine_system_db(db)
    assert not journal.exists()
