"""Phase 1 task-engine lifecycle audit fixes (report 03 P1/P2/P3).

Covers unified workflow stop guards, recovery filtering, record atomicity /
replay idempotency, curate approval intent/recovery, mine artifact manifests,
state-transition ordering, progress freezing, --home threading, typed submit
params/deterministic task_id, strict MLST gate and DAG cache governance.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

import bacmap.tasks.engine.dbos_engine as eng
import bacmap.tasks.engine.task_engine as te
from bacmap.store import baseline
from bacmap.store.lab_results import LabResultService
from bacmap.store.migrations import migrate
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.tasks import gates, notifications
from bacmap.tasks.engine import _outcomes, _progress
from bacmap.tasks.engine.dag_engine import purge_dag_cache
from bacmap.tasks.engine.recovery import (
    adopt_stale_pending_workflows,
    recover_interrupted,
)
from bacmap.tasks.engine.task_engine import DbosTaskEngine
from bacmap.tasks.events import EventLog
from bacmap.tasks.gates import GateVerdict
from bacmap.tasks.notifier import TaskNotifier
from bacmap.tasks.progress import compute as compute_progress
from bacmap.tasks.reanalyze import prepare_reanalysis
from bacmap.tasks.records import parse_record
from bacmap.tasks.spec import TASKS_MIGRATIONS, Approval, TaskId, TaskState, TaskType


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def _tasks_db(home: Path) -> Path:
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    return db


def _bare_engine(home: Path) -> DbosTaskEngine:
    engine = object.__new__(DbosTaskEngine)
    engine.home = home
    engine.db = _tasks_db(home)
    engine.events = EventLog(engine.db)
    return engine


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
    finished_at: str = "",
) -> None:
    db = _tasks_db(home)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step, message, finished_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                task_type,
                state,
                json.dumps(params or {}),
                "cli:test",
                created_at or now,
                updated_at or now,
                workflow_id,
                task_type,
                "",
                finished_at,
            ),
        )


def _workflow_body(fn: Any) -> Any:
    return getattr(fn, "__wrapped__", fn)


class _NoopArb:
    @contextlib.contextmanager
    def heavy_step(self):
        yield


# ---------------------------------------------------------------------------
# 1. unified stop guard + recovery filtering
# ---------------------------------------------------------------------------


def test_workflow_guard_skips_stopped_tasks_for_all_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tasks_db(tmp_path)
    side_effects: list[str] = []

    def boom(name: str):
        def _inner(*_a: Any, **_k: Any) -> Any:
            side_effects.append(name)
            raise AssertionError(f"side effect executed: {name}")

        return _inner

    for name in (
        "_step_register_inputs",
        "_step_preflight_analyze",
        "_step_run",
        "_step_create_run",
        "_step_finish_run",
        "_step_mine_run",
        "_step_mine_repair",
        "_step_preflight_reanalyze",
        "_step_prepare_reanalysis",
        "_step_run_reanalyze",
        "_step_gaxis_action",
        "_step_run_dag",
        "_step_research_advstats",
        "_step_research_session",
        "_step_write_draft",
        "_step_citation_gate",
        "_step_curate_build",
        "_step_record",
    ):
        monkeypatch.setattr(eng, name, boom(name))
    monkeypatch.setattr(
        eng,
        "_step_mark_terminal",
        lambda p, out: eng.mark_task_terminal(
            Path(str(p["home"])), str(p.get("task_id") or ""), out
        ),
    )
    cases: list[tuple[TaskType, Any, dict[str, Any]]] = [
        (TaskType.ANALYZE, eng.analyze_workflow, {"samples": ["S1"]}),
        (
            TaskType.REANALYZE,
            eng.reanalyze_workflow,
            {"samples": ["S1"], "steps": ["mlst"]},
        ),
        (TaskType.CURATE, eng.curate_workflow, {"scope": {}}),
        (TaskType.MINE, eng.mine_workflow, {"objective": "o", "script": "print(1)"}),
        (TaskType.WRITE, eng.write_workflow, {"objective": "o", "draft": "draft"}),
        (
            TaskType.RECORD,
            eng.record_workflow,
            {"kind": "metadata", "strain_id": "S1", "fields": {}},
        ),
        (
            TaskType.RESEARCH,
            eng.research_workflow,
            {"analysis": "session", "run_id": "r1", "gene": "g", "test_name": "t"},
        ),
    ]
    for index, (task_type, workflow, params) in enumerate(cases):
        for state in ("cancelled", "paused", "failed"):
            task_id = f"{index:02x}{state[:1]:0<30}"
            _insert_task(tmp_path, task_id, state, task_type=task_type.value)
            out = _workflow_body(workflow)(
                {**params, "home": str(tmp_path), "task_id": task_id}
            )
            expected = {
                "cancelled": "CANCELLED",
                "paused": "PAUSED",
                "failed": "FAILED",
            }[state]
            assert out["status"] == expected, (task_type, state, out)
            with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
                current = conn.execute(
                    "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()[0]
            assert current == state
    assert side_effects == []


def test_reanalyze_cancel_interleaved_after_snakemake_success_has_no_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = "a" * 32
    _insert_task(
        tmp_path,
        task_id,
        "running",
        task_type="reanalyze",
        params={"samples": ["S1"], "steps": ["mlst"]},
    )
    cancelled: list[str] = []

    monkeypatch.setattr(eng, "_step_preflight_reanalyze", lambda p: None)
    monkeypatch.setattr(
        eng,
        "_step_prepare_reanalysis",
        lambda p: {
            "base_run_id": "base-run",
            "base_task_id": "base-task",
            "run_dir": str(tmp_path / "run"),
            "annotation_preserved": False,
        },
    )

    def run_and_cancel(p: dict[str, Any], prepared: dict[str, Any]) -> dict[str, Any]:
        with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
            conn.execute(
                "UPDATE tasks SET state='cancelled' WHERE task_id = ?", (task_id,)
            )
        return {
            "returncode": 0,
            "error": None,
            "started_at": datetime.now(UTC).isoformat(),
            "ended_at": datetime.now(UTC).isoformat(),
        }

    monkeypatch.setattr(eng, "_step_run_reanalyze", run_and_cancel)
    monkeypatch.setattr(eng, "_step_mark_terminal", lambda p, out: None)
    monkeypatch.setattr(
        eng,
        "_step_create_run",
        lambda p: cancelled.append("create_run") or {"run_id": "R1"},
    )
    monkeypatch.setattr(
        eng,
        "_step_finish_run",
        lambda rid, p: cancelled.append("finish_run"),
    )
    monkeypatch.setattr(
        "bacmap.store.results_layout.link_run_results",
        lambda *a, **k: cancelled.append("link_alias"),
    )
    out = _workflow_body(eng.reanalyze_workflow)(
        {
            "home": str(tmp_path),
            "task_id": task_id,
            "samples": ["S1"],
            "steps": ["mlst"],
        }
    )
    assert out["status"] == "CANCELLED"
    assert cancelled == []
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        assert conn.execute(
            "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == "cancelled"


def test_adopt_stale_pending_skips_stopped_task_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for tid, state in (
        ("run-task", "running"),
        ("cancel-task", "cancelled"),
        ("pause-task", "paused"),
        ("fail-task", "failed"),
    ):
        _insert_task(tmp_path, tid, state)
    dbos_db = tmp_path / "dbos.sqlite"
    with sqlite3.connect(dbos_db) as conn:
        conn.execute(
            "CREATE TABLE workflow_status (workflow_uuid TEXT, status TEXT,"
            " executor_id TEXT, application_version TEXT)"
        )
        conn.executemany(
            "INSERT INTO workflow_status VALUES (?, 'PENDING', 'local', 'v1')",
            [
                ("run-task",),
                ("cancel-task",),
                ("pause-task",),
                ("fail-task",),
            ],
        )
    triggered: list[list[str]] = []
    monkeypatch.setattr(
        "bacmap.tasks.engine.recovery._current_app_version", lambda: "v2"
    )
    monkeypatch.setattr(
        "dbos.DBOS._recover_pending_workflows",
        lambda ids: triggered.append(list(ids)),
    )
    adopted = adopt_stale_pending_workflows(dbos_db)
    assert adopted == 1
    assert triggered == [["local"]]
    with sqlite3.connect(dbos_db) as conn:
        versions = dict(
            conn.execute(
                "SELECT workflow_uuid, application_version FROM workflow_status"
            ).fetchall()
        )
    assert versions == {
        "run-task": "v2",
        "cancel-task": "v1",
        "pause-task": "v1",
        "fail-task": "v1",
    }


# ---------------------------------------------------------------------------
# 2. record replay idempotency / atomic batch
# ---------------------------------------------------------------------------


def _record_step() -> Any:
    return getattr(eng._step_record, "__wrapped__", eng._step_record)


def test_record_lab_replay_uses_deterministic_id(tmp_path: Path) -> None:
    _tasks_db(tmp_path)
    step = _record_step()
    task_id = "c" * 32
    params = {
        "home": str(tmp_path),
        "task_id": task_id,
        "kind": "lab_result",
        "strain_id": "S1",
        "category": "mic",
        "test_name": "meropenem",
        "result": "0.25",
        "unit": "mg/L",
    }
    first = step(params)
    second = step(params)
    assert first["lab_result_id"] == second["lab_result_id"]
    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as store:
        rows = store.get_by_strain("S1", "mic")
    assert len(rows) == 1 and rows[0].id == first["lab_result_id"]


def test_record_batch_is_atomic_on_failure_and_idempotent_on_replay(
    tmp_path: Path,
) -> None:
    _tasks_db(tmp_path)
    step = _record_step()
    task_id = "d" * 32
    bad = {
        "home": str(tmp_path),
        "task_id": task_id,
        "kind": "batch",
        "rows": [
            {
                "kind": "metadata",
                "strain_id": "S1",
                "fields": {"province": "Guangdong"},
            },
            {
                "kind": "library_metadata",
                "library_id": "MISSING-LIB",
                "data": {"platform": "illumina"},
            },
        ],
    }
    with pytest.raises(ValueError):
        step(bad)
    db = tmp_path / "data" / "bacmap.sqlite"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM strain_metadata").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM lab_results").fetchone()[0] == 0

    good = {
        "home": str(tmp_path),
        "task_id": task_id,
        "kind": "batch",
        "rows": [
            {
                "kind": "metadata",
                "strain_id": "S1",
                "fields": {"province": "Guangdong"},
                "extra": {"custom": "x"},
            },
            {
                "kind": "lab_result",
                "strain_id": "S1",
                "category": "mic",
                "test_name": "meropenem",
                "result": "0.25",
            },
        ],
    }
    first = step(good)
    second = step(good)
    assert first["metadata"] == second["metadata"] == 1
    assert first["lab_results"] == second["lab_results"] == 1
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM strain_metadata").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM lab_results").fetchone()[0] == 1
    with StrainMetadataService(db) as meta:
        row = meta.get("S1")
    assert row is not None and row.province == "Guangdong" and row.extra["custom"] == "x"


def test_record_batch_rolls_back_when_cancelled_between_rows(tmp_path: Path) -> None:
    _tasks_db(tmp_path)
    task_id = "e" * 32
    record = parse_record(
        {
            "kind": "batch",
            "rows": [
                {"kind": "metadata", "strain_id": "S1", "fields": {"province": "GD"}},
                {"kind": "metadata", "strain_id": "S2", "fields": {"province": "GD"}},
            ],
        }
    )
    assert record.kind == "batch"
    checks = {"n": 0}

    def stopped() -> bool:
        checks["n"] += 1
        return checks["n"] >= 2

    with pytest.raises(eng._TaskStopped):
        eng._write_batch_records(
            tmp_path, task_id, list(record.rows), check_stopped=stopped
        )
    with sqlite3.connect(tmp_path / "data" / "bacmap.sqlite") as conn:
        assert conn.execute("SELECT COUNT(*) FROM strain_metadata").fetchone()[0] == 0


def test_knowledge_import_replay_creates_one_entry(tmp_path: Path) -> None:
    _tasks_db(tmp_path)
    step = _record_step()
    params = {
        "home": str(tmp_path),
        "task_id": "f" * 32,
        "kind": "knowledge_import",
        "title": "Outbreak paper",
        "identifier": "PMID:12345678",
        "content": "cluster",
    }
    a = step(params)
    b = step(params)
    assert a["entry_id"] == b["entry_id"]
    with sqlite3.connect(tmp_path / "data" / "knowledge.sqlite") as conn:
        assert conn.execute("SELECT COUNT(*) FROM knowledge_entries").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# 3. curate approval intent / idempotent publish / tamper rejection
# ---------------------------------------------------------------------------


def _valid_summary() -> dict[str, Any]:
    return {
        "sample": "S1",
        "steps": {
            "species": {"verdict": "Salmonella"},
            "mlst": (
                "FILE\tSCHEME\tST\taroC\tdnaN\themD\thisD\tpurE\tsucA\tthrA\n"
                "contigs\tsalmonella_2\t19\t2\t7\t12\t9\t5\t9\t3"
            ),
            "serotype": {"sistr": "Typhimurium"},
            "amr": {"abricate_card": [{"GENE": "blaCTX-M-15"}]},
            "qc": {"after_filtering": {"total_reads": 1000}},
            "dec": {},
        },
    }


def _curate_fixture(tmp_path: Path) -> tuple[Path, str, dict[str, Any], dict[str, Any]]:
    home = tmp_path
    rep = home / "results" / "S1" / "report"
    rep.mkdir(parents=True)
    (rep / "S1_summary.json").write_text(json.dumps(_valid_summary()), encoding="utf-8")
    db = home / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    with StrainMetadataService(db) as meta:
        meta.upsert(
            "S1",
            {
                "isolation_date": "2025-06-01",
                "province": "Guangdong",
                "sample_source": "food",
            },
        )
    manifest = baseline.build_candidate(home)
    gate = gates.evaluate_baseline_release(manifest)
    assert gate.verdict == GateVerdict.PASS
    gate_d: dict[str, Any] = gate.model_dump(mode="json")
    gate_d["manifest_sha256"] = _outcomes._canonical_manifest_sha256(manifest)
    task_id = "1" * 32
    baseline.save_candidate(home / "baseline.sqlite", task_id, manifest, gate_d)
    _insert_task(
        home,
        task_id,
        "awaiting_approval",
        task_type="curate",
        params={"scope": {}},
    )
    return home, task_id, manifest, gate_d


def _approval() -> Approval:
    return Approval(
        approver="reviewer",
        decision="approve",
        signature="sig-1",
        comment="ok",
        at=datetime.now(UTC),
    )


def test_curate_publish_crash_recovery_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, task_id, _manifest, _gate = _curate_fixture(tmp_path)
    engine = _bare_engine(home)
    real_complete = _outcomes.complete_finalization
    calls = {"n": 0}

    def crash_first(*args: Any, **kwargs: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash before task completion")
        return real_complete(*args, **kwargs)

    monkeypatch.setattr(_outcomes, "complete_finalization", crash_first)
    with pytest.raises(RuntimeError, match="simulated crash"):
        engine.approve(TaskId(task_id), _approval())
    with sqlite3.connect(engine.db) as conn:
        row = conn.execute(
            "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        approvals = conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
        intent = conn.execute(
            "SELECT status, release_version FROM approval_finalizations"
            " WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    assert row[0] == "running"
    assert approvals == 1
    assert intent == ("pending", None)
    assert len(baseline.list_releases(home / "baseline.sqlite")) == 1

    recover_interrupted(home)
    with sqlite3.connect(engine.db) as conn:
        state = conn.execute(
            "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
        approvals = conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE task_id = ?", (task_id,)
        ).fetchone()[0]
        intent = conn.execute(
            "SELECT status, release_version FROM approval_finalizations"
            " WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    assert state == "succeeded"
    assert approvals == 1
    assert intent == ("published", 1)
    assert len(baseline.list_releases(home / "baseline.sqlite")) == 1
    with pytest.raises(ValueError):
        engine.approve(TaskId(task_id), _approval())
    assert len(baseline.list_releases(home / "baseline.sqlite")) == 1


def test_curate_approve_rejects_tampered_manifest_gate_or_hash(tmp_path: Path) -> None:
    home, task_id, manifest, gate_d = _curate_fixture(tmp_path)
    engine = _bare_engine(home)

    tampered = json.loads(json.dumps(manifest))
    tampered["strains"][0]["features"]["province"] = "Hubei"
    with sqlite3.connect(home / "baseline.sqlite") as conn:
        conn.execute(
            "UPDATE baseline_candidates SET manifest_json = ? WHERE task_id = ?",
            (json.dumps(tampered), task_id),
        )
    with pytest.raises(ValueError, match=r"manifest|hash"):
        engine.approve(TaskId(task_id), _approval())
    assert baseline.list_releases(home / "baseline.sqlite") == []

    with sqlite3.connect(home / "baseline.sqlite") as conn:
        conn.execute(
            "UPDATE baseline_candidates SET manifest_json = ?, gate_json = ?"
            " WHERE task_id = ?",
            (json.dumps(manifest), json.dumps(gate_d), task_id),
        )
    bad_gate = dict(gate_d)
    bad_gate["verdict"] = "reject"
    with sqlite3.connect(home / "baseline.sqlite") as conn:
        conn.execute(
            "UPDATE baseline_candidates SET gate_json = ? WHERE task_id = ?",
            (json.dumps(bad_gate), task_id),
        )
    with pytest.raises(ValueError, match="verdict"):
        engine.approve(TaskId(task_id), _approval())
    assert baseline.list_releases(home / "baseline.sqlite") == []

    bad_hash = dict(gate_d)
    bad_hash["manifest_sha256"] = "0" * 64
    with sqlite3.connect(home / "baseline.sqlite") as conn:
        conn.execute(
            "UPDATE baseline_candidates SET gate_json = ? WHERE task_id = ?",
            (json.dumps(bad_hash), task_id),
        )
    with pytest.raises(ValueError, match="hash"):
        engine.approve(TaskId(task_id), _approval())
    with sqlite3.connect(engine.db) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()[0] == "awaiting_approval"


# ---------------------------------------------------------------------------
# 4. reanalyze vs cold-artifact compaction
# ---------------------------------------------------------------------------


def _base_run_home(tmp_path: Path) -> tuple[Path, Path, Path]:
    from bacmap.store import runs

    home = tmp_path / "home"
    wf = home / "workflows" / "bacmap" / "config"
    wf.mkdir(parents=True)
    (wf / "config.yaml").write_text("threads: 1\n", encoding="utf-8")
    _tasks_db(home)
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (
                "base-task",
                "analyze",
                "succeeded",
                "{}",
                "t",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )
    run = runs.create_run(
        workflow="bacmap",
        workflow_dir=home / "workflows" / "bacmap",
        strain_ids=["S1"],
        db_path=home / "runs.sqlite",
        task_id="base-task",
        refs_dir=tmp_path / "refs",
    )
    runs.finalize_run(run.run_id, home / "runs.sqlite", home / "runs")
    sample = home / "results" / "runs" / "base-task" / "S1"
    (sample / "annotation" / "bakta").mkdir(parents=True)
    (sample / "annotation" / "eggnog").mkdir(parents=True)
    (sample / "typing").mkdir(parents=True)
    (sample / "report").mkdir(parents=True)
    annotation = {
        "schema": "bacmap.annotation/1",
        "sample": "S1",
        "status": "ok",
        "summary": {"annotation_rate": 0.9},
        "features": [{"gene": "g1"}],
    }
    ann_path = sample / "annotation" / "annotation.json"
    ann_path.write_text(json.dumps(annotation), encoding="utf-8")
    with ann_path.open("rb") as src, gzip.open(
        str(ann_path) + ".gz", "wb"
    ) as dst:
        dst.write(src.read())
    ann_path.unlink()
    (sample / "annotation" / "bakta" / "S1.json").write_text("{}", encoding="utf-8")
    (sample / "annotation" / "bakta" / "S1.faa").write_text(">x\nM\n", encoding="utf-8")
    (sample / "typing" / "mlst.json").write_text('{"st": 19}', encoding="utf-8")
    (sample / "report" / "S1_summary.json").write_text(
        json.dumps(_valid_summary()), encoding="utf-8"
    )
    (sample / "report" / "S1_report.html").write_text("<html>old</html>", encoding="utf-8")
    return home, sample, run.run_id


def test_prepare_reanalysis_expands_cold_annotation_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, base_sample, _run_id = _base_run_home(tmp_path)
    base_gz = base_sample / "annotation" / "annotation.json.gz"
    base_bytes = base_gz.read_bytes()
    base_stat = base_gz.stat()
    result = prepare_reanalysis(home, ["S1"], ["mlst"], "new-task")
    target = result["run_dir"]
    assert result["annotation_preserved"] is True
    assert result["expanded_cold_artifacts"] >= 1
    new_annotation = target / "S1" / "annotation" / "annotation.json"
    assert new_annotation.is_file()
    assert json.loads(new_annotation.read_text(encoding="utf-8"))["status"] == "ok"
    assert not (target / "S1" / "annotation" / "annotation.json.gz").exists()
    assert (target / "S1" / "annotation" / "bakta" / "S1.faa").is_file()
    # base run gzip stays in place with same content/inode (not written through)
    assert base_gz.is_file() and base_gz.read_bytes() == base_bytes
    assert base_gz.stat().st_ino == base_stat.st_ino
    assert not (base_sample / "annotation" / "annotation.json").exists()

    captured: dict[str, Any] = {}

    class _FakeRunner:
        def __init__(self, deployed_dir: Path | None = None, timeout: int = 0) -> None:
            captured["deployed"] = deployed_dir

        def run(
            self,
            targets: list[str],
            cores: int = 1,
            config_overrides: dict[str, str] | None = None,
            env_overrides: dict[str, str] | None = None,
        ):
            captured["env"] = dict(env_overrides or {})
            captured["overrides"] = dict(config_overrides or {})
            captured["targets"] = list(targets)
            return SimpleNamespace(returncode=0, stderr="")

    import bacmap.workflow.runner as wf_runner

    monkeypatch.setattr(eng, "_deploy_for_home", lambda _home: home / "workflows/bacmap")
    monkeypatch.setattr(eng, "_verify_deployed_project_root", lambda *a: None)
    monkeypatch.setattr(eng, "_memory_arbiter", lambda: _NoopArb())
    monkeypatch.setattr(eng, "_snakemake_cores", lambda *a: 1)
    monkeypatch.setattr(wf_runner, "WorkflowRunner", _FakeRunner)
    monkeypatch.setattr(eng, "mark_task_terminal", lambda *a, **k: False)
    out = _workflow_body(eng._step_run_reanalyze)(
        {
            "home": str(home),
            "task_id": "new-task",
            "samples": ["S1"],
            "steps": ["mlst"],
        },
        {
            "run_dir": str(target),
            "annotation_preserved": result["annotation_preserved"],
        },
    )
    assert out["returncode"] == 0
    assert captured["env"]["BACMAP_ANNOTATION_ENABLED"] == "0"
    assert captured["overrides"]["project_root"] == str(home)
    assert new_annotation.is_file()
    assert new_annotation.stat().st_mtime >= (target / "S1" / "annotation" / "bakta" / "S1.faa").stat().st_mtime


# ---------------------------------------------------------------------------
# 5. mine manifest tamper detection
# ---------------------------------------------------------------------------


def test_mine_manifest_approval_rejects_workspace_tamper(tmp_path: Path) -> None:
    home = tmp_path
    task_id = "9" * 32
    workspace = home / "workspaces" / task_id
    workspace.mkdir(parents=True)
    script = workspace / "analysis.py"
    result = workspace / "result.txt"
    script.write_text("print('v1')\n", encoding="utf-8")
    result.write_text("good", encoding="utf-8")
    manifest = _outcomes._build_mine_manifest(
        workspace,
        script_text="print('v1')\n",
        sandbox_image="docker://python:3.12-slim",
        command=["python", "analysis.py"],
    )
    _outcomes.store_task_manifest(home, task_id, manifest)
    state, message = _outcomes._finalize_mine_approval(home, task_id, _approval())
    assert state is TaskState.SUCCEEDED, message

    # same-size content modification is caught by sha256
    result.write_text("evil", encoding="utf-8")
    state, message = _outcomes._finalize_mine_approval(home, task_id, _approval())
    assert state is TaskState.FAILED and "manifest mismatch" in message
    result.write_text("good", encoding="utf-8")

    # added file rejected
    (workspace / "extra.txt").write_text("x", encoding="utf-8")
    state, message = _outcomes._finalize_mine_approval(home, task_id, _approval())
    assert state is TaskState.FAILED and "added=" in message
    (workspace / "extra.txt").unlink()

    # deleted file rejected
    result.unlink()
    state, message = _outcomes._finalize_mine_approval(home, task_id, _approval())
    assert state is TaskState.FAILED and "removed=" in message
    result.write_text("good", encoding="utf-8")

    # script change rejected
    script.write_text("print('v2')\n", encoding="utf-8")
    state, message = _outcomes._finalize_mine_approval(home, task_id, _approval())
    assert state is TaskState.FAILED and "script_changed" in message

    # missing manifest fail-closed
    assert _outcomes._finalize_mine_approval(home, "8" * 32, _approval())[0] is (
        TaskState.FAILED
    )


# ---------------------------------------------------------------------------
# 6. transitions/progress/notifier ordering
# ---------------------------------------------------------------------------


def test_progress_cannot_mutate_terminal_task_and_elapsed_uses_finished_at(
    tmp_path: Path,
) -> None:
    created = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    finished = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    task_id = "2" * 32
    _insert_task(
        tmp_path,
        task_id,
        "succeeded",
        created_at=created,
        updated_at=finished,
        finished_at=finished,
    )
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        before = conn.execute(
            "SELECT current_step, updated_at, finished_at FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
    _progress.record_step(tmp_path, task_id, "late-step")
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        after = conn.execute(
            "SELECT current_step, updated_at, finished_at FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
    assert after == before
    assert EventLog(tmp_path / "tasks.sqlite").list(task_id=task_id) == []
    assert notifications.list_after(tmp_path, task_id=task_id) == []
    # Even if updated_at is later rewritten, terminal elapsed freezes on finished_at.
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        conn.execute(
            "UPDATE tasks SET updated_at = ? WHERE task_id = ?",
            ((datetime.now(UTC) - timedelta(minutes=1)).isoformat(), task_id),
        )
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        progress = compute_progress(conn, row)
    assert 3500 <= int(progress["elapsed_seconds"]) <= 3700


def test_pause_commits_before_cancel_and_resume_claim_is_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path
    engine = _bare_engine(home)
    tid = "3" * 32
    _insert_task(home, tid, "running", workflow_id=tid)
    seen_state: list[str] = []

    def cancel_wf(wid: str) -> None:
        with sqlite3.connect(home / "tasks.sqlite") as conn:
            seen_state.append(
                conn.execute(
                    "SELECT state FROM tasks WHERE task_id = ?", (tid,)
                ).fetchone()[0]
            )

    monkeypatch.setattr(te.DBOS, "cancel_workflow", cancel_wf)
    engine.pause(TaskId(tid))
    assert seen_state == ["paused"]
    assert engine.status(TaskId(tid)).state is TaskState.PAUSED

    tid2 = "4" * 32
    _insert_task(home, tid2, "paused", workflow_id=tid2)
    monkeypatch.setattr(te, "_task_process_targets", lambda _tid: (set(), set()))
    monkeypatch.setattr(te, "SetWorkflowID", lambda _wid: contextlib.nullcontext())
    counts = {"delete": 0, "start": 0}
    lock = threading.Lock()

    def delete_wf(wid: str) -> None:
        with lock:
            counts["delete"] += 1
        time.sleep(0.05)

    def start_wf(wf: Any, params: dict[str, Any]) -> None:
        with lock:
            counts["start"] += 1

    monkeypatch.setattr(te.DBOS, "delete_workflow", delete_wf)
    monkeypatch.setattr(te.DBOS, "start_workflow", start_wf)
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def run() -> None:
        try:
            barrier.wait(timeout=3)
            engine.resume(TaskId(tid2))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(errors) == 1 and isinstance(errors[0], ValueError)
    assert counts == {"delete": 1, "start": 1}
    assert engine.status(TaskId(tid2)).state is TaskState.RUNNING


def test_research_dag_approve_does_not_call_dbos_inside_tasks_tx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path
    engine = _bare_engine(home)
    tid = "5" * 32
    _insert_task(
        home,
        tid,
        "awaiting_approval",
        task_type="research",
        params={"analysis": "dag", "dag": {}},
    )
    lock_ok: list[str] = []

    def delete_wf(wid: str) -> None:
        # Would fail/lock if approve still held its tasks.sqlite write transaction.
        with sqlite3.connect(home / "tasks.sqlite", timeout=0.2) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ROLLBACK")
        lock_ok.append(wid)

    monkeypatch.setattr(te.DBOS, "delete_workflow", delete_wf)
    monkeypatch.setattr(te.DBOS, "start_workflow", lambda wf, p: None)
    monkeypatch.setattr(te, "SetWorkflowID", lambda _wid: contextlib.nullcontext())
    engine.approve(TaskId(tid), _approval())
    assert lock_ok == [tid]
    assert engine.status(TaskId(tid)).state is TaskState.RUNNING


def test_notifier_does_not_append_progress_after_terminal_state(tmp_path: Path) -> None:
    home = tmp_path
    _tasks_db(home)
    tid = "6" * 32
    _insert_task(home, tid, "running", params={"samples": ["S1"]})
    notifier = TaskNotifier(home, 600)
    notifier._progress_tick()
    rows = notifications.list_after(home, task_id=tid)
    assert [r["kind"] for r in rows] == ["progress"]
    # transition terminal through the engine's transactional state path
    engine = _bare_engine(home)
    assert engine._transition(TaskId(tid), TaskState.SUCCEEDED, "done") is True
    notifier._progress_tick()
    rows = notifications.list_after(home, task_id=tid)
    assert [r["kind"] for r in rows] == ["progress", "finished"]
    assert rows[-1]["state"] == "succeeded"


# ---------------------------------------------------------------------------
# 7. --home threaded into deployment / project_root
# ---------------------------------------------------------------------------


def test_run_snakemake_deploys_and_overrides_under_explicit_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = (tmp_path / "instance-home").resolve()
    seen: dict[str, Any] = {}

    class _FakeRunner:
        def __init__(self, deployed_dir: Path | None = None, timeout: int = 0) -> None:
            seen["deployed"] = Path(str(deployed_dir))

        def run(
            self,
            targets: list[str],
            cores: int = 1,
            config_overrides: dict[str, str] | None = None,
            env_overrides: dict[str, str] | None = None,
        ):
            seen["targets"] = list(targets)
            seen["overrides"] = dict(config_overrides or {})
            seen["env"] = dict(env_overrides or {})
            return SimpleNamespace(returncode=0, stderr="")

    import bacmap.workflow.runner as wf_runner

    old_home = wf_runner.BACMAP_HOME
    old_workflows = wf_runner.WORKFLOWS_DIR
    monkeypatch.setattr(wf_runner, "WorkflowRunner", _FakeRunner)
    result = eng._run_snakemake(
        {"home": str(explicit), "task_id": "t-home", "samples": ["S1"]}
    )
    assert result.returncode == 0
    assert seen["deployed"] == explicit / "workflows" / "bacmap"
    cfg_text = (seen["deployed"] / "config" / "config.yaml").read_text(encoding="utf-8")
    assert f'project_root: "{explicit}"' in cfg_text
    assert seen["overrides"]["project_root"] == str(explicit)
    assert seen["env"]["BACMAP_HOME"] == str(explicit)
    assert all(str(t).startswith(str(explicit)) for t in seen["targets"])
    assert old_home == wf_runner.BACMAP_HOME
    assert old_workflows == wf_runner.WORKFLOWS_DIR


def test_run_snakemake_rejects_mismatched_deployed_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "instance"
    deployed = tmp_path / "wrong-deployed"
    (deployed / "config").mkdir(parents=True)
    (deployed / "config" / "config.yaml").write_text(
        f'project_root: "{tmp_path / "other-home"}"\n', encoding="utf-8"
    )
    import bacmap.workflow.runner as wf_runner

    monkeypatch.setattr(wf_runner, "deploy", lambda: deployed)
    called: list[str] = []
    monkeypatch.setattr(
        wf_runner, "WorkflowRunner", lambda **kw: called.append("runner")
    )
    with pytest.raises(RuntimeError, match="does not match engine home"):
        eng._run_snakemake(
            {"home": str(explicit), "task_id": "t-bad", "samples": ["S1"]}
        )
    assert called == []


# ---------------------------------------------------------------------------
# 8/9. typed submit, deterministic task_id conflicts, strict MLST gate
# ---------------------------------------------------------------------------


def test_submit_validates_typed_params_and_strips_engine_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path
    engine = _bare_engine(home)
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(
        te.DBOS, "start_workflow", lambda wf, p: started.append(dict(p))
    )
    with pytest.raises(ValueError):
        engine.submit(
            TaskType.REANALYZE, {"samples": ["S1"], "steps": ["bogus"]}, "t"
        )
    with pytest.raises(ValueError):
        engine.submit(
            TaskType.ANALYZE, {"samples": ["S1"], "fasta_dir": "relative"}, "t"
        )
    with pytest.raises(ValueError):
        engine.submit(TaskType.ANALYZE, {"samples": ["S1"], "unknown": 1}, "t")
    with pytest.raises(ValueError):
        engine.submit(TaskType.CURATE, {"scope": {"bogus": 1}}, "t")
    with pytest.raises(ValueError):
        engine.submit(TaskType.RESEARCH, {"analysis": "dag", "dag": {}}, "t")
    with sqlite3.connect(engine.db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert started == []

    tid = engine.submit(
        TaskType.MINE,
        {
            "objective": "o",
            "script": "print(1)",
            "home": "/evil",
            "submitted_by": "evil",
            "task_id": "f" * 32,
        },
        "real-actor",
    )
    with sqlite3.connect(engine.db) as conn:
        row = conn.execute(
            "SELECT params_json, submitted_by FROM tasks WHERE task_id = ?", (tid,)
        ).fetchone()
    params = json.loads(row[0])
    assert params["home"] == str(home)
    assert params["submitted_by"] == "real-actor"
    assert params["task_id"] == tid
    assert row[1] == "real-actor"
    assert started and started[0]["home"] == str(home)


def test_deterministic_task_id_conflict_and_failed_task_not_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path
    engine = _bare_engine(home)
    started: list[str] = []
    monkeypatch.setattr(
        te.DBOS, "start_workflow", lambda wf, p: started.append(str(p["task_id"]))
    )
    tid = TaskId("a" * 32)
    assert engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "x", task_id=tid) == tid
    assert engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "x", task_id=tid) == tid
    assert started == [str(tid)]
    with pytest.raises(ValueError, match="different parameters"):
        engine.submit(TaskType.ANALYZE, {"samples": ["S2"]}, "x", task_id=tid)
    with pytest.raises(ValueError, match="task_type"):
        engine.submit(TaskType.CURATE, {"scope": {}}, "x", task_id=tid)
    with sqlite3.connect(engine.db) as conn:
        conn.execute("UPDATE tasks SET state = 'failed' WHERE task_id = ?", (str(tid),))
    with pytest.raises(ValueError, match="failed"):
        engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "x", task_id=tid)
    assert started == [str(tid)]
    with sqlite3.connect(engine.db) as conn:
        assert conn.execute(
            "SELECT state FROM tasks WHERE task_id = ?", (str(tid),)
        ).fetchone()[0] == "failed"

    # Start failure then retry with same deterministic id must not fake success.
    def boom(wf: Any, p: dict[str, Any]) -> None:
        raise RuntimeError("start failed")

    monkeypatch.setattr(te.DBOS, "start_workflow", boom)
    tid2 = TaskId("b" * 32)
    with pytest.raises(RuntimeError, match="start failed"):
        engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "x", task_id=tid2)
    with pytest.raises(ValueError, match="failed"):
        engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "x", task_id=tid2)


def test_analysis_claims_gate_rejects_legacy_mlst_fixture_without_flag() -> None:
    summary = {
        "sample": "S1",
        "steps": {
            "species": {"verdict": "Salmonella"},
            "mlst": "FILE\tSCHEME\tST\taroC\ncontigs\tsalmonella_2\t19\t2",
            "serotype": {"sistr": "Typhimurium"},
            "amr": {"abricate_card": [{"GENE": "blaCTX-M-15"}]},
        },
    }
    res = gates.evaluate_analysis_claims("", summary, "S1")
    assert res.verdict == GateVerdict.REJECT
    assert res.details["reason"] == "deterministic_verifier_failed"
    explicit = gates.evaluate_analysis_claims(
        "", summary, "S1", allow_legacy_fixture=True
    )
    assert explicit.verdict == GateVerdict.PASS


# ---------------------------------------------------------------------------
# 10. DAG cache data_class key + artifact max level + TTL/LRU/GC
# ---------------------------------------------------------------------------


def test_dag_cache_key_and_artifact_level_max_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.research.dagstore import DagStore
    from bacmap.research.operators import unregister
    from bacmap.research.operators.spec import PortType, operator

    calls = {"n": 0}

    class _Params(BaseModel):
        value: int = 1

    @operator(
        name="audit.cachefix",
        version="1.0",
        doc="cache fix test",
        inputs={},
        outputs={"out": PortType.TABLE},
        params=_Params,
        data_class=2,
    )
    def _op(ctx: Any) -> dict[str, Any]:
        calls["n"] += 1
        return {"out": {"value": ctx.params["value"]}}

    from bacmap.tasks.engine import dag_engine

    try:
        def payload(task_id: str, data_class: int) -> dict[str, Any]:
            return {
                "home": str(tmp_path),
                "task_id": task_id,
                "node_id": "n",
                "op": "audit.cachefix@1.0",
                "params": {"value": 7},
                "inputs": {},
                "data_class": data_class,
            }

        d2 = dag_engine.execute_node(payload("t-d2", 2))
        assert d2["status"] == "succeeded" and not d2["cache_hit"]
        d4 = dag_engine.execute_node(payload("t-d4", 4))
        assert d4["status"] == "succeeded" and not d4["cache_hit"]
        assert calls["n"] == 2  # cache key includes data_class
        with DagStore(tmp_path) as store:
            out_d2 = store.node_outputs("t-d2", "n")["out"]
            out_d4 = store.node_outputs("t-d4", "n")["out"]
            assert out_d2 == out_d4
            assert store.artifact_data_class(out_d2) == 4  # max data_class wins
        d2_again = dag_engine.execute_node(payload("t-d2b", 2))
        assert d2_again["status"] == "succeeded" and d2_again["cache_hit"] is True
        assert calls["n"] == 2
        with DagStore(tmp_path) as store:
            assert store.artifact_data_class(out_d2) == 4  # never downgraded
    finally:
        unregister("audit.cachefix@1.0")
        _ = monkeypatch


def test_dag_cache_ttl_lru_and_gc_reclaims_unreferenced_artifacts(
    tmp_path: Path,
) -> None:
    from bacmap.research.dagstore import DagStore

    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    with DagStore(tmp_path) as store:
        store.ensure_run("seed", "h", 2)
        drop_id = store.put_artifact(
            type_="Table", value={"drop": 1}, task_id="seed", node_id="n1"
        )
        keep_id = store.put_artifact(
            type_="Table", value={"keep": 1}, task_id="seed", node_id="n2"
        )
        store.mark_running("seed", "n2", "audit.op@1.0")
        store.mark_succeeded("seed", "n2", {"out": keep_id})
    db = tmp_path / "research.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO dag_cache (cache_key, op, outputs_json, created_at,"
            " last_hit_at, hits) VALUES (?,?,?,?,?,0)",
            ("old-key", "audit.op@1.0", json.dumps({"out": drop_id}), old, old),
        )
        conn.execute(
            "INSERT INTO dag_cache (cache_key, op, outputs_json, created_at,"
            " last_hit_at, hits) VALUES (?,?,?,?,?,0)",
            ("fresh-key", "audit.op@1.0", json.dumps({"out": keep_id}), old, old),
        )
    result = purge_dag_cache(
        tmp_path, ttl_seconds=86400, max_entries=1, gc_artifacts=True
    )
    assert result["cache_entries_removed"] >= 1
    with sqlite3.connect(db) as conn:
        remaining = [r[0] for r in conn.execute("SELECT cache_key FROM dag_cache")]
    assert "old-key" not in remaining
    with DagStore(tmp_path) as store:
        assert store.artifact_data_class(keep_id) == 2
        assert store.artifact_data_class(drop_id) is None
