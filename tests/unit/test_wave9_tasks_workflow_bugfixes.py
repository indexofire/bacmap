"""Wave 9 Batch 9A — Tasks Engine & Workflow Runner regression tests (W9-S2-1..W9-S2-12)."""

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
from pathlib import Path
from typing import Any

import pytest

from bacmap.store import runs as runs_store
from bacmap.store.migrations import migrate
from bacmap.tasks.spec import TASKS_MIGRATIONS


def _init_tasks_db(home: Path) -> Path:
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    return db


def _insert_task(
    home: Path,
    task_id: str,
    *,
    task_type: str = "analyze",
    state: str = "running",
    params: dict[str, Any] | None = None,
    workflow_id: str | None = None,
    current_step: str = "pipeline",
) -> None:
    db = _init_tasks_db(home)
    wf_id = task_id if workflow_id is None else workflow_id
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                task_type,
                state,
                json.dumps(params or {}),
                "tester",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
                wf_id,
                current_step,
            ),
        )


def _setup_base_run(
    tmp_path: Path,
    *,
    task_id: str = "base-task",
    samples: list[str] | None = None,
) -> tuple[Path, str, Path]:
    samples = samples or ["S1"]
    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True, exist_ok=True)
    (wf / "config" / "config.yaml").write_text(
        f'project_root: "{home}"\nthreads: 2\n', encoding="utf-8"
    )
    (wf / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tassembly\n"
        + "\n".join(f"{s}\tSAL\t\t\t{home / s}.fasta" for s in samples)
        + "\n",
        encoding="utf-8",
    )
    _insert_task(home, task_id, state="succeeded")
    db = home / "runs.sqlite"
    run = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=wf,
        strain_ids=samples,
        db_path=db,
        task_id=task_id,
        refs_dir=tmp_path / "refs",
    )
    runs_store.finalize_run(run.run_id, db, home / "runs")
    run_dir = home / "results" / "runs" / task_id
    for s in samples:
        sdir = run_dir / s
        (sdir / "assembly").mkdir(parents=True, exist_ok=True)
        (sdir / "assembly" / f"{s}.fasta").write_text(">c1\nACGT\n", encoding="utf-8")
        (sdir / "typing").mkdir(parents=True, exist_ok=True)
        (sdir / "typing" / "mlst.json").write_text('{"st": "1"}', encoding="utf-8")
        (sdir / "report").mkdir(parents=True, exist_ok=True)
        (sdir / "report" / f"{s}_summary.json").write_text('{"old": true}', encoding="utf-8")
    return home, run.run_id, run_dir


# ---------------------------------------------------------------------------
# W9-S2-1 (P0): reanalyze snapshot must decouple metadata files + propagate
#               samples_file / tool_selection / BACMAP_PIPELINE_MANIFEST
# ---------------------------------------------------------------------------


def test_w9_s2_1_reanalyze_does_not_corrupt_base_metadata_and_propagates_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.tasks.engine import dbos_engine as eng
    from bacmap.tasks.reanalyze import prepare_reanalysis

    home, _base_run_id, base_dir = _setup_base_run(tmp_path)
    base_req = base_dir / ".bacmap_request.json"
    base_samples = base_dir / ".bacmap_samples.tsv"
    base_pipeline = base_dir / ".bacmap_pipeline.json"
    base_sel = base_dir / "tool_selection.yaml"
    base_req.write_text('{"samples":["S1"],"annotation":true}', encoding="utf-8")
    base_samples.write_text("sample\tspecies\nS1\tSAL\n", encoding="utf-8")
    base_pipeline.write_text('{"enabled_modules":["mlst"]}', encoding="utf-8")
    base_sel.write_text("panels:\n  amr: [card]\n", encoding="utf-8")

    prepared = prepare_reanalysis(home, ["S1"], ["mlst"], "reanalyze-1")
    new_dir = Path(prepared["run_dir"])

    # Run-level metadata must not be hardlinked to base run.
    assert not (new_dir / ".bacmap_request.json").exists()
    assert not (new_dir / ".bacmap_samples.tsv").exists()
    assert (new_dir / ".bacmap_pipeline.json").is_file()
    assert os.stat(new_dir / ".bacmap_pipeline.json").st_ino != os.stat(base_pipeline).st_ino
    assert (new_dir / "tool_selection.yaml").is_file()
    assert os.stat(new_dir / "tool_selection.yaml").st_ino != os.stat(base_sel).st_ino

    # _step_run_reanalyze must propagate samples_file, tool_selection, and
    # BACMAP_PIPELINE_MANIFEST while leaving base_req intact.
    captured: dict[str, Any] = {}

    def _fake_run_targets(
        _runner: Any,
        targets: list[str],
        _cores: int,
        overrides: dict[str, Any],
        _home: Path,
        _task_id: str,
        _params: dict[str, Any],
        env_overrides: dict[str, str],
        **_kw: Any,
    ) -> Any:
        captured["overrides"] = dict(overrides)
        captured["env_overrides"] = dict(env_overrides)
        return subprocess.CompletedProcess(["snakemake"], 0, "", "")

    monkeypatch.setattr(eng, "_deploy_for_home", lambda h: h / "workflows" / "bacmap")
    monkeypatch.setattr(eng, "_verify_deployed_project_root", lambda _d, _h: None)
    monkeypatch.setattr(eng, "_run_targets_with_retry", _fake_run_targets)
    _insert_task(home, "reanalyze-1", task_type="reanalyze", state="running")

    step_fn = getattr(eng._step_run_reanalyze, "__wrapped__", eng._step_run_reanalyze)
    res = step_fn(
        {"home": str(home), "task_id": "reanalyze-1", "samples": ["S1"], "steps": ["mlst"]},
        {"run_dir": str(new_dir)},
    )
    assert res["returncode"] == 0
    assert json.loads(base_req.read_text(encoding="utf-8"))["annotation"] is True
    assert json.loads((new_dir / ".bacmap_request.json").read_text(encoding="utf-8"))[
        "annotation"
    ] is False
    assert captured["overrides"].get("samples_file") == str(new_dir / ".bacmap_samples.tsv")
    assert captured["overrides"].get("tool_selection") == str(new_dir / "tool_selection.yaml")
    assert captured["env_overrides"].get("BACMAP_PIPELINE_MANIFEST") == str(
        new_dir / ".bacmap_pipeline.json"
    )


# ---------------------------------------------------------------------------
# W9-S2-2 (P0): run_process_group cleans child group on SIGTERM & _plan_task_kill
#               walks descendants into nested process groups
# ---------------------------------------------------------------------------


def test_w9_s2_2_plan_task_kill_walks_nested_process_groups() -> None:
    from bacmap.tasks.engine.task_engine import _plan_task_kill

    # Snakemake (pid 200, pgid 200) spawns a nested session child (pid 300, pgid 300)
    # whose command line has NO task_id marker, plus a same-pgid child (pid 201).
    ps_out = "\n".join(
        [
            "  100     1   100 python bacmap-web",
            "  200   100   200 snakemake --config workdir=results/runs/task-xyz",
            "  201   200   200 bash -c bakta",
            "  300   201   300 /usr/bin/python3 helper_without_marker.py",
            "  301   300   100 /usr/bin/awk same_as_own_pgid",
            "  400     1   400 unrelated_process",
        ]
    )
    kill_pgids, kill_pids = _plan_task_kill(ps_out, "task-xyz", own_pid=100, own_pgid=100)
    assert 200 in kill_pgids
    assert 300 in kill_pgids
    assert 301 in kill_pids
    assert 400 not in kill_pgids
    assert 400 not in kill_pids


def test_w9_s2_2_run_process_group_kills_child_group_on_sigterm(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    wrapper = tmp_path / "wrapper.py"
    child = tmp_path / "child.py"
    child.write_text(
        "import os, pathlib, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    wrapper.write_text(
        "import sys\n"
        "from bacmap.workflow.proc import run_process_group\n"
        f"run_process_group([sys.executable, {str(child)!r}], grace=0.2)\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = src_dir + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen(
        [sys.executable, str(wrapper)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.is_file(), "grandchild did not start"
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5.0)
        # Wait briefly for OS reaping of grandchild process group.
        gone = False
        for _ in range(40):
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.05)
        assert gone, f"grandchild pid {grandchild_pid} survived SIGTERM of wrapper"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        if pid_file.is_file():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)


# ---------------------------------------------------------------------------
# W9-S2-3 (P1): delete_workflow failure fails closed & reconcile_stuck_tasks
#               marks running tasks with empty workflow_id as failed
# ---------------------------------------------------------------------------


def test_w9_s2_3_delete_workflow_error_fails_closed_and_unbound_running_reconciles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.tasks.engine import recovery
    from bacmap.tasks.engine import task_engine as te
    from bacmap.tasks.spec import TaskId, TaskType

    home = tmp_path / "home"
    tid = "a" * 32
    _insert_task(home, tid, task_type="analyze", state="paused", workflow_id=tid)

    started: list[str] = []
    monkeypatch.setattr(
        te.DBOS,
        "delete_workflow",
        lambda _wid: (_ for _ in ()).throw(RuntimeError("database is locked")),
    )
    monkeypatch.setattr(te.DBOS, "start_workflow", lambda *_a, **_kw: started.append("called"))

    engine = te.DbosTaskEngine.__new__(te.DbosTaskEngine)
    engine.home = home
    engine.db = home / "tasks.sqlite"
    from bacmap.tasks.events import EventLog

    engine.events = EventLog(engine.db)

    with pytest.raises(RuntimeError, match="database is locked"):
        engine._restart_workflow(TaskId(tid), TaskType.ANALYZE, {"samples": ["S1"]}, actor="resume")
    assert started == []
    with sqlite3.connect(engine.db) as conn:
        state = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (tid,)).fetchone()[0]
    assert state == "failed"

    # Unbound running task (workflow_id == '') with a stale SUCCESS row in dbos.sqlite
    # must still be reconciled as failed by reconcile_stuck_tasks().
    tid2 = "b" * 32
    _insert_task(home, tid2, task_type="analyze", state="running", workflow_id="")
    dbos_db = home / "dbos.sqlite"
    with sqlite3.connect(dbos_db) as conn:
        conn.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT)"
        )
        conn.execute("INSERT INTO workflow_status VALUES (?, 'SUCCESS')", (tid2,))
    reconciled = recovery.reconcile_stuck_tasks(home, dbos_db=dbos_db)
    assert tid2 in reconciled


# ---------------------------------------------------------------------------
# W9-S2-4 (P1): _cohort_targets matches snp.smk wants("snp") and cgmlst.smk
#               effective ToolSelection scheme filtering
# ---------------------------------------------------------------------------


def test_w9_s2_4_cohort_targets_respects_snp_plan_and_tool_selection(tmp_path: Path) -> None:
    from bacmap.tasks.engine.dbos_engine import _cohort_targets

    deployed = tmp_path / "deployed"
    cfg = deployed / "config"
    cfg.mkdir(parents=True)
    (cfg / "config.yaml").write_text(f'project_root: "{tmp_path}"\nthreads: 4\n', encoding="utf-8")
    (cfg / "config.local.yaml").write_text(
        "cgmlst:\n  run_cgmlst_cohort: true\n", encoding="utf-8"
    )
    # CPE has plan.snp=false in pathogens.yaml; SAL has plan.snp=true.
    (cfg / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tassembly\n"
        "CPE1\tCPE\t/r/c1_1.fq\t/r/c1_2.fq\t\n"
        "CPE2\tCPE\t/r/c2_1.fq\t/r/c2_2.fq\t\n"
        "SAL1\tSAL\t/r/s1_1.fq\t/r/s1_2.fq\t\n"
        "SAL2\tSAL\t/r/s2_1.fq\t/r/s2_2.fq\t\n",
        encoding="utf-8",
    )
    # Disable cgmlst mode for CPE1 via tool_selection.yaml -> only 1 enabled CPE sample left.
    home_cfg = tmp_path / "config"
    home_cfg.mkdir(parents=True)
    (home_cfg / "tool_selection.yaml").write_text(
        "samples:\n  CPE1:\n    gmlst:\n      mode: replace\n      modes: [mlst]\n",
        encoding="utf-8",
    )

    got = _cohort_targets(
        deployed,
        {"home": str(tmp_path), "samples": ["CPE1", "CPE2", "SAL1", "SAL2"]},
        tmp_path / "run",
    )
    assert not any("/snp/cpe/" in t for t in got)
    assert any("/snp/salmonella/" in t for t in got)
    assert not any("/cgmlst/cpe/" in t for t in got)
    assert any("/cgmlst/salmonella/" in t for t in got)


# ---------------------------------------------------------------------------
# W9-S2-5 (P1): prepare_reanalysis(resumed=True) preserves saved base_run_id
#               & reanalyze_workflow wraps side effects in DBOS steps
# ---------------------------------------------------------------------------


def test_w9_s2_5_reanalyze_resume_preserves_saved_base_run_and_uses_dbos_steps(
    tmp_path: Path,
) -> None:
    import inspect

    from bacmap.tasks.engine import dbos_engine as eng
    from bacmap.tasks.reanalyze import prepare_reanalysis

    home, base_run_1, _ = _setup_base_run(tmp_path, task_id="base-1")
    first = prepare_reanalysis(home, ["S1"], ["mlst"], "re-task", base_run_id="")
    assert first["base"]["run_id"] == base_run_1

    # A newer run finishes while re-task is paused.
    _insert_task(home, "base-2", state="succeeded")
    run2 = runs_store.create_run(
        workflow="bacmap",
        workflow_dir=home / "workflows" / "bacmap",
        strain_ids=["S1"],
        db_path=home / "runs.sqlite",
        task_id="base-2",
        refs_dir=tmp_path / "refs",
    )
    runs_store.finalize_run(run2.run_id, home / "runs.sqlite", home / "runs")
    (home / "results" / "runs" / "base-2" / "S1").mkdir(parents=True, exist_ok=True)

    resumed = prepare_reanalysis(home, ["S1"], ["mlst"], "re-task", base_run_id="", resumed=True)
    assert resumed["base"]["run_id"] == base_run_1

    src = inspect.getsource(getattr(eng.reanalyze_workflow, "__wrapped__", eng.reanalyze_workflow))
    assert "_step_link_run_results(" in src
    assert "_step_load_summary(" in src
    assert "_step_mark_run_ingested(" in src
    assert "if Path(run_dir).is_dir():" not in src


# ---------------------------------------------------------------------------
# W9-S2-6 (P1): assembly_long.smk trycycler shell aborts on failed clusters
# ---------------------------------------------------------------------------


def test_w9_s2_6_trycycler_shell_uses_nullglob_and_semicolons() -> None:
    smk = Path("src/bacmap/workflow/rules/assembly_long.smk").read_text(encoding="utf-8")
    body = smk.split("rule assembly_trycycler:", 1)[1].split("def _trycycler_inputs", 1)[0]
    assert "shopt -s nullglob" in body
    assert "set -euo pipefail &&" not in body
    assert "done &&" not in body


# ---------------------------------------------------------------------------
# W9-S2-7 (P1): annotation.smk explicit BACMAP_ANNOTATION_ENABLED overrides config
# ---------------------------------------------------------------------------


def test_w9_s2_7_annotation_env_overrides_config_false() -> None:
    smk = Path("src/bacmap/workflow/rules/annotation.smk").read_text(encoding="utf-8")
    # Extract the _ANN_ENABLED expression block and evaluate it in a tiny namespace.
    prefix = smk.split("_BAKTA_CFG =", 1)[0]
    ns: dict[str, Any] = {
        "config": {"tools": {"annotation": {"enabled": False}}},
        "PROJECT_ROOT": Path("."),
    }
    old = os.environ.get("BACMAP_ANNOTATION_ENABLED")
    try:
        os.environ["BACMAP_ANNOTATION_ENABLED"] = "1"
        exec(compile(prefix, "annotation.smk", "exec"), ns)  # noqa: S102
        assert ns["_ANN_ENABLED"] is True
        os.environ["BACMAP_ANNOTATION_ENABLED"] = "0"
        ns["config"] = {"tools": {"annotation": {"enabled": True}}}
        exec(compile(prefix, "annotation.smk", "exec"), ns)  # noqa: S102
        assert ns["_ANN_ENABLED"] is False
    finally:
        if old is None:
            os.environ.pop("BACMAP_ANNOTATION_ENABLED", None)
        else:
            os.environ["BACMAP_ANNOTATION_ENABLED"] = old


# ---------------------------------------------------------------------------
# W9-S2-8 (P1): trace_exchange surfaces SKA2 error, rejects bad sample_ids,
#               and skips symlinks in list_exported_bundles
# ---------------------------------------------------------------------------


def test_w9_s2_8_trace_exchange_error_reporting_and_path_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.core.analysis.trace_bundle import (
        SkfModalityMeta,
        TraceBundleManifest,
        TraceBundleModalities,
        write_trace_bundle,
    )
    from bacmap.workflow import snv_surveillance, trace_exchange

    for bad in (".", "..", "-flag", "a..b"):
        with pytest.raises(ValueError, match="invalid sample_id"):
            trace_exchange.export_trace_bundle(tmp_path, bad)

    # Symlink outside exports/trace/ must be skipped by list_exported_bundles().
    outside = tmp_path / "outside.bacmap-trace.zip"
    write_trace_bundle(
        outside,
        TraceBundleManifest(
            bundle_id="trc_0123456789abcdef",
            sample_id="EXT1",
            species_code="SAL",
            modalities=TraceBundleModalities(
                skf=SkfModalityMeta(included=False),
            ),
        ),
        cgmlst_payload={"scheme": "senterica_2", "alleles": {"l1": 1}, "n_total": 1},
    )
    exp = trace_exchange.exports_dir(tmp_path)
    exp.mkdir(parents=True, exist_ok=True)
    (exp / "EXT1_trc_0123456789abcdef.bacmap-trace.zip").symlink_to(outside)
    assert trace_exchange.list_exported_bundles(tmp_path) == []

    # Failed SKA2 compare must append an explicit note and NOT count failed peers.
    q_skf = tmp_path / "q.skf"
    p_skf = tmp_path / "p.skf"
    q_skf.write_bytes(b"SKF")
    p_skf.write_bytes(b"SKF")
    manifest = TraceBundleManifest(
        bundle_id="trc_1111111111111111",
        sample_id="Q1",
        species_code="SAL",
        modalities=TraceBundleModalities(
            skf=SkfModalityMeta(
                included=True, profile_key="ska2:k31:rc", kmer_size=31, gate_status="ok"
            )
        ),
    )

    class _FakeSnvStore:
        def __init__(self, _db: Path) -> None:
            pass

        def list_comparable_profiles(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return [{"sample_id": "L1", "skf_path": str(p_skf), "species_code": "SAL"}]

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "snv.sqlite").write_bytes(b"")
    monkeypatch.setattr(trace_exchange, "SnvIndexStore", _FakeSnvStore)
    monkeypatch.setattr(trace_exchange, "find_ska_binary", lambda: "/usr/bin/ska")
    monkeypatch.setattr(trace_exchange, "resolve_live_skf_path", lambda _h, _s, _p: p_skf)
    monkeypatch.setattr(
        trace_exchange,
        "compare_skf_with_cohort_detailed",
        lambda *_a, **_kw: snv_surveillance.CohortCompareResult(
            ok=False, pairs=[], error="ska merge exited 2: incompatible kmer"
        ),
    )
    notes: list[str] = []
    matches, compared, _pf = trace_exchange._compare_snv_modality(
        tmp_path,
        manifest,
        q_skf,
        max_snps=50,
        snp_threshold=20,
        snv_cfg=snv_surveillance.load_snv_config(tmp_path),
        ska_bin="/usr/bin/ska",
        prefilter="none",
        prefilter_cgmlst_max=20,
        cg_distances={},
        cg_local_ids=set(),
        notes=notes,
    )
    assert matches == []
    assert compared == 0
    assert any("incompatible kmer" in n for n in notes)


# ---------------------------------------------------------------------------
# W9-S2-9 (P2): runner.deploy() uses flock & specimen/backfill mutations lock
#               samples.tsv via _samples_table_lock
# ---------------------------------------------------------------------------


def test_w9_s2_9_deploy_and_specimen_mutations_hold_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    from bacmap.workflow import runner, samples_registry

    deploy_src = inspect.getsource(runner.deploy)
    assert "flock" in deploy_src or "_deploy_lock" in deploy_src

    for fn in (
        samples_registry.delete_specimen,
        samples_registry.assign_specimens,
        samples_registry.backfill_same_name_specimens,
    ):
        assert "_samples_table_lock(" in inspect.getsource(fn)


# ---------------------------------------------------------------------------
# W9-S2-10 (P2): dead callback watch backs off instead of head-of-line blocking
# ---------------------------------------------------------------------------


def test_w9_s2_10_dead_watch_backs_off_and_resets_on_register(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.tasks import notifications

    _init_tasks_db(tmp_path)
    tid = "c" * 32
    notifications.append(tmp_path, tid, "step", state="running", step="species")
    wid = notifications.register_watch(tmp_path, "task", tid, "http://127.0.0.1:9/dead")

    calls: list[int] = []

    def _always_fail(_url: str, _payload: dict[str, Any], _timeout: float) -> None:
        calls.append(1)
        raise OSError("connection refused")

    monkeypatch.setattr(notifications, "_post", _always_fail)
    assert notifications.deliver_pending(tmp_path) == 0
    assert len(calls) == 1
    # Immediate second poll must skip this failing watch due to backoff.
    assert notifications.deliver_pending(tmp_path) == 0
    assert len(calls) == 1

    # Re-registering resets backoff so delivery is attempted immediately.
    assert notifications.register_watch(tmp_path, "task", tid, "http://127.0.0.1:9/dead") == wid
    assert notifications.deliver_pending(tmp_path) == 0
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# W9-S2-11 (P2): _progress._record guards running-only, StepWatcher locks
#                state & progress._STEP_FLOOR includes all 6 panel keys
# ---------------------------------------------------------------------------


def test_w9_s2_11_progress_guard_step_watcher_and_panel_floors(tmp_path: Path) -> None:
    from bacmap.tasks.engine import _progress
    from bacmap.tasks.engine.step_watch import StepWatcher
    from bacmap.tasks.progress import _STEP_FLOOR

    for panel in ("victors", "argannot", "bacmet2", "ncbi", "megares", "resfinder"):
        assert panel in _STEP_FLOOR

    for st in ("paused", "awaiting_approval"):
        tid = f"t-{st}"
        _insert_task(tmp_path, tid, state=st, current_step="pipeline")
        _progress.record_step(tmp_path, tid, "species")
        with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
            cur = conn.execute(
                "SELECT current_step FROM tasks WHERE task_id = ?", (tid,)
            ).fetchone()[0]
        assert cur == "pipeline", f"record_step must not mutate {st} task"

    # StepWatcher.stop() must NOT run final scan(force=True) if thread did not exit.
    _insert_task(tmp_path, "t-stuck", state="running")
    watcher = StepWatcher(tmp_path, "t-stuck", tmp_path, ["S1"], interval=0.1)
    assert hasattr(watcher, "_lock")
    scanned: list[bool] = []
    watcher.scan = lambda force=False: scanned.append(force) or 0  # type: ignore[method-assign]

    class _AliveThread(threading.Thread):
        def join(self, timeout: float | None = None) -> None:
            return None

        def is_alive(self) -> bool:
            return True

    watcher._thread = _AliveThread()
    watcher.stop(timeout=0.01)
    assert scanned == []


# ---------------------------------------------------------------------------
# W9-S2-12 (P2): recovery._STOP_STATUSES includes MAX_RECOVERY_ATTEMPTS_EXCEEDED
# ---------------------------------------------------------------------------


def test_w9_s2_12_recovery_reconciles_max_recovery_attempts_exceeded(tmp_path: Path) -> None:
    from bacmap.tasks.engine import recovery

    tid = "d" * 32
    _insert_task(tmp_path, tid, state="running", workflow_id=tid)
    dbos_db = tmp_path / "dbos.sqlite"
    with sqlite3.connect(dbos_db) as conn:
        conn.execute("CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT)")
        conn.execute(
            "INSERT INTO workflow_status VALUES (?, 'MAX_RECOVERY_ATTEMPTS_EXCEEDED')", (tid,)
        )
    assert recovery.reconcile_stuck_tasks(tmp_path, dbos_db=dbos_db) == [tid]
