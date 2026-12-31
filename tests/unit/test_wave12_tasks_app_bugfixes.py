"""Wave 12 regression tests (S08, S09)."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dbos import DBOS
from pydantic import BaseModel, ValidationError

from bacmap.agent.sandbox import SandboxResult
from bacmap.interfaces.web.hotspot_watch import HotspotWatcher
from bacmap.research.dag import DagExecution, DagNode, ResearchDag
from bacmap.research.dagstore import DagStore
from bacmap.research.hotspots import HotspotService
from bacmap.research.operators.spec import (
    OperatorContext,
    PortType,
    SandboxRequest,
    operator,
    unregister,
)
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.isolates import IsolateService
from bacmap.store.migrations import migrate
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.tasks import notifications, notifier, progress
from bacmap.tasks.engine import _outcomes, _runtime, dag_engine, dag_runner
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine as te
from bacmap.tasks.events import EventLog
from bacmap.tasks.params import (
    AnalyzeParams,
    FastpToolParams,
    FlyeToolParams,
    MineParams,
    ReanalyzeParams,
    ResearchParams,
    ShovillToolParams,
    parse_engine_params,
)
from bacmap.tasks.records import parse_record
from bacmap.tasks.spec import (
    TASKS_MIGRATIONS,
    Approval,
    TaskId,
    TaskState,
    TaskType,
)

# ==========================================================================
# Slice S08
# ==========================================================================

def _s08_pid_alive(pid: int) -> bool:
    """True only when *pid* is an active (non-zombie) process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8")
    except OSError:
        return False
    rparen = raw.rfind(")")
    if rparen == -1:
        return True
    fields = raw[rparen + 2 :].split()
    return bool(fields) and fields[0] not in {"Z", "X", "x"}


def _s08_bare_engine(home: Path) -> te.DbosTaskEngine:
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    engine = te.DbosTaskEngine.__new__(te.DbosTaskEngine)
    engine.home = home
    engine.db = db
    engine.events = EventLog(db)
    return engine


def _s08_insert_task(
    db: Path,
    task_id: str,
    *,
    task_type: str = "analyze",
    state: str = "running",
    params: dict[str, Any] | None = None,
    submitted_by: str = "alice",
    workflow_id: str | None = None,
) -> None:
    now = datetime.now(UTC).isoformat()
    wf_val = task_id if workflow_id is None else workflow_id
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step, finished_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                task_type,
                state,
                json.dumps(params or {}),
                submitted_by,
                now,
                now,
                wf_val,
                task_type,
                "",
            ),
        )


# ---------------------------------------------------------------------------
# W12-S08-1: Failed DBOS.launch() must destroy partial singleton so retry works
# ---------------------------------------------------------------------------


def test_w12_s08_1_failed_init_dbos_cleans_singleton_and_allows_recovery(
    tmp_path: Path,
) -> None:
    _runtime.shutdown_dbos()
    bad_db = tmp_path / "missing_dir" / "dbos.sqlite"
    good_db = tmp_path / "good" / "dbos.sqlite"
    good_db.parent.mkdir(parents=True, exist_ok=True)

    try:
        with pytest.raises(Exception):
            _runtime.init_dbos(bad_db)
        assert _runtime._dbos_ready is False

        # Retry with a valid path must cleanly launch a new DBOS instance rather than
        # silently returning on a poisoned singleton.
        _runtime.init_dbos(good_db)
        assert _runtime._dbos_ready is True
        assert good_db.is_file()
        assert DBOS.list_workflows() == []
    finally:
        _runtime.shutdown_dbos()
        with contextlib.suppress(Exception):
            DBOS.destroy()


def test_w12_s08_1_shutdown_dbos_resets_ready_flag_even_if_destroy_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_runtime, "_dbos_ready", True)

    def _boom() -> None:
        raise RuntimeError("destroy boom")

    monkeypatch.setattr(_runtime.DBOS, "destroy", staticmethod(_boom))
    with pytest.raises(RuntimeError, match="destroy boom"):
        _runtime.shutdown_dbos()
    assert _runtime._dbos_ready is False


# ---------------------------------------------------------------------------
# W12-S08-2: Stale workflow_id TOCTOU in cancel()/pause() and submit() race
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op_name", ["pause", "cancel"])
def test_w12_s08_2_cancel_and_pause_use_fresh_workflow_id_after_concurrent_bind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op_name: str
) -> None:
    engine = _s08_bare_engine(tmp_path)
    tid = TaskId(("a" if op_name == "pause" else "b") * 32)
    _s08_insert_task(engine.db, str(tid), state="running", workflow_id="")

    cancelled_wfs: list[str] = []
    orig_transition = engine._transition

    def _interleave_bind(*args: Any, **kwargs: Any) -> bool:
        with sqlite3.connect(engine.db) as conn:
            conn.execute(
                "UPDATE tasks SET workflow_id = ? WHERE task_id = ? AND state = 'running'",
                (str(tid), str(tid)),
            )
        return orig_transition(*args, **kwargs)

    monkeypatch.setattr(
        te.DBOS, "cancel_workflow", staticmethod(lambda wid: cancelled_wfs.append(str(wid)))
    )
    monkeypatch.setattr(engine, "_transition", _interleave_bind)
    monkeypatch.setattr(te, "_kill_task_pipeline_processes", lambda _tid: 0)

    getattr(engine, op_name)(tid)
    assert cancelled_wfs == [str(tid)]


def test_w12_s08_2_cancel_does_not_cancel_workflow_if_immediately_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _s08_bare_engine(tmp_path)
    tid = TaskId("e" * 32)
    _s08_insert_task(engine.db, str(tid), state="running", workflow_id=str(tid))

    cancelled_wfs: list[str] = []
    killed: list[str] = []
    orig_transition = engine._transition

    def _transition_then_resume(*args: Any, **kwargs: Any) -> bool:
        changed = orig_transition(*args, **kwargs)
        with sqlite3.connect(engine.db) as conn:
            conn.execute(
                "UPDATE tasks SET state = 'running', workflow_id = ? WHERE task_id = ?",
                (str(tid), str(tid)),
            )
        return changed

    monkeypatch.setattr(
        te.DBOS, "cancel_workflow", staticmethod(lambda wid: cancelled_wfs.append(str(wid)))
    )
    monkeypatch.setattr(te, "_kill_task_pipeline_processes", lambda t: killed.append(t) or 0)
    monkeypatch.setattr(engine, "_transition", _transition_then_resume)

    engine.cancel(tid)
    assert cancelled_wfs == []
    assert killed == []


def test_w12_s08_2_submit_skips_or_cancels_workflow_on_concurrent_cancel_or_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _s08_bare_engine(tmp_path)

    # Case A: concurrent cancel lands between INSERT commit and DBOS.start_workflow -> skip start
    tid_pre = TaskId("c" * 32)
    started_pre: list[str] = []
    orig_tx = engine._tx

    @contextlib.contextmanager
    def _cancel_after_insert() -> Iterator[sqlite3.Connection]:
        with orig_tx() as conn:
            yield conn
        with sqlite3.connect(engine.db) as c2:
            c2.execute(
                "UPDATE tasks SET state = 'cancelled' WHERE task_id = ? AND state = 'running'",
                (str(tid_pre),),
            )

    monkeypatch.setattr(engine, "_tx", _cancel_after_insert)
    monkeypatch.setattr(
        te.DBOS,
        "start_workflow",
        staticmethod(lambda _wf, p: started_pre.append(str(p["task_id"]))),
    )
    engine.submit(TaskType.CURATE, {}, "alice", task_id=tid_pre)
    assert started_pre == []

    # Case B: concurrent pause lands during DBOS.start_workflow -> cancel_workflow called
    monkeypatch.setattr(engine, "_tx", orig_tx)
    tid_mid = TaskId("d" * 32)
    cancelled_mid: list[str] = []

    def _start_with_mid_pause(_wf: Any, p: dict[str, Any]) -> None:
        with sqlite3.connect(engine.db) as c2:
            c2.execute(
                "UPDATE tasks SET state = 'paused', message = 'paused by user' WHERE task_id = ?",
                (str(p["task_id"]),),
            )

    monkeypatch.setattr(te.DBOS, "start_workflow", staticmethod(_start_with_mid_pause))
    monkeypatch.setattr(
        te.DBOS, "cancel_workflow", staticmethod(lambda wid: cancelled_mid.append(str(wid)))
    )
    engine.submit(TaskType.CURATE, {}, "alice", task_id=tid_mid)
    assert cancelled_mid == [str(tid_mid)]


# ---------------------------------------------------------------------------
# W12-S08-3: CWD-matched task processes promote pgid, walk descendants & keep TERM grace
# ---------------------------------------------------------------------------


def test_w12_s08_3_plan_task_kill_extra_pids_promotes_pgid_and_walks_descendants() -> None:
    ps_out = "\n".join(
        [
            "  100     1   100 python bacmap-web",
            "  200   100   200 python analysis.py",
            "  201   200   200 python child_in_tmp.py",
            "  300   201   300 python nested_session_child.py",
            "  400   100   100 python legacy_same_pgid.py",
            "  401   400   100 python legacy_same_pgid_child.py",
            "  500     1   500 python unrelated.py",
        ]
    )
    kill_pgids, kill_pids = te._plan_task_kill(
        ps_out, "task-123", own_pid=100, own_pgid=100, extra_pids={200, 400}
    )
    assert kill_pgids == {200, 300}
    assert kill_pids == {400, 401}
    assert 100 not in kill_pgids
    assert 200 not in kill_pids
    assert 500 not in kill_pgids and 500 not in kill_pids


def test_w12_s08_3_kill_terminates_cwd_parent_and_chdir_child_and_preserves_sigterm_grace(
    tmp_path: Path,
) -> None:
    # 1) Unsandboxed parent (cwd=workspaces/<tid>, no marker in argv) spawns child in /tmp
    task_orphan = "f" * 32
    ws = tmp_path / "workspaces" / task_orphan
    ws.mkdir(parents=True)
    child_pid_file = tmp_path / "child.pid"
    (ws / "analysis.py").write_text(
        "import pathlib, subprocess, sys, time\n"
        f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], cwd='/tmp')\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    parent = subprocess.Popen(
        [sys.executable, "analysis.py"],
        cwd=ws,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while not child_pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child_pid_file.is_file(), "child did not start"
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert _s08_pid_alive(child_pid), "child should be alive before cancel"

        kill_pgids, kill_pids = te._task_process_targets(task_orphan)
        assert os.getpgid(parent.pid) in kill_pgids
        assert parent.pid not in kill_pids

        te._kill_task_pipeline_processes(task_orphan)
        parent.wait(timeout=5.0)
        gone = False
        for _ in range(40):
            if not _s08_pid_alive(child_pid):
                gone = True
                break
            time.sleep(0.05)
        assert gone, f"orphaned child {child_pid} survived cancel"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=2)
        if child_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)

    # 2) Dual-matched process (marker in argv AND cwd) must receive SIGTERM grace, not instant KILL
    task_grace = "9" * 32
    run_dir = tmp_path / "runs" / task_grace
    run_dir.mkdir(parents=True)
    term_marker = tmp_path / "term_done.txt"
    ready_marker = tmp_path / "ready.txt"
    worker = run_dir / "worker.py"
    worker.write_text(
        "import pathlib, signal, sys, time\n"
        "def on_term(_s, _f):\n"
        f"    pathlib.Path({str(term_marker)!r}).write_text('ok', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        f"pathlib.Path({str(ready_marker)!r}).write_text('ready', encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, str(worker)],
        cwd=run_dir,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready_marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_marker.is_file()

        kill_pgids2, kill_pids2 = te._task_process_targets(task_grace)
        assert os.getpgid(proc.pid) in kill_pgids2
        assert proc.pid not in kill_pids2

        te._kill_task_pipeline_processes(task_grace)
        rc = proc.wait(timeout=5.0)
        assert rc == 0
        assert term_marker.is_file()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)


# ---------------------------------------------------------------------------
# W12-S08-4: Specimen/isolate records resolve to sequenced strain_ids for HotspotWatcher
# ---------------------------------------------------------------------------


def test_w12_s08_4_record_workflow_resolves_specimen_and_isolate_affected_strains(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    data_db = home / "data" / "bacmap.sqlite"
    with SpecimenService(data_db) as sp:
        sp.ensure("SPEC-1")
    with IsolateService(data_db) as iso:
        iso.ensure("ISO-1", specimen_id="SPEC-1")
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="LIB-1",
            organism="Salmonella enterica",
            species="SEN",
            isolate_id="ISO-1",
            specimen_id="SPEC-1",
            amr_genes=[{"gene": "blaCTX-M-15", "database": "card"}],
            n_card=1,
        )

    svc = HotspotService(home)
    hs_spec = svc.create_hotspot("Specimen CTX resistant", actor="admin")
    svc.create_queryer(
        hs_spec.hotspot_id,
        "q_spec",
        {
            "all": [
                {"field": "lab_test_name", "op": "eq", "value": "AST_CTX"},
                {"field": "lab_result", "op": "eq", "value": "R"},
            ]
        },
        actor="admin",
    )
    hs_iso = svc.create_hotspot("Isolate MEM resistant", actor="admin")
    svc.create_queryer(
        hs_iso.hotspot_id,
        "q_iso",
        {
            "all": [
                {"field": "lab_test_name", "op": "eq", "value": "AST_MEM"},
                {"field": "lab_result", "op": "eq", "value": "R"},
            ]
        },
        actor="admin",
    )

    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    wf_fn = getattr(eng.record_workflow, "__wrapped__", eng.record_workflow)

    # 1) Specimen-level lab_result create -> resolves to LIB-1 & incremental hotspot matches
    tid1 = "1" * 32
    p1 = {
        "home": str(home),
        "task_id": tid1,
        "submitted_by": "alice",
        "kind": "lab_result",
        "strain_id": "SPEC-1",
        "subject_type": "specimen",
        "subject_id": "SPEC-1",
        "category": "AST",
        "test_name": "AST_CTX",
        "result": "R",
    }
    _s08_insert_task(db, tid1, task_type="record", params=p1)
    out1 = wf_fn(p1)
    assert out1["affected_strain_ids"] == ["LIB-1"]

    # 2) Isolate-level lab_result create -> includes LIB-1 & incremental hotspot matches
    tid2 = "2" * 32
    p2 = {
        "home": str(home),
        "task_id": tid2,
        "submitted_by": "alice",
        "kind": "lab_result",
        "strain_id": "ISO-1",
        "subject_type": "isolate",
        "subject_id": "ISO-1",
        "category": "AST",
        "test_name": "AST_MEM",
        "result": "R",
    }
    _s08_insert_task(db, tid2, task_type="record", params=p2)
    out2 = wf_fn(p2)
    assert "LIB-1" in out2["affected_strain_ids"]

    watcher = HotspotWatcher(home)
    cursor = watcher.scan_once(0)
    assert [m["subject_id"] for m in svc.list_matches(hs_spec.hotspot_id)["items"]] == ["LIB-1"]
    assert [m["subject_id"] for m in svc.list_matches(hs_iso.hotspot_id)["items"]] == ["LIB-1"]

    # 3) Specimen-level lab_result update to 'S' -> removes match incrementally
    lab_id = out1["lab_result_id"]
    tid3 = "3" * 32
    p3 = {
        "home": str(home),
        "task_id": tid3,
        "submitted_by": "alice",
        "kind": "lab_result_update",
        "result_id": lab_id,
        "result": "S",
    }
    _s08_insert_task(db, tid3, task_type="record", params=p3)
    out3 = wf_fn(p3)
    assert out3["affected_strain_ids"] == ["LIB-1"]
    cursor = watcher.scan_once(cursor)
    assert svc.list_matches(hs_spec.hotspot_id)["items"] == []

    # 4) Specimen-level lab_result delete -> resolves LIB-1
    tid4 = "4" * 32
    p4 = {
        "home": str(home),
        "task_id": tid4,
        "submitted_by": "alice",
        "kind": "lab_result_delete",
        "result_id": lab_id,
    }
    _s08_insert_task(db, tid4, task_type="record", params=p4)
    out4 = wf_fn(p4)
    assert out4["affected_strain_ids"] == ["LIB-1"]

    # 5) Isolate-level metadata record -> includes LIB-1
    tid5 = "5" * 32
    p5 = {
        "home": str(home),
        "task_id": tid5,
        "submitted_by": "alice",
        "kind": "metadata",
        "strain_id": "ISO-1",
        "fields": {"province": "Zhejiang"},
    }
    _s08_insert_task(db, tid5, task_type="record", params=p5)
    out5 = wf_fn(p5)
    assert "LIB-1" in out5["affected_strain_ids"]

    # 6) Chunked >500 specimen lookup works without SQLite variable limit failure
    many_specimens = {f"SP-{i}" for i in range(600)} | {"SPEC-1"}
    resolved = eng._resolve_affected_strains(home, specimens=many_specimens)
    assert resolved == ["LIB-1"]


# ---------------------------------------------------------------------------
# W12-S08-5: Stale workspace files from failed mine attempts must not leak into manifest
# ---------------------------------------------------------------------------


def test_w12_s08_5_mine_repair_cleans_stale_workspace_artifacts_preserving_repairs_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    tid = "7" * 32
    _s08_insert_task(db, tid, task_type="mine", state="running")

    # External file/dir that a stale symlink in workspace points to: must NOT be deleted!
    outside_file = tmp_path / "outside_precious.txt"
    outside_file.write_text("keep me", encoding="utf-8")

    calls = 0

    def _fake_sandbox(spec: Any) -> SandboxResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            (spec.workspace / "corrupt_partial.csv").write_text("bad,half\n", encoding="utf-8")
            stale_dir = spec.workspace / "stale_subdir"
            stale_dir.mkdir()
            (stale_dir / "junk.txt").write_text("junk", encoding="utf-8")
            (spec.workspace / "escape_link").symlink_to(outside_file)
            return SandboxResult(
                returncode=1, stdout="", stderr="ZeroDivisionError", backend="fake"
            )
        # Repaired run only writes clean_result.csv
        (spec.workspace / "clean_result.csv").write_text("gene,count\nblaKPC,5\n", encoding="utf-8")
        return SandboxResult(returncode=0, stdout="", stderr="", backend="fake")

    def _fake_repair(
        params: dict[str, Any], _result: dict[str, Any], attempt: int
    ) -> dict[str, Any]:
        ws = Path(params["home"]) / "workspaces" / str(params["task_id"])
        repairs = ws / "repairs"
        repairs.mkdir(parents=True, exist_ok=True)
        (repairs / f"attempt-{attempt}.py").write_text("print('fixed')\n", encoding="utf-8")
        return {"ok": True, "script": "print('fixed')\n", "diagnosis": "fixed division"}

    monkeypatch.setattr(eng, "_run_sandbox", _fake_sandbox)
    monkeypatch.setattr(eng, "_sandbox_backend_name", lambda: "direct")
    monkeypatch.setattr(eng, "_step_mine_repair", _fake_repair)
    monkeypatch.setattr(eng, "_step_gate_audit", lambda *_a, **_kw: None)

    wf_fn = getattr(eng.mine_workflow, "__wrapped__", eng.mine_workflow)
    out = wf_fn(
        {
            "home": str(home),
            "task_id": tid,
            "submitted_by": "alice",
            "script": "1/0\n",
            "max_repairs": 2,
        }
    )

    assert out["status"] == "AWAITING_APPROVAL"
    assert [a["name"] for a in out["artifacts"]] == ["clean_result.csv"]
    ws = home / "workspaces" / tid
    assert not (ws / "corrupt_partial.csv").exists()
    assert not (ws / "stale_subdir").exists()
    assert not (ws / "escape_link").exists()
    assert outside_file.read_text(encoding="utf-8") == "keep me"
    assert (ws / "repairs" / "attempt-1.py").is_file()

    state, msg = _outcomes._finalize_mine_approval(
        home,
        tid,
        Approval(approver="dr.lee", decision="approve", signature="sig", at=datetime.now(UTC)),
    )
    assert state is TaskState.SUCCEEDED
    assert "approved by dr.lee" in msg

# ==========================================================================
# Slice S09
# ==========================================================================

def _s09_init_tasks_db(home: Path) -> Path:
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    return db


def _s09_insert_task(
    db: Path,
    task_id: str,
    *,
    task_type: str = "analyze",
    state: str = "running",
    current_step: str = "pipeline",
    submitted_by: str = "alice",
    created_at: str | None = None,
    updated_at: str | None = None,
    finished_at: str = "",
) -> None:
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, current_step, finished_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                task_type,
                state,
                "{}",
                submitted_by,
                created_at or now,
                updated_at or now,
                current_step,
                finished_at,
            ),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# W12-S09-1: notifications.py delivery drain, backoff probe, N+1, plans scan
# ---------------------------------------------------------------------------


def test_w12_s09_1_deliver_task_drains_past_50_and_probes_after_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _s09_init_tasks_db(tmp_path)
    tid = "a" * 32
    for idx in range(60):
        notifications.append(tmp_path, tid, "step", state="running", step=f"s{idx}")
    notifications.append(
        tmp_path, tid, "finished", state="succeeded", progress_pct=100
    )
    wid = notifications.register_watch(tmp_path, "task", tid, "http://127.0.0.1:9/cb")

    # Simulate permanent backoff lockout (>= 8 consecutive failures) during long job
    for _ in range(notifications._WATCH_MAX_CONSECUTIVE_FAILURES):
        notifications._record_watch_failure(tmp_path, wid)

    # deliver_pending still respects backoff
    pending_hits: list[dict[str, Any]] = []
    monkeypatch.setattr(
        notifications, "_post", lambda _u, payload, _t: pending_hits.append(payload)
    )
    assert notifications.deliver_pending(tmp_path) == 0
    assert pending_hits == []

    # deliver_task probes once, resets backoff on success, and drains ALL 61 rows
    delivered: list[dict[str, Any]] = []
    monkeypatch.setattr(
        notifications, "_post", lambda _u, payload, _t: delivered.append(payload)
    )
    count = notifications.deliver_task(tmp_path, tid)
    assert count == 61
    assert len(delivered) == 61
    assert delivered[-1]["kind"] == "finished"
    assert delivered[-1]["state"] == "succeeded"
    assert notifications.deliver_task(tmp_path, tid) == 0


def test_w12_s09_1_list_after_memoizes_owner_and_deliver_task_skips_plans_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _s09_init_tasks_db(tmp_path)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db) as conn:
        for p_idx in range(100):
            pid = f"{p_idx:016x}"
            tid = f"{p_idx:032x}"
            conn.execute(
                "INSERT INTO plans (plan_id, version, state, tasks_json, canonical_json,"
                " plan_hash, rationale, created_by, created_at, updated_at, task_ids_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (pid, 1, "submitted", "[]", "{}", "h", "", "alice", now, now, json.dumps([tid])),
            )
        for t_idx in range(5):
            tid = f"{t_idx:032x}"
            pid = f"{t_idx:016x}"
            conn.execute(
                "INSERT INTO tasks"
                " (task_id, task_type, state, submitted_by, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?)",
                (tid, "analyze", "succeeded", f"alice via plan {pid}@v1", now, now),
            )
            for n_idx in range(60):
                conn.execute(
                    "INSERT INTO task_notifications"
                    " (task_id, kind, state, step, created_at, payload_json)"
                    " VALUES (?,?,?,?,?,?)",
                    (tid, "step", "running", f"s{n_idx}", now, "{}"),
                )
        conn.commit()

    sql_log: list[str] = []
    orig_connect_sqlite = notifications.connect_sqlite

    def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = orig_connect_sqlite(*args, **kwargs)
        conn.set_trace_callback(sql_log.append)
        return conn

    monkeypatch.setattr(notifications, "connect_sqlite", _traced_connect)
    items = notifications.list_after(tmp_path, limit=300, owner_actor="alice")
    assert len(items) == 300
    task_lookups = sum(1 for q in sql_log if "FROM tasks" in q)
    plan_lookups = sum(1 for q in sql_log if "FROM plans" in q)
    assert task_lookups == 5
    assert plan_lookups == 5

    # With zero plan watches, deliver_task must not scan the plans table at all
    sql_log.clear()
    assert notifications.deliver_task(tmp_path, f"{0:032x}") == 0
    assert not any("FROM plans" in q for q in sql_log)


# ---------------------------------------------------------------------------
# W12-S09-2: notifier.py lifecycle/lock & progress.py non-running/finished_at
# ---------------------------------------------------------------------------


def test_w12_s09_2_notifier_stop_joins_preventing_duplicate_threads_and_sanitizes_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _s09_init_tasks_db(tmp_path)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("BACMAP_TASK_PROGRESS_INTERVAL_S", "inf")

    entered = threading.Event()
    release = threading.Event()
    concurrent = 0
    max_concurrent = 0
    guard = threading.Lock()

    def _slow_deliver(_home: Path, *, timeout: float = 3.0) -> int:
        nonlocal concurrent, max_concurrent
        with guard:
            concurrent += 1
            max_concurrent = max(max_concurrent, concurrent)
        entered.set()
        release.wait(timeout=3.0)
        with guard:
            concurrent -= 1
        return 0

    monkeypatch.setattr(notifications, "deliver_pending", _slow_deliver)
    t1 = notifier.start(tmp_path)
    assert t1 is not None
    assert t1.progress_interval == 600.0
    assert entered.wait(timeout=2.0)

    def _release_soon() -> None:
        release.set()

    releaser = threading.Timer(0.05, _release_soon)
    releaser.start()
    try:
        t1.stop(join_timeout=3.0)
        assert not t1.is_alive()
        t2 = notifier.start(tmp_path, progress_interval=float("nan"))
        assert t2 is not None and t2 is not t1
        assert t2.progress_interval == 600.0
    finally:
        release.set()
        releaser.cancel()
        notifier.stop_all(join_timeout=3.0)
    assert max_concurrent == 1


def test_w12_s09_2_notifier_noop_tick_skips_write_locks_and_progress_uses_finished_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _s09_init_tasks_db(tmp_path)
    t0 = datetime.now(UTC) - timedelta(hours=2)
    t_finished = t0 + timedelta(seconds=100)
    t_touched = t0 + timedelta(seconds=3600)
    _s09_insert_task(
        db,
        "done1",
        state="succeeded",
        current_step="report",
        created_at=t0.isoformat(),
        updated_at=t_touched.isoformat(),
        finished_at=t_finished.isoformat(),
    )
    _s09_insert_task(
        db,
        "run1",
        state="running",
        current_step="pipeline",
        created_at=(datetime.now(UTC) - timedelta(seconds=50)).isoformat(),
    )
    for idx in range(6):
        _s09_insert_task(
            db,
            f"wait{idx}",
            state="awaiting_approval",
            current_step="pipeline",
        )
    _s09_insert_task(db, "pause1", state="paused", current_step="pipeline")

    # 1) progress.compute does 0 SQL queries for awaiting_approval and paused
    sql_log: list[str] = []
    with connect_sqlite(db, read_only=True) as ro_conn:
        wait_row = ro_conn.execute(
            "SELECT * FROM tasks WHERE task_id = 'wait0'"
        ).fetchone()
        pause_row = ro_conn.execute(
            "SELECT * FROM tasks WHERE task_id = 'pause1'"
        ).fetchone()
        run_row = ro_conn.execute(
            "SELECT * FROM tasks WHERE task_id = 'run1'"
        ).fetchone()
        ro_conn.set_trace_callback(sql_log.append)
        w_prog = progress.compute(ro_conn, wait_row)
        p_prog = progress.compute(ro_conn, pause_row)
        assert w_prog["progress_pct"] == 90
        assert p_prog["eta_seconds"] is None
        assert sql_log == []

        # 2) running ETA uses finished_at (100s) instead of bumped updated_at (3600s)
        r_prog = progress.compute(ro_conn, run_row)
        assert r_prog["estimated"] is True
        eta = r_prog["eta_seconds"]
        assert isinstance(eta, int) and 0 <= eta <= 60

    # 3) notifier._progress_tick acquires 0 BEGIN IMMEDIATE on unchanged tasks
    worker = notifier.TaskNotifier(tmp_path, progress_interval=60.0)
    worker._progress_tick()

    tick_sql: list[str] = []
    orig_connect = notifier.connect_sqlite

    def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        c = orig_connect(*args, **kwargs)
        c.set_trace_callback(tick_sql.append)
        return c

    monkeypatch.setattr(notifier, "connect_sqlite", _traced_connect)
    worker._progress_tick()
    assert not any("BEGIN IMMEDIATE" in q.upper() for q in tick_sql)
    # Only 1 median query for the single running task_type (not 1 per awaiting task)
    assert sum(1 for q in tick_sql if "state = 'succeeded'" in q) == 1


# ---------------------------------------------------------------------------
# W12-S09-3: dag_engine.py parallel cancel/failure & LRU empty last_hit_at
# ---------------------------------------------------------------------------


class _S09DagParams(BaseModel):
    tag: str = ""


def test_w12_s09_3_parallel_wave_skips_queued_nodes_on_cancel_and_preserves_cancelled_state(
    tmp_path: Path,
) -> None:
    op_par = "test.w12_s09_par_cancel"
    op_par_ref = f"{op_par}@1.0"
    op_fail = "test.w12_s09_cancel_fail"
    op_fail_ref = f"{op_fail}@1.0"

    started: list[str] = []
    guard = threading.Lock()
    four_started = threading.Event()
    cancelled = threading.Event()

    @operator(
        name=op_par,
        version="1.0",
        doc="s09 parallel cancel test",
        inputs={},
        outputs={"out": PortType.TABLE},
        params=_S09DagParams,
        data_class=2,
        determinism="nondeterministic",
    )
    def _par_fn(ctx: OperatorContext) -> dict[str, Any]:
        with guard:
            started.append(ctx.node_id)
            if len(started) == 4:
                four_started.set()
        if ctx.node_id in {"n1", "n2", "n3", "n4"}:
            cancelled.wait(timeout=3.0)
        return {"out": {"node": ctx.node_id}}

    @operator(
        name=op_fail,
        version="1.0",
        doc="s09 cancel during failing node",
        inputs={},
        outputs={"out": PortType.TABLE},
        params=_S09DagParams,
        data_class=2,
        determinism="nondeterministic",
    )
    def _fail_fn(ctx: OperatorContext) -> dict[str, Any]:
        with sqlite3.connect(ctx.home / "tasks.sqlite") as conn:
            conn.execute(
                "UPDATE tasks SET state = 'cancelled' WHERE task_id = ?",
                (ctx.task_id,),
            )
            conn.commit()
        raise RuntimeError("interrupted by cancellation")

    try:
        # 1) Queued nodes n5/n6 must NOT run once task is cancelled while n1..n4 execute
        home1 = tmp_path / "h1"
        tid1 = "1" * 32
        db1 = _s09_init_tasks_db(home1)
        _s09_insert_task(db1, tid1, task_type="research", state="running")
        dag1 = ResearchDag(
            nodes=[
                DagNode(id=f"n{i}", op=op_par_ref, params={"tag": f"n{i}"})
                for i in range(1, 7)
            ],
            execution=DagExecution(mode="parallel"),
            data_class=2,
        )

        def _do_cancel() -> None:
            assert four_started.wait(timeout=3.0)
            with sqlite3.connect(db1) as conn:
                conn.execute("UPDATE tasks SET state = 'cancelled' WHERE task_id = ?", (tid1,))
                conn.commit()
            cancelled.set()

        th = threading.Thread(target=_do_cancel)
        th.start()
        res1 = dag_engine.run_dag(
            {"home": str(home1), "task_id": tid1, "dag": dag1.model_dump(mode="json")}
        )
        th.join(timeout=3.0)
        assert res1["status"] == "CANCELLED"
        assert [n for n in started if n in {"n5", "n6"}] == []

        # 2) Both linear and parallel report CANCELLED (not FAILED) when cancelled node fails
        for mode in ("linear", "parallel"):
            h = tmp_path / f"h_{mode}"
            tid = "2" * 32
            db = _s09_init_tasks_db(h)
            _s09_insert_task(db, tid, task_type="research", state="running")
            dag = ResearchDag(
                nodes=[DagNode(id="n1", op=op_fail_ref, params={})],
                execution=DagExecution(mode=mode),
                data_class=2,
            )
            out = dag_engine.run_dag(
                {"home": str(h), "task_id": tid, "dag": dag.model_dump(mode="json")}
            )
            assert out["status"] == "CANCELLED"
            with DagStore(h) as store:
                run = store.get_run(tid)
                assert run is not None and run["state"] == "cancelled"
    finally:
        unregister(op_par_ref)
        unregister(op_fail_ref)


def test_w12_s09_3_prune_cache_rows_handles_empty_last_hit_at(tmp_path: Path) -> None:
    with DagStore(tmp_path) as store:
        db = store.db
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO dag_cache (cache_key, op, outputs_json, created_at, last_hit_at, hits)"
            " VALUES ('k_old', 'op@1', '{}',"
            " '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00', 1)"
        )
        conn.execute(
            "INSERT INTO dag_cache (cache_key, op, outputs_json, created_at, last_hit_at, hits)"
            " VALUES ('k_new', 'op@1', '{}', '2026-12-30T00:00:00+00:00', '', 0)"
        )
        conn.commit()
    removed = dag_engine._prune_cache_rows(tmp_path, ttl_seconds=0, max_entries=1)
    assert removed == 1
    with sqlite3.connect(db) as conn:
        remaining = [r[0] for r in conn.execute("SELECT cache_key FROM dag_cache").fetchall()]
    assert remaining == ["k_new"]


# ---------------------------------------------------------------------------
# W12-S09-4: dag_runner.py limits, host env injection, symlink, inspect PG
# ---------------------------------------------------------------------------


def test_w12_s09_4_dag_runner_rejects_bad_limits_env_symlinks_and_uses_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dag_runner.shutil, "which", lambda _n: "/usr/bin/podman")

    # 1) Non-positive cpu / mem_gb / timeout_s fail closed in _build and _run
    for kwargs in (
        {"cpu": 0.0},
        {"cpu": -2.0},
        {"mem_gb": 0.0},
        {"mem_gb": -4.0},
        {"timeout_s": 0},
        {"timeout_s": -10},
    ):
        build_req = SandboxRequest(
            kind="build",
            workspace=tmp_path / "ws_bad",
            dockerfile="FROM scratch\n",
            tag="bacmap-env:deadbeef1234",
            **kwargs,
        )
        res = dag_runner.run_sandbox(build_req)
        assert res.returncode == -1

        run_req = SandboxRequest(
            kind="run",
            image="docker://python:3.12-slim",
            command=("python", "a.py"),
            workspace=tmp_path,
            **kwargs,
        )
        with pytest.raises(ValueError):
            dag_runner.run_sandbox(run_req)

    # 2) Dangerous host env overrides rejected while CONTAINERS_STORAGE_CONF still passes
    for bad_env in (
        {"PATH": "/opt/evil"},
        {"LD_PRELOAD": "/opt/evil.so"},
        {"PYTHONPATH": "/opt/evil"},
    ):
        res_env = dag_runner.run_sandbox(
            SandboxRequest(
                kind="build",
                workspace=tmp_path / "ws_env",
                dockerfile="FROM scratch\n",
                tag="bacmap-env:deadbeef1234",
                env=bad_env,
            )
        )
        assert res_env.returncode == -1
        assert "forbidden" in res_env.stderr.lower()

    # 3) Symlinked Dockerfile or workspace refused without modifying target
    victim = tmp_path / "victim.txt"
    victim.write_text("KEEP_INTACT", encoding="utf-8")
    ws_sym = tmp_path / "ws_sym"
    ws_sym.mkdir()
    (ws_sym / "Dockerfile").symlink_to(victim)
    res_sym = dag_runner.run_sandbox(
        SandboxRequest(
            kind="build",
            workspace=ws_sym,
            dockerfile="FROM evil:latest\n",
            tag="bacmap-env:deadbeef1234",
        )
    )
    assert res_sym.returncode == -1
    assert victim.read_text(encoding="utf-8") == "KEEP_INTACT"

    # 4) Default path invokes run_process_group for BOTH podman build AND podman image inspect
    pg_cmds: list[list[str]] = []

    def _fake_rpg(
        cmd: list[str], *, timeout: float | None = None, env: dict[str, str] | None = None
    ) -> tuple[subprocess.CompletedProcess[str], bool]:
        pg_cmds.append(list(cmd))
        if cmd[:3] == ["podman", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "sha256:" + "a" * 64 + "\n", ""), False
        return subprocess.CompletedProcess(cmd, 0, "built", ""), False

    monkeypatch.setattr(dag_runner, "run_process_group", _fake_rpg)
    res_ok = dag_runner.run_sandbox(
        SandboxRequest(
            kind="build",
            workspace=tmp_path / "ws_ok",
            dockerfile="FROM scratch\n",
            tag="bacmap-env:deadbeef1234",
            cpu=1.5,
            mem_gb=2.0,
            env={"CONTAINERS_STORAGE_CONF": "/custom/storage.conf"},
        )
    )
    assert res_ok.returncode == 0
    assert res_ok.image_id == "sha256:" + "a" * 64
    assert len(pg_cmds) == 2
    assert pg_cmds[0][:2] == ["podman", "build"]
    assert pg_cmds[1][:3] == ["podman", "image", "inspect"]


# ---------------------------------------------------------------------------
# W12-S09-5: params.py & records.py trust-boundary validation
# ---------------------------------------------------------------------------


def test_w12_s09_5_params_rejects_traversal_control_chars_bool_ints_and_float_cores() -> None:
    with pytest.raises(ValidationError):
        AnalyzeParams(fasta_dir="/data/reads/../../etc")
    with pytest.raises(ValidationError):
        AnalyzeParams(fasta_dir="/data/reads\x00evil")
    with pytest.raises(ValidationError):
        AnalyzeParams(samples=["S1"], pipeline="/data/custom\n.yaml")
    with pytest.raises(ValidationError):
        MineParams(script="print(1)", input_paths=["/data/../../etc/passwd"])
    with pytest.raises(ValidationError):
        ResearchParams(
            analysis="advstats",
            method="mixed_logistic",
            data_path="/data/../../etc/passwd",
            outcome="y",
            predictors=["x"],
            group="g",
        )
    with pytest.raises(ValidationError):
        FastpToolParams.model_validate({"qualified_quality_phred": True})
    with pytest.raises(ValidationError):
        ShovillToolParams.model_validate({"depth": True})
    with pytest.raises(ValidationError):
        FlyeToolParams.model_validate({"iterations": True})
    with pytest.raises(ValidationError):
        MineParams.model_validate({"script": "print(1)", "max_repairs": True})
    with pytest.raises(ValueError, match="cores"):
        parse_engine_params(TaskType.ANALYZE, {"samples": ["S1"], "cores": 3.9})
    re_params = ReanalyzeParams(samples=["S1"], steps=["mlst"], base_run_id="   ")
    assert re_params.base_run_id == ""


def test_w12_s09_5_records_rejects_nan_fields_blank_ids_and_bool_ints() -> None:
    with pytest.raises(ValueError):
        parse_record(
            {"kind": "metadata", "strain_id": "S1", "fields": {"patient_age": float("nan")}}
        )
    with pytest.raises(ValueError):
        parse_record(
            {"kind": "metadata", "strain_id": "S1", "fields": {"patient_age": float("inf")}}
        )
    with pytest.raises(ValueError):
        parse_record(
            {"kind": "metadata", "strain_id": "S1", "fields": {"province": {"nested": 1}}}
        )
    with pytest.raises(ValueError):
        parse_record({"kind": "metadata", "strain_id": "   "})
    with pytest.raises(ValueError):
        parse_record({"kind": "specimen_delete", "specimen_id": "  "})
    with pytest.raises(ValueError):
        parse_record({"kind": "specimen_assign", "specimen_id": "SP1", "isolates": ["", "  "]})
    with pytest.raises(ValueError):
        parse_record({"kind": "knowledge_approve", "entry_id": True})
    with pytest.raises(ValueError):
        parse_record({"kind": "isolate_create", "isolate_id": "ISO1", "passage": True})
    with pytest.raises(ValueError):
        parse_record({"kind": "metadata", "strain_id": "S1\x00evil"})

    # Valid records still pass cleanly
    ok_meta = parse_record(
        {
            "kind": "metadata",
            "strain_id": "S1",
            "fields": {"province": "Beijing", "patient_age": 30},
        }
    )
    assert ok_meta.kind == "metadata"
    ok_assign = parse_record(
        {"kind": "specimen_assign", "specimen_id": "SP1", "isolates": ["ISO1"]}
    )
    assert ok_assign.kind == "specimen_assign"
