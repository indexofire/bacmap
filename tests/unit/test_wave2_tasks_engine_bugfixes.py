"""Wave 2 Batch 2B-3 确认缺陷复现与回归测试（tasks / engine / recovery / dag 8 项实测问题）。"""

from __future__ import annotations

import csv
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bacmap.research.dagstore import DagStore
from bacmap.store import runs as run_store
from bacmap.tasks.engine import _outcomes as outcomes_mod
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import recovery, task_engine
from bacmap.tasks.reanalyze import prepare_reanalysis
from bacmap.tasks.spec import Approval, TaskState, TaskType
from bacmap.tools.spec import TaskId
from bacmap.workflow.samples_registry import register_fastqs_dir


def _insert_task_row(
    engine: eng.DbosTaskEngine,
    task_id: str,
    task_type: TaskType,
    state: TaskState,
    params: dict[str, Any] | None = None,
) -> None:
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(engine.db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step)"
            " VALUES (?, ?, ?, ?, 'tester', ?, ?, ?, 'wait')",
            (
                task_id,
                task_type.value,
                state.value,
                json.dumps(params or {}),
                now,
                now,
                task_id,
            ),
        )


class TestWave2TasksEngineBugfixes:
    def test_status_does_not_revert_running_task_during_approval_finalization(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            tid = TaskId("curate-race-1")
            _insert_task_row(engine, str(tid), TaskType.CURATE, TaskState.AWAITING_APPROVAL)

            stale_handle = SimpleNamespace(
                get_status=lambda: "SUCCESS",
                get_result=lambda: {"status": "AWAITING_APPROVAL", "gate": {}},
            )
            monkeypatch.setattr(
                task_engine.DBOS, "retrieve_workflow", lambda _wid: stale_handle
            )

            def fake_finalizer(_h: Path, _tid: str, _app: Approval) -> tuple[TaskState, str]:
                # Polling status() while approval finalization is in-flight!
                engine.status(tid)
                return TaskState.SUCCEEDED, "published baseline v1"

            monkeypatch.setitem(outcomes_mod._APPROVE_FINALIZERS, "curate", fake_finalizer)
            approval = Approval(
                approver="admin",
                decision="approve",
                signature="sig-1",
                comment="ok",
                at=datetime.now(UTC),
            )
            engine.approve(tid, approval)

            with sqlite3.connect(engine.db) as conn:
                conn.row_factory = sqlite3.Row
                trow = conn.execute(
                    "SELECT state FROM tasks WHERE task_id = ?", (str(tid),)
                ).fetchone()
                frow = conn.execute(
                    "SELECT status FROM approval_finalizations WHERE task_id = ?", (str(tid),)
                ).fetchone()
            assert trow is not None and trow["state"] == "succeeded"
            assert frow is not None and frow["status"] == "published"
        finally:
            eng.shutdown_dbos()

    def test_reapproving_resumed_task_upserts_approval_finalization(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            tid = TaskId("mine-reapprove-1")
            _insert_task_row(engine, str(tid), TaskType.MINE, TaskState.AWAITING_APPROVAL)

            def failing_finalizer(_h: Path, _tid: str, _app: Approval) -> tuple[TaskState, str]:
                raise RuntimeError("transient publish failure")

            monkeypatch.setitem(outcomes_mod._APPROVE_FINALIZERS, "mine", failing_finalizer)
            approval = Approval(
                approver="admin",
                decision="approve",
                signature="sig-1",
                comment="attempt 1",
                at=datetime.now(UTC),
            )
            with pytest.raises(RuntimeError, match="transient"):
                engine.approve(tid, approval)

            # Simulate resumed task re-entering awaiting_approval
            with sqlite3.connect(engine.db) as conn:
                conn.execute(
                    "UPDATE tasks SET state = 'awaiting_approval' WHERE task_id = ?",
                    (str(tid),),
                )
            monkeypatch.setitem(
                outcomes_mod._APPROVE_FINALIZERS,
                "mine",
                lambda _h, _tid, _app: (TaskState.SUCCEEDED, "approved ok"),
            )
            engine.approve(tid, approval)

            with sqlite3.connect(engine.db) as conn:
                conn.row_factory = sqlite3.Row
                trow = conn.execute(
                    "SELECT state FROM tasks WHERE task_id = ?", (str(tid),)
                ).fetchone()
                frow = conn.execute(
                    "SELECT status FROM approval_finalizations WHERE task_id = ?", (str(tid),)
                ).fetchone()
            assert trow is not None and trow["state"] == "succeeded"
            assert frow is not None and frow["status"] == "published"
        finally:
            eng.shutdown_dbos()

    def test_dbos_step_decorator_is_on_step_record_not_validate_record_cas(self) -> None:
        assert hasattr(eng._step_record, "__wrapped__") is True
        assert hasattr(eng._validate_record_cas, "__wrapped__") is False

    def test_step_register_inputs_rejects_foreign_sample_before_mutating_samples_tsv(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        alice_fq = tmp_path / "alice_fq"
        alice_fq.mkdir(parents=True)
        (alice_fq / "S1_R1.fastq.gz").write_bytes(b"r1")
        (alice_fq / "S1_R2.fastq.gz").write_bytes(b"r2")
        reg_alice = register_fastqs_dir(home, alice_fq, "SEN", owner_user_id="alice")
        tsv = Path(reg_alice["samples_tsv"])

        bob_fa = tmp_path / "bob_fa"
        bob_fa.mkdir(parents=True)
        (bob_fa / "S1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")

        fn = getattr(eng._step_register_inputs, "__wrapped__", eng._step_register_inputs)
        with pytest.raises(ValueError, match="assigned to another user"):
            fn(
                {
                    "home": str(home),
                    "fasta_dir": str(bob_fa),
                    "species": "SEN",
                    "owner_user_id": "bob",
                }
            )

        with tsv.open(encoding="utf-8", newline="") as fh:
            rows = {r["sample"]: r for r in csv.DictReader(fh, delimiter="\t")}
        assert rows["S1"]["assembly"] == ""

    def test_prepare_reanalysis_resumed_reuses_existing_run_dir(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        wf_dir = home / "workflows" / "bacmap"
        (wf_dir / "config").mkdir(parents=True)
        (wf_dir / "config" / "config.yaml").write_text("threads: 2\n", encoding="utf-8")
        base_dir = home / "results" / "runs" / "base-task-1"
        (base_dir / "S1" / "assembly").mkdir(parents=True)
        (base_dir / "S1" / "assembly" / "S1.fasta").write_text(">c1\nACGT\n", encoding="utf-8")
        (base_dir / "S1" / "report").mkdir(parents=True)
        (base_dir / "S1" / "report" / "S1_summary.json").write_text("{}", encoding="utf-8")
        base_run = run_store.create_run(
            workflow="bacmap",
            workflow_dir=wf_dir,
            strain_ids=["S1"],
            db_path=home / "runs.sqlite",
            task_id="base-task-1",
        )
        with sqlite3.connect(home / "tasks.sqlite") as conn:
            conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, state TEXT NOT NULL)")
            conn.execute("INSERT INTO tasks VALUES ('base-task-1', 'succeeded')")

        first = prepare_reanalysis(
            home, ["S1"], ["mlst"], "re-task-1", base_run_id=base_run.run_id
        )
        second = prepare_reanalysis(
            home,
            ["S1"],
            ["mlst"],
            "re-task-1",
            base_run_id=base_run.run_id,
            resumed=True,
        )
        assert second["run_dir"] == first["run_dir"]
        assert second["base"]["run_id"] == base_run.run_id

        # Simulate crash mid-snapshot (no marker file) -> resumed=True cleanly re-snapshots
        (Path(first["run_dir"]) / ".bacmap_reanalyze_prepared.json").unlink()
        third = prepare_reanalysis(
            home,
            ["S1"],
            ["mlst"],
            "re-task-1",
            base_run_id=base_run.run_id,
            resumed=True,
        )
        assert third["run_dir"] == first["run_dir"]
        assert (Path(third["run_dir"]) / ".bacmap_reanalyze_prepared.json").is_file()

    def test_status_handles_cas_loss_and_deleted_workflow_without_crashing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            t1 = TaskId("cas-race-1")
            _insert_task_row(engine, str(t1), TaskType.CURATE, TaskState.RUNNING)

            def racing_get_status() -> str:
                engine.cancel(t1)
                return "SUCCESS"

            racing_handle = SimpleNamespace(
                get_status=racing_get_status,
                get_result=lambda: {"status": "AWAITING_APPROVAL"},
            )
            monkeypatch.setattr(
                task_engine.DBOS, "retrieve_workflow", lambda _wid: racing_handle
            )
            monkeypatch.setenv("BACMAP_DEBUG", "1")
            st1 = engine.status(t1)
            assert st1.state is TaskState.CANCELLED

            t2 = TaskId("deleted-wf-2")
            _insert_task_row(engine, str(t2), TaskType.ANALYZE, TaskState.RUNNING)

            def broken_get_status() -> str:
                raise RuntimeError("workflow deleted mid-resume")

            broken_handle = SimpleNamespace(
                get_status=broken_get_status,
                get_result=lambda: {},
            )
            monkeypatch.setattr(
                task_engine.DBOS, "retrieve_workflow", lambda _wid: broken_handle
            )
            st2 = engine.status(t2)
            assert st2.state is TaskState.RUNNING
        finally:
            eng.shutdown_dbos()

    def test_adopt_stale_pending_workflows_handles_tasks_db_file_and_terminal_states(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        tasks_db = home / "tasks.sqlite"
        with sqlite3.connect(tasks_db) as conn:
            conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, state TEXT NOT NULL)")
            conn.execute("INSERT INTO tasks VALUES ('T1', 'cancelled')")
            conn.execute("INSERT INTO tasks VALUES ('T2', 'succeeded')")
            conn.execute("INSERT INTO tasks VALUES ('T3', 'awaiting_approval')")

        other = tmp_path / "other"
        other.mkdir()
        dbos_db = other / "dbos.sqlite"
        with sqlite3.connect(dbos_db) as conn:
            conn.execute(
                "CREATE TABLE workflow_status ("
                "workflow_uuid TEXT PRIMARY KEY, status TEXT, executor_id TEXT, "
                "application_version TEXT)"
            )
            for wid in ("T1", "T2", "T3"):
                conn.execute(
                    "INSERT INTO workflow_status VALUES (?, 'PENDING', 'local', 'old-ver')",
                    (wid,),
                )

        monkeypatch.setattr(recovery, "_current_app_version", lambda: "new-ver")
        adopted = recovery.adopt_stale_pending_workflows(dbos_db, tasks_db=tasks_db)
        assert adopted == 0

    def test_dag_store_gc_preserves_artifacts_of_running_nodes(
        self, tmp_path: Path
    ) -> None:
        with DagStore(tmp_path) as store:
            store.ensure_run("task_a", "hash-a", 2)
            store.mark_running("task_a", "n1", "op@1.0")
            art_id = store.put_artifact(
                type_="Table",
                value={"x": 1},
                task_id="task_a",
                node_id="n1",
            )
            store.gc(keep_days=0, dry_run=False)
            assert store.artifact_metadata(art_id) is not None
            assert store.load_artifact(art_id)["value"] == {"x": 1}
