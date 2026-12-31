"""Wave 11 regression tests: DBOS Engine, Task Engine, Recovery, Plans, Themes, Gates & DAG (S08-S09)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import zipfile
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from bacmap.application.errors import Conflict, NotFound, ValidationFailed
from bacmap.application.plans import PlanService
from bacmap.application.theme_css import validate_theme_css
from bacmap.application.themes import MAX_CSS_BYTES, ThemeService
from bacmap.core.analysis.genome_qc import GenomeQcVerdict
from bacmap.interfaces.web.app import create_app
from bacmap.research.dagstore import DagStore
from bacmap.research.operators.spec import (
    PortType,
    SandboxRequest,
    operator,
    unregister,
)
from bacmap.store import runs
from bacmap.store import runs as runs_store
from bacmap.store.migrations import migrate
from bacmap.store.pipelines import build_runtime_manifest
from bacmap.store.results_layout import link_run_results, run_results_dir
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.users import Role, UserService
from bacmap.tasks import gates, reanalyze
from bacmap.tasks import progress as prog_mod
from bacmap.tasks.engine import _progress, dag_engine, dag_runner, recovery
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine as te
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.params import AnalyzeParams, ResearchParams
from bacmap.tasks.spec import (
    TASKS_MIGRATIONS,
    Approval,
    TaskId,
    TaskState,
    TaskStatus,
    TaskType,
)
from bacmap.workflow import runner as wf_runner

# ===========================================================================
# Slice S08
# ===========================================================================







def _deploy_isolated(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
    monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
    return wf_runner.deploy()


def _insert_task_row(
    db: Path,
    task_id: str,
    *,
    task_type: str = "analyze",
    state: str = "running",
    params: dict[str, Any] | None = None,
    submitted_by: str = "u",
    workflow_id: str | None = None,
    current_step: str = "",
    finished_at: str = "",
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
                current_step or task_type,
                finished_at,
            ),
        )


def _bare_engine(home: Path) -> te.DbosTaskEngine:
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    engine = te.DbosTaskEngine.__new__(te.DbosTaskEngine)
    engine.home = home
    engine.db = db
    engine.events = EventLog(db)
    return engine


# ---------------------------------------------------------------------------
# W11-S08-1: Reanalyze pipeline manifest & BACMAP_TAXONOMY_VALIDATION env leak
# ---------------------------------------------------------------------------


def test_w11_s08_1_reanalyze_merges_requested_steps_into_pipeline_manifest_and_snakemake_dag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    deployed = _deploy_isolated(home, monkeypatch)

    fasta = home / "inputs" / "S1.fasta"
    fasta.parent.mkdir(parents=True)
    fasta.write_text(">c1\n" + "ACGT" * 200 + "\n", encoding="utf-8")
    (deployed / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\n"
        f"S1\tSAL\t\t\t\t{fasta}\tS1\tfasta\t\n",
        encoding="utf-8",
    )

    # Simulate base run using fast-surveillance (omits annotation) and a new
    # reanalyze directory with a hardlinked .bacmap_pipeline.json to also verify
    # atomic update never mutates the base run file.
    base_dir = home / "results" / "runs" / "base-fast-1"
    new_dir = home / "results" / "runs" / "reanalyze-ann-1"
    base_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    base_manifest = build_runtime_manifest(home, "fast-surveillance")
    assert "annotation" not in base_manifest["enabled_modules"]
    base_pm = base_dir / ".bacmap_pipeline.json"
    base_pm.write_text(json.dumps(base_manifest, indent=2), encoding="utf-8")
    os.link(base_pm, new_dir / ".bacmap_pipeline.json")

    for rel, content in (
        ("S1/assembly/S1.fasta", ">c1\nACGT\n"),
        ("S1/assembly/assembly_stats.tsv", "file\tnum_seqs\n"),
        ("S1/assembly/quast/report.tsv", "Assembly\tS1\n"),
        ("S1/assembly/contig_stats.tsv", "id\tlength\tGC\n"),
        ("S1/species/species_id.json", '{"species":"Salmonella enterica"}'),
        ("S1/typing/mlst.json", '{"data":[{"st":"11"}]}'),
        ("S1/amr/amrfinderplus.tsv", "Protein identifier\n"),
        ("S1/gspec/typing.json", '{"databases":{}}'),
        ("S1/qc/checkm2.json", '{"status":"ok","completeness":99.0,"contamination":0.5}'),
        ("S1/snv/ska_status.json", '{"status":"ok"}'),
        (".database_preflight.json", '{"ok":true}'),
    ):
        p = new_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    _insert_task_row(db, "reanalyze-ann-1", task_type="reanalyze", state="running")

    captured: dict[str, Any] = {}

    def _capture_retry(
        _runner: Any,
        targets: list[str],
        _cores: int,
        overrides: dict[str, str],
        _home: Path,
        _tid: str,
        _params: dict[str, Any],
        env_overrides: dict[str, str],
        **_kw: Any,
    ) -> Any:
        cmd = [
            "snakemake",
            "-s",
            str(deployed / "Snakefile"),
            "-n",
            "-p",
            "--cores",
            "1",
            *targets,
            "--config",
            *(f"{k}={v}" for k, v in overrides.items()),
        ]
        env = wf_runner._env_with_src()
        env.update(env_overrides)
        proc = subprocess.run(cmd, cwd=str(deployed), env=env, capture_output=True, text=True)
        captured["dry_rc"] = proc.returncode
        captured["dry_stdout"] = proc.stdout
        captured["dry_stderr"] = proc.stderr
        return subprocess.CompletedProcess(["snakemake"], 0, "", "")

    monkeypatch.setattr(eng, "_run_targets_with_retry", _capture_retry)
    monkeypatch.setattr(
        eng, "_memory_arbiter", lambda *_a, **_kw: SimpleNamespace(heavy_step=nullcontext)
    )
    monkeypatch.setattr("bacmap.tasks.engine.step_watch.StepWatcher.start", lambda self: None)
    monkeypatch.setattr("bacmap.tasks.engine.step_watch.StepWatcher.stop", lambda self: None)

    step_fn = getattr(eng._step_run_reanalyze, "__wrapped__", eng._step_run_reanalyze)
    res = step_fn(
        {
            "home": str(home),
            "task_id": "reanalyze-ann-1",
            "samples": ["S1"],
            "steps": ["annotation"],
        },
        {"run_dir": str(new_dir)},
    )
    assert res["returncode"] == 0
    assert captured["dry_rc"] == 0, captured["dry_stderr"]

    # New run manifest gained annotation, while base run manifest remains untouched
    new_pm = json.loads((new_dir / ".bacmap_pipeline.json").read_text(encoding="utf-8"))
    orig_pm = json.loads(base_pm.read_text(encoding="utf-8"))
    assert "annotation" in new_pm["enabled_modules"]
    assert new_pm["compiled_config"]["annotation"] is True
    assert "annotation" not in orig_pm["enabled_modules"]
    req = json.loads((new_dir / ".bacmap_request.json").read_text(encoding="utf-8"))
    assert "annotation" in req["enabled_modules"]

    # Real Snakemake report_summary rule must include S1/annotation/annotation.json
    stdout = captured["dry_stdout"]
    idx = stdout.find("rule report_summary:")
    assert idx != -1
    assert "S1/annotation/annotation.json" in stdout[idx : idx + 1200]


def test_w11_s08_1_reanalyze_qc_only_merges_mlst_and_amr_into_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _deploy_isolated(home, monkeypatch)
    run_dir = home / "results" / "runs" / "reanalyze-mlst-amr"
    run_dir.mkdir(parents=True)
    base_manifest = build_runtime_manifest(home, "qc-assembly-only")
    assert "mlst" not in base_manifest["enabled_modules"]
    assert "amr" not in base_manifest["enabled_modules"]
    (run_dir / ".bacmap_pipeline.json").write_text(
        json.dumps(base_manifest, indent=2), encoding="utf-8"
    )

    updated = eng._update_reanalyze_pipeline_manifest(run_dir, ["mlst", "amr"], annotation=False)
    assert updated is not None
    assert "mlst" in updated
    assert "amr" in updated
    assert "annotation" not in updated
    persisted = json.loads((run_dir / ".bacmap_pipeline.json").read_text(encoding="utf-8"))
    assert persisted["enabled_modules"] == updated
    assert persisted["compiled_config"]["annotation"] is False


def test_w11_s08_1_skip_taxonomy_validate_overrides_inherited_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    deployed = _deploy_isolated(home, monkeypatch)

    fasta = home / "inputs" / "S1.fasta"
    fasta.parent.mkdir(parents=True)
    fasta.write_text(">c1\n" + "ACGT" * 200 + "\n", encoding="utf-8")
    (deployed / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform\tchecksum\n"
        f"S1\tSAL\t\t\t\t{fasta}\tS1\tfasta\t\n",
        encoding="utf-8",
    )
    run_dir = home / "results" / "runs" / "t-skip-tax"
    run_dir.mkdir(parents=True)

    _manifest, mods, env_over, meta = eng._prepare_pipeline_runtime(
        home,
        run_dir,
        {
            "home": str(home),
            "task_id": "t-skip-tax",
            "samples": ["S1"],
            "pipeline": "full",
            "skip_steps": ["taxonomy_validate"],
        },
        {},
    )
    assert "taxonomy_validate" not in mods
    assert meta["taxonomy_validation"] is False
    assert env_over["BACMAP_TAXONOMY_VALIDATION"] == "0"

    env = wf_runner._env_with_src()
    env["BACMAP_TAXONOMY_VALIDATION"] = "1"
    env.update(env_over)
    target = str(run_dir / "S1" / "report" / "S1_summary.json")
    proc = subprocess.run(
        [
            "snakemake",
            "-s",
            str(deployed / "Snakefile"),
            "-n",
            "-p",
            "--cores",
            "1",
            target,
            "--config",
            "workdir=results/runs/t-skip-tax",
            f"project_root={home}",
        ],
        cwd=str(deployed),
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "rule taxonomy_validate:" not in proc.stdout
    assert "taxonomy/validation.json" not in proc.stdout


# ---------------------------------------------------------------------------
# W11-S08-2: _restart_workflow & approve(is_research_dag) workflow_id bind race
# ---------------------------------------------------------------------------


def test_w11_s08_2_restart_and_approve_preserve_workflow_id_on_fast_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = _bare_engine(home)

    tid_resume = "1" * 32
    tid_dag = "2" * 32
    tid_ckpt = "3" * 32
    tid_cancel_mid = "4" * 32
    _insert_task_row(
        engine.db, tid_resume, task_type="curate", state="failed", params={"scope": {}}
    )
    _insert_task_row(
        engine.db,
        tid_dag,
        task_type="research",
        state="awaiting_approval",
        params={"analysis": "dag", "dag": {}},
    )
    _insert_task_row(
        engine.db,
        tid_ckpt,
        task_type="research",
        state="awaiting_approval",
        params={"analysis": "dag", "dag": {}},
    )
    _insert_task_row(
        engine.db, tid_cancel_mid, task_type="analyze", state="paused", params={"samples": ["S1"]}
    )

    class _FakeHandle:
        def get_status(self) -> Any:
            return SimpleNamespace(status="SUCCESS")

        def get_result(self) -> dict[str, Any]:
            return {"status": "SUCCEEDED", "ok": True}

    cancelled: list[str] = []
    wf_during_delete: list[str] = []

    def _fake_delete(wid: str) -> None:
        with engine._conn() as conn:
            row = conn.execute("SELECT workflow_id FROM tasks WHERE task_id = ?", (wid,)).fetchone()
            wf_during_delete.append(str(row["workflow_id"]))

    def _fast_start(_wf: Any, p: dict[str, Any]) -> None:
        tid = str(p["task_id"])
        if tid == tid_resume:
            eng.mark_task_terminal(
                home, tid, {"status": "AWAITING_APPROVAL", "gate": {"verdict": "pass"}}
            )
        elif tid == tid_dag:
            eng.mark_task_terminal(home, tid, {"status": "SUCCEEDED", "message": "done"})
        elif tid == tid_ckpt:
            eng.mark_task_terminal(home, tid, {"status": "PAUSED", "message": "checkpoint:n2"})
        elif tid == tid_cancel_mid:
            # Concurrent user cancel arriving right after bind / during start_workflow
            with sqlite3.connect(engine.db) as conn:
                conn.execute("UPDATE tasks SET state = 'cancelled' WHERE task_id = ?", (tid,))

    monkeypatch.setattr(te.DBOS, "delete_workflow", _fake_delete)
    monkeypatch.setattr(te.DBOS, "start_workflow", _fast_start)
    monkeypatch.setattr(te.DBOS, "cancel_workflow", lambda wid: cancelled.append(str(wid)))
    monkeypatch.setattr(te.DBOS, "retrieve_workflow", lambda _wid: _FakeHandle())

    # 1) Fast resume -> awaiting_approval
    engine.resume(TaskId(tid_resume))
    assert wf_during_delete[-1] == ""  # W7-S1-2 preserved
    assert engine.workflow_result(TaskId(tid_resume)) == {"status": "SUCCEEDED", "ok": True}
    assert tid_resume not in cancelled

    # 2) Fast research/dag approve -> succeeded
    approval = Approval(
        approver="alice", decision="approve", signature="sig", comment="ok", at=datetime.now(UTC)
    )
    engine.approve(TaskId(tid_dag), approval)
    assert wf_during_delete[-1] == ""
    assert engine.workflow_result(TaskId(tid_dag)) == {"status": "SUCCEEDED", "ok": True}
    assert tid_dag not in cancelled

    # 3) Fast research/dag approve -> checkpoint pause (must NOT be cancelled!)
    engine.approve(TaskId(tid_ckpt), approval)
    assert engine.workflow_result(TaskId(tid_ckpt)) == {"status": "SUCCEEDED", "ok": True}
    assert tid_ckpt not in cancelled

    # 4) Concurrent cancel during start_workflow -> MUST call cancel_workflow
    engine.resume(TaskId(tid_cancel_mid))
    assert tid_cancel_mid in cancelled


# ---------------------------------------------------------------------------
# W11-S08-3: Red-QC reanalyze guard bypass & Stage 0 red_asm cancellation gap
# ---------------------------------------------------------------------------


def test_w11_s08_3_preflight_reanalyze_blocks_explicit_red_base_run_and_custom_thresholds(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    wf_dir = home / "workflows" / "bacmap"
    (wf_dir / "config").mkdir(parents=True)
    (wf_dir / "config" / "config.yaml").write_text(
        f"project_root: {str(home)!r}\n", encoding="utf-8"
    )
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)

    # Run 1: RED CheckM2 run
    tid_red = "a" * 32
    rd_red = run_results_dir(home, tid_red)
    (rd_red / "S1" / "report").mkdir(parents=True)
    (rd_red / "S1" / "report" / "S1_summary.json").write_text(
        json.dumps(
            {
                "sample": "S1",
                "qc_blocked": True,
                "genome_qc": {"status": "red", "label": "质控未通过", "blocks_downstream": True},
                "steps": {"checkm2": {"status": "ok", "completeness": 60.0, "contamination": 30.0}},
            }
        ),
        encoding="utf-8",
    )
    _insert_task_row(db, tid_red, task_type="analyze", state="succeeded")
    run_red = runs.create_run(
        workflow="bacmap",
        workflow_dir=wf_dir,
        strain_ids=["S1"],
        input_files=[],
        db_path=home / "runs.sqlite",
        task_id=tid_red,
    )

    # Run 2: newer GREEN run overwrites gom.sqlite index and flat results/S1 symlink
    tid_green = "b" * 32
    rd_green = run_results_dir(home, tid_green)
    (rd_green / "S1" / "report").mkdir(parents=True)
    (rd_green / "S1" / "report" / "S1_summary.json").write_text(
        json.dumps(
            {
                "sample": "S1",
                "genome_qc": {"status": "green", "label": "通过", "blocks_downstream": False},
                "steps": {"checkm2": {"status": "ok", "completeness": 99.5, "contamination": 0.4}},
            }
        ),
        encoding="utf-8",
    )
    _insert_task_row(db, tid_green, task_type="analyze", state="succeeded")
    runs.create_run(
        workflow="bacmap",
        workflow_dir=wf_dir,
        strain_ids=["S1"],
        input_files=[],
        db_path=home / "runs.sqlite",
        task_id=tid_green,
    )
    link_run_results(home, tid_green, ["S1"])
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S1",
            organism="Salmonella enterica",
            species="SEN",
            qc_status="green",
            checkm2_completeness=99.5,
            checkm2_contamination=0.4,
        )

    step_fn = getattr(eng._step_preflight_reanalyze, "__wrapped__", eng._step_preflight_reanalyze)

    # Explicit base_run_id pointing to historical RED run must be rejected
    pre_red = step_fn(
        {"home": str(home), "samples": ["S1"], "steps": ["mlst"], "base_run_id": run_red.run_id}
    )
    assert pre_red is not None and pre_red["ok"] is False
    assert "S1" in pre_red["failure_message"]

    # Custom tighter genome_qc threshold (95% min completeness) must block 92% sample
    (wf_dir / "config" / "config.local.yaml").write_text(
        "genome_qc:\n  yellow_min_completeness: 95.0\n  green_min_completeness: 98.0\n",
        encoding="utf-8",
    )
    (rd_green / "S2" / "qc").mkdir(parents=True)
    (rd_green / "S2" / "qc" / "checkm2.json").write_text(
        json.dumps({"status": "ok", "completeness": 92.0, "contamination": 1.0}),
        encoding="utf-8",
    )
    link_run_results(home, tid_green, ["S2"])
    pre_thresh = step_fn({"home": str(home), "samples": ["S2"], "steps": ["mlst"]})
    assert pre_thresh is not None and pre_thresh["ok"] is False
    assert "S2" in pre_thresh["failure_message"]


def test_w11_s08_3_stage0_pre_gate_aborts_cleanly_on_cancel_during_red_asm_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    deployed = home / "workflows" / "bacmap"
    (deployed / "config").mkdir(parents=True)
    (deployed / "config" / "config.yaml").write_text(
        f"project_root: {str(home)!r}\nthreads: 2\n", encoding="utf-8"
    )
    db = home / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    tid = "e" * 32
    _insert_task_row(db, tid, task_type="analyze", state="running", params={"samples": ["BAD1"]})
    run_dir = run_results_dir(home, tid)
    run_dir.mkdir(parents=True)

    class _FakeRunner:
        def run(self, targets: list[str], **_kw: Any) -> SimpleNamespace:
            if all(t.endswith("/qc/checkm2.json") for t in targets):
                p = run_dir / "BAD1" / "qc" / "checkm2.json"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(
                    json.dumps({"status": "ok", "completeness": 55.0, "contamination": 30.0})
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE tasks SET state = 'cancelled' WHERE task_id = ?", (tid,))
            return SimpleNamespace(returncode=-9, stdout="", stderr="killed")

    monkeypatch.setattr(eng, "_checkm2_gate_runtime_ready", lambda: True)
    early, passed, red = eng._run_checkm2_pre_gate(
        runner=_FakeRunner(),
        home=home,
        deployed=deployed,
        run_dir=run_dir,
        task_id=tid,
        params={"home": str(home), "task_id": tid, "samples": ["BAD1"]},
        pipeline_mods={"checkm2_qc"},
        compiled_cfg={},
        cfg={},
        cores=2,
        overrides={},
        env_overrides={},
    )
    assert early is not None and early.returncode != 0
    assert passed == []
    assert red == ["BAD1"]
    assert not (run_dir / "BAD1" / "report" / "BAD1_summary.json").exists()


# ---------------------------------------------------------------------------
# W11-S08-4: SPECIES_CONFLICT & SNV_ALERT carry task_id & Role.USER visibility
# ---------------------------------------------------------------------------


def test_w11_s08_4_ingest_gom_sets_task_id_on_species_conflict_and_snv_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    wf_dir = home / "workflows" / "bacmap"
    wf_dir.mkdir(parents=True)
    engine = _bare_engine(home)

    with UserService(home / "data" / "bacmap.sqlite") as users:
        alice = users.create("alice", "AlicePass123!", role=Role.USER)
        bob = users.create("bob", "BobPass1234!", role=Role.USER)
        alice_token = users.create_session(alice.user_id)
        bob_token = users.create_session(bob.user_id)

    tid = "f" * 32
    _insert_task_row(
        engine.db,
        tid,
        task_type="analyze",
        state="running",
        params={"samples": ["S_CONF"]},
        submitted_by="alice",
    )
    run_rec = runs.create_run(
        workflow="bacmap",
        workflow_dir=wf_dir,
        strain_ids=["S_CONF"],
        input_files=[],
        db_path=home / "runs.sqlite",
        task_id=tid,
    )

    conflict_summary = {
        "sample": "S_CONF",
        "steps": {
            "species": {
                "species": "Escherichia_coli",
                "confidence": "medium",
                "gside_mode": "marker+ani",
                "basis": ["ani"],
                "agreement": "1/2",
                "gside_raw": {
                    "mode": "marker+ani",
                    "verdict": {
                        "species": "Escherichia_coli",
                        "confidence": "medium",
                        "basis": ["ani"],
                        "agreement": "1/2",
                    },
                    "methods": {
                        "marker": {
                            "result": {"species": "Salmonella_enterica", "confidence": "high"}
                        },
                        "ani": {
                            "result": {
                                "species": "Escherichia_coli",
                                "confidence": "high",
                                "ani": 98.4,
                            }
                        },
                    },
                },
            }
        },
    }

    monkeypatch.setattr(
        "bacmap.workflow.snv_surveillance.ingest_sample_snv",
        lambda *_a, **_kw: {
            "indexed": True,
            "alerts": [
                {
                    "alert_id": "al-w11-1",
                    "sample_id": "S_CONF",
                    "neighbor_id": "S_PREV",
                    "species_code": "ECO",
                    "snps": 2,
                    "threshold": 10,
                    "snp_address": "1.1.1.1.1.1.1",
                }
            ],
        },
    )
    step_fn = getattr(eng._step_ingest_gom, "__wrapped__", eng._step_ingest_gom)
    step_fn(str(home), "S_CONF", run_rec.run_id, conflict_summary)
    eng._emit_genome_qc_alert(
        home,
        tid,
        "S_CONF",
        GenomeQcVerdict(
            status="yellow",
            label="存在风险",
            blocks_downstream=False,
            warning=True,
            completeness=92.0,
            contamination=12.0,
            reasons=["risk"],
        ),
    )

    task_evs = EventLog(engine.db).list(task_id=tid, limit=50)
    by_type = {ev.type: ev for ev in task_evs}
    assert EventType.SPECIES_CONFLICT in by_type
    assert EventType.SNV_ALERT in by_type
    assert by_type[EventType.SPECIES_CONFLICT].task_id == tid
    assert by_type[EventType.SNV_ALERT].task_id == tid

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    app = create_app(engine)
    alice_client = TestClient(
        app, base_url="http://127.0.0.1:8800", cookies={"bacmap_session": alice_token}
    )
    resp_alice = alice_client.get("/api/v1/events?after=0&limit=50")
    assert resp_alice.status_code == 200
    alice_types = {item["type"] for item in resp_alice.json()["events"]}
    assert {"species.conflict", "snv.alert", "genome.qc_alert"}.issubset(alice_types)

    # Tenant isolation: another Role.USER (bob) must NOT see alice's D2 alerts
    bob_client = TestClient(
        app, base_url="http://127.0.0.1:8800", cookies={"bacmap_session": bob_token}
    )
    resp_bob = bob_client.get("/api/v1/events?after=0&limit=50")
    assert resp_bob.status_code == 200
    bob_types = {item["type"] for item in resp_bob.json()["events"]}
    assert "species.conflict" not in bob_types
    assert "snv.alert" not in bob_types

    # When no runs.sqlite row exists for run-orphan, SNV_ALERT still records cleanly with task_id=None
    bare_home = tmp_path / "no-tasks-home"
    bare_home.mkdir()
    step_fn(str(bare_home), "S_CONF", "run-orphan", conflict_summary)
    bare_events = EventLog(bare_home / "tasks.sqlite").list(after=0, limit=50)
    bare_snv = [e for e in bare_events if e.type == EventType.SNV_ALERT]
    assert len(bare_snv) == 1
    assert bare_snv[0].task_id is None


# ---------------------------------------------------------------------------
# W11-S08-5: Hot-path N+1 SQLite/scan elimination & recovery workflow_id lookup
# ---------------------------------------------------------------------------


def test_w11_s08_5_reconcile_running_progress_and_recovery_batching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    engine = _bare_engine(home)

    for i in range(60):
        _insert_task_row(
            engine.db,
            f"{i:032x}",
            task_type="analyze",
            state="succeeded",
            finished_at="2026-01-01T00:10:00+00:00",
        )
    running_ids = [f"f{i:031x}" for i in range(25)]
    for tid in running_ids:
        _insert_task_row(
            engine.db, tid, task_type="analyze", state="running", current_step="pipeline"
        )

    connect_count = 0
    median_scans = 0
    orig_connect = sqlite3.connect
    orig_median = prog_mod._median_duration

    def _counting_connect(*a: Any, **kw: Any) -> Any:
        nonlocal connect_count
        connect_count += 1
        return orig_connect(*a, **kw)

    def _counting_median(*a: Any, **kw: Any) -> Any:
        nonlocal median_scans
        median_scans += 1
        return orig_median(*a, **kw)

    # Mark first running task as finished in DBOS; rest stay PENDING
    done_tid = running_ids[0]

    class _Handle:
        def __init__(self, wid: str) -> None:
            self._wid = wid

        def get_status(self) -> Any:
            return SimpleNamespace(status="SUCCESS" if self._wid == done_tid else "PENDING")

        def get_result(self) -> dict[str, Any]:
            return {"status": "SUCCEEDED", "message": "all good"}

    monkeypatch.setattr(te.sqlite3, "connect", _counting_connect)
    monkeypatch.setattr(prog_mod, "_median_duration", _counting_median)
    monkeypatch.setattr(te.DBOS, "retrieve_workflow", lambda wid: _Handle(str(wid)))

    states = engine.count_states()
    assert states["running"] == 24
    assert states["succeeded"] == 61
    # 1 read in _reconcile_running + 1 tx to transition done_tid + 1 read in count_states
    assert connect_count <= 4
    assert median_scans == 0

    # _progress._record with notify=False must skip _median_duration under write lock
    median_scans = 0
    for step in ("species", "assembly", "mlst", "amr"):
        _progress.record_step_result(
            home, running_ids[1], step, subject="S1", result={}, notify=False
        )
    assert median_scans == 0

    # recovery.reconcile_stuck_tasks: 1 dbos.sqlite connect + honors custom workflow_id
    dbos_db = home / "dbos.sqlite"
    with sqlite3.connect(dbos_db) as dconn:
        dconn.execute("CREATE TABLE workflow_status (workflow_uuid TEXT PRIMARY KEY, status TEXT)")
        dconn.execute("INSERT INTO workflow_status VALUES ('custom-wf-uuid', 'PENDING')")
        for tid in running_ids[1:]:
            dconn.execute("INSERT INTO workflow_status VALUES (?, 'PENDING')", (tid,))
    tid_custom = "a" * 32
    _insert_task_row(
        engine.db, tid_custom, task_type="analyze", state="running", workflow_id="custom-wf-uuid"
    )
    tid_dead = "b" * 32
    _insert_task_row(
        engine.db, tid_dead, task_type="analyze", state="running", workflow_id="missing-wf-uuid"
    )

    dbos_connects = 0

    def _counting_rec_connect(path: Any, *a: Any, **kw: Any) -> Any:
        nonlocal dbos_connects
        if "dbos.sqlite" in str(path):
            dbos_connects += 1
        return orig_connect(path, *a, **kw)

    monkeypatch.setattr(recovery.sqlite3, "connect", _counting_rec_connect)
    reconciled = recovery.reconcile_stuck_tasks(home, dbos_db=dbos_db)
    assert dbos_connects == 1
    assert reconciled == [tid_dead]
    assert tid_custom not in reconciled

# ===========================================================================
# Slice S09
# ===========================================================================

class _PlanEngineStub:
    """Minimal TaskEngine implementation for PlanService tests."""

    def __init__(self) -> None:
        self.submitted: list[tuple[TaskType, dict[str, Any], str, TaskId | None]] = []

    def submit(
        self,
        task_type: TaskType,
        params: BaseModel | dict[str, Any],
        submitted_by: str,
        *,
        task_id: TaskId | None = None,
    ) -> TaskId:
        payload = params.model_dump() if isinstance(params, BaseModel) else dict(params)
        self.submitted.append((task_type, payload, submitted_by, task_id))
        return task_id or TaskId("0" * 32)

    def status(self, task_id: TaskId) -> TaskStatus:
        return TaskStatus(task_id=task_id, state=TaskState.PENDING)

    def resolve_task_id(self, prefix: str) -> TaskId:
        return TaskId(prefix)

    def cancel(self, task_id: TaskId) -> None:
        _ = task_id

    def approve(self, task_id: TaskId, approval: Approval) -> None:
        _ = (task_id, approval)


def _theme_zip(
    theme_id: str,
    css: str | None = None,
    *,
    name: str = "Theme",
) -> bytes:
    manifest = {
        "schema": "bacmap.theme/1",
        "id": theme_id,
        "name": name,
        "color_scheme": "dark",
    }
    body = css if css is not None else f':root[data-theme="{theme_id}"] {{ --bg: #000; }}\n'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("theme.json", json.dumps(manifest))
        zf.writestr("theme.css", body)
    return buf.getvalue()


def _valid_salmonella_summary() -> dict[str, Any]:
    return {
        "sample": "SAM-001",
        "steps": {
            "species": {"verdict": "Salmonella"},
            "mlst": (
                "FILE\tSCHEME\tST\taroC\tdnaN\themD\thisD\tpurE\tsucA\tthrA\n"
                "contigs\tsalmonella_2\t19\t2\t7\t12\t9\t5\t9\t3"
            ),
            "serotype": {"sistr": "Typhimurium"},
            "amr": {"abricate_card": [{"GENE": "tet(A)"}]},
        },
    }


# ---------------------------------------------------------------------------
# W11-S09-1: PlanService fingerprinting detects newly-created files + catches yaml.YAMLError
# ---------------------------------------------------------------------------


def test_w11_s09_1_plan_confirm_rejects_post_create_pipeline_and_input_additions(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    svc = PlanService(_PlanEngineStub(), home / "tasks.sqlite")

    # 1. Implicit default pipeline: _default.json created after create() -> Conflict
    rec1 = svc.create([AnalyzeParams(samples=["S1"])], "default pipeline", "agent")
    assert rec1.inputs == {}
    pdir = home / "config" / "pipelines"
    pdir.mkdir(parents=True)
    (pdir / "evil.yaml").write_text(
        "schema: bacmap.pipeline/1\nname: evil\nnodes: []\n", encoding="utf-8"
    )
    (pdir / "_default.json").write_text(json.dumps({"default": "evil"}), encoding="utf-8")
    with pytest.raises(Conflict):
        svc.confirm(rec1.plan_id, rec1.version, rec1.plan_hash, "admin")

    # 2. Built-in pipeline shadowed by local <name>.yaml created after create() -> Conflict
    rec2 = svc.create([AnalyzeParams(samples=["S1"], pipeline="full")], "builtin full", "agent")
    (pdir / "full.yaml").write_text(
        "schema: bacmap.pipeline/1\nname: full\nnodes: []\n", encoding="utf-8"
    )
    with pytest.raises(Conflict):
        svc.confirm(rec2.plan_id, rec2.version, rec2.plan_hash, "admin")

    # 3. Custom rule .smk added after create() for custom pipeline -> Conflict
    (pdir / "custom_late.yaml").write_text(
        "schema: bacmap.pipeline/1\nname: custom_late\nnodes:\n"
        "  - id: n1\n    module: custom:late\n",
        encoding="utf-8",
    )
    rec3 = svc.create(
        [AnalyzeParams(samples=["S1"], pipeline="custom_late")], "custom", "agent"
    )
    cr = home / "workflows" / "custom_rules"
    cr.mkdir(parents=True)
    (cr / "late.smk").write_text("rule late:\n    shell: 'true'\n", encoding="utf-8")
    with pytest.raises(Conflict):
        svc.confirm(rec3.plan_id, rec3.version, rec3.plan_hash, "admin")

    # 4. Local gaxis source created after create() -> Conflict
    paper = home / "late_paper.pdf"
    rec4 = svc.create(
        [ResearchParams(analysis="gaxis", gaxis_action="ingest", source=str(paper))],
        "ingest",
        "agent",
    )
    paper.write_bytes(b"%PDF-1.4")
    with pytest.raises(Conflict):
        svc.confirm(rec4.plan_id, rec4.version, rec4.plan_hash, "admin")

    # 5. Unchanged plan still confirms normally
    rec_ok = svc.create([AnalyzeParams(samples=["S1"], pipeline="full")], "unchanged", "agent")
    confirmed = svc.confirm(rec_ok.plan_id, rec_ok.version, rec_ok.plan_hash, "admin")
    assert confirmed.state.value == "submitted"


def test_w11_s09_1_custom_pipeline_malformed_yaml_does_not_crash_with_yaml_error(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    svc = PlanService(_PlanEngineStub(), home / "tasks.sqlite")

    bad_yaml = home / "broken.yaml"
    bad_yaml.write_text("modules: [\nunclosed: {", encoding="utf-8")
    rec = svc.create(
        [AnalyzeParams(samples=["S1"], pipeline=str(bad_yaml))], "broken yaml", "agent"
    )
    assert str(bad_yaml) in rec.inputs

    # Malformed custom .module.yaml must also not raise unhandled yaml.YAMLError
    pdir = home / "config" / "pipelines"
    pdir.mkdir(parents=True)
    (pdir / "with_bad_mod.yaml").write_text(
        "schema: bacmap.pipeline/1\nname: with_bad_mod\nnodes:\n"
        "  - id: n1\n    module: custom:badmod\n",
        encoding="utf-8",
    )
    cr = home / "workflows" / "custom_rules"
    cr.mkdir(parents=True)
    (cr / "badmod.module.yaml").write_text("rule_file: [\nunclosed", encoding="utf-8")
    rec2 = svc.create(
        [AnalyzeParams(samples=["S1"], pipeline="with_bad_mod")], "bad mod", "agent"
    )
    assert str((cr / "badmod.module.yaml").resolve()) in rec2.inputs


# ---------------------------------------------------------------------------
# W11-S09-2: ThemeService symlink/bounds/UTF-8/Conflict + theme_css depth/keyframes/URL
# ---------------------------------------------------------------------------


def test_w11_s09_2_theme_service_enforces_symlink_confinement_bounds_utf8_and_conflict(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    svc = ThemeService(home)

    # Valid theme still installs/lists/reads cleanly
    svc.install(_theme_zip("good-theme", name="Good"))
    assert [item.id for item in svc.list()] == ["good-theme"]
    assert "good-theme" in svc.read_css("good-theme")

    # 1. Symlinked theme.css outside themes/ rejected by css_path(), read_css(), list()
    outside_css = tmp_path / "outside.css"
    outside_css.write_text(':root[data-theme="evil"] { --k: "secret"; }\n', encoding="utf-8")
    evil_dir = home / "themes" / "evil"
    evil_dir.mkdir(parents=True)
    (evil_dir / "theme.json").write_text(
        json.dumps({"schema": "bacmap.theme/1", "id": "evil", "name": "Evil"}),
        encoding="utf-8",
    )
    (evil_dir / "theme.css").symlink_to(outside_css)
    with pytest.raises(NotFound):
        svc.css_path("evil")
    with pytest.raises(NotFound):
        svc.read_css("evil")
    assert all(item.id != "evil" for item in svc.list())

    # 2. Symlinked theme directory rejected by get(), css_path(), read_css(), delete()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "theme.json").write_text(
        json.dumps({"schema": "bacmap.theme/1", "id": "symdir", "name": "Sym"}),
        encoding="utf-8",
    )
    (outside_dir / "theme.css").write_text(
        ':root[data-theme="symdir"] { color: red; }\n', encoding="utf-8"
    )
    (home / "themes" / "symdir").symlink_to(outside_dir)
    assert svc.get("symdir") is None
    with pytest.raises(NotFound):
        svc.css_path("symdir")
    with pytest.raises(NotFound):
        svc.delete("symdir")
    assert outside_dir.is_dir()  # target outside themes/ was never deleted

    # 3. Mismatched manifest.id rejected by get()
    mismatch_dir = home / "themes" / "alias-a"
    mismatch_dir.mkdir(parents=True)
    (mismatch_dir / "theme.json").write_text(
        json.dumps({"schema": "bacmap.theme/1", "id": "other-b", "name": "M"}),
        encoding="utf-8",
    )
    assert svc.get("alias-a") is None

    # 4. Non-UTF-8 theme.css does not crash list() and raises ValidationFailed on read_css()
    corrupt_dir = home / "themes" / "corrupt"
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "theme.json").write_text(
        json.dumps({"schema": "bacmap.theme/1", "id": "corrupt", "name": "Corrupt"}),
        encoding="utf-8",
    )
    (corrupt_dir / "theme.css").write_bytes(b"\xff\xfe\x00invalid")
    listed = svc.list()
    assert [item.id for item in listed] == ["good-theme"]
    with pytest.raises(ValidationFailed):
        svc.read_css("corrupt")

    # 5. Oversized theme.css on disk rejected before full read
    big_dir = home / "themes" / "oversize"
    big_dir.mkdir(parents=True)
    (big_dir / "theme.json").write_text(
        json.dumps({"schema": "bacmap.theme/1", "id": "oversize", "name": "Big"}),
        encoding="utf-8",
    )
    (big_dir / "theme.css").write_bytes(b" " * (MAX_CSS_BYTES + 1024))
    with pytest.raises(ValidationFailed):
        svc.read_css("oversize")
    assert [item.id for item in svc.list()] == ["good-theme"]

    # 6. Dangling symlink at install target raises Conflict (not ValidationFailed)
    (home / "themes" / "dangling").symlink_to(tmp_path / "does-not-exist")
    with pytest.raises(Conflict):
        svc.install(_theme_zip("dangling", name="D"))


def test_w11_s09_2_theme_css_blocks_recursion_dos_keyframes_prelude_and_escaped_bad_text() -> None:
    nested_media = "@media all{" * 1200 + ':root[data-theme="ocean"]{color:red}' + "}" * 1200
    with pytest.raises(ValidationFailed):
        validate_theme_css(nested_media, "ocean")

    nested_calc = (
        ':root[data-theme="ocean"]{width:' + "calc(" * 1200 + "1px" + ")" * 1200 + "}"
    )
    with pytest.raises(ValidationFailed):
        validate_theme_css(nested_calc, "ocean")

    with pytest.raises(ValidationFailed):
        validate_theme_css(
            "@keyframes ocean-x url(https://evil.example/a) { from { opacity: 0; } }",
            "ocean",
        )

    with pytest.raises(ValidationFailed):
        validate_theme_css(
            ':root[data-theme="ocean"] { '
            'background: url("data:text/html,\\6a avascript:alert(1)"); }',
            "ocean",
        )

    # Valid @keyframes and data: URL still pass
    validate_theme_css(
        '@keyframes ocean-fade { from { opacity: 0; } to { opacity: 1; } }\n'
        ':root[data-theme="ocean"] { '
        'background: url("data:image/svg+xml;base64,PHN2Zy8+"); }',
        "ocean",
    )


# ---------------------------------------------------------------------------
# W11-S09-3: gates.py nested D4 PII, whitespace checks, citation normalization/bypass, red QC
# ---------------------------------------------------------------------------


def test_w11_s09_3_gates_baseline_citation_and_red_qc_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)

    # 1. Nested D4 PII + top-level D4 + whitespace required fields rejected
    res_base = gates.evaluate_baseline_release(
        {
            "strains": [
                {
                    "strain_id": "S1",
                    "patient_id": "P-999",
                    "features": {
                        "species": "Salmonella enterica",
                        "isolation_date": "   ",
                        "sample_source": " \t ",
                        "province": "   ",
                        "extra": {
                            "nested": [
                                {"patient_name": "Zhang San", "patient_phone": "13800138000"}
                            ]
                        },
                    },
                }
            ]
        }
    )
    assert res_base.verdict == gates.GateVerdict.REJECT
    problems = res_base.details["problems"]
    assert any(p.startswith("d4_leak:S1:") for p in problems)
    assert any("patient_id" in p and "patient_name" in p and "patient_phone" in p for p in problems)
    assert "isolation_date:S1" in problems
    assert "sample_source:S1" in problems
    assert "region:S1" in problems

    # Clean non-v2 candidate still passes
    res_clean = gates.evaluate_baseline_release(
        {
            "strains": [
                {
                    "strain_id": "S1",
                    "features": {
                        "species": "Salmonella enterica",
                        "isolation_date": "2026-01-01",
                        "sample_source": "stool",
                        "province": "Guangdong",
                    },
                }
            ]
        }
    )
    assert res_clean.verdict == gates.GateVerdict.PASS

    # 2. Citation gate catches space/multi-space/9-digit PMIDs, normalizes DOI/PMID prefixes,
    #    ignores 1-3 digit list indices, and fails closed on non-dict payload
    for draft, expected_id in (
        ("See PMID 12345678.", "12345678"),
        ("See PMID:  12345678.", "12345678"),
        ("See [123456789].", "123456789"),
    ):
        rc = gates.evaluate_citation({"draft": draft, "known_citations": []})
        assert rc.verdict == gates.GateVerdict.REJECT
        assert expected_id in rc.details["unknown"]

    r_ok = gates.evaluate_citation(
        {
            "draft": "Item [1]: see 10.1128/JCM.00123-23, doi:10.1093/jac/dkx1 and PMID 12345678.",
            "known_citations": [
                "https://doi.org/10.1128/JCM.00123-23",
                "doi:10.1093/JAC/dkx1",
                "[PMID:12345678]",
            ],
        }
    )
    assert r_ok.verdict == gates.GateVerdict.PASS

    bad_payload: Any = "not-a-dict"
    r_bad = gates.evaluate_citation(bad_payload)
    assert r_bad.verdict == gates.GateVerdict.REJECT
    assert r_bad.details["reason"] == "malformed_payload"

    # 3. Red genome_qc without 'label' is rejected as genome_qc_red
    summary_red = _valid_salmonella_summary()
    summary_red["genome_qc"] = {"status": "red", "completeness": 55.0, "contamination": 40.0}
    r_red = gates.evaluate_analysis_claims("", summary_red, "SAM-001")
    assert r_red.verdict == gates.GateVerdict.REJECT
    assert r_red.details["reason"] == "genome_qc_red"


# ---------------------------------------------------------------------------
# W11-S09-4: reanalyze blocks red CheckM2 QC base runs & reuses 1 tasks.sqlite connection
# ---------------------------------------------------------------------------


def test_w11_s09_4_reanalyze_blocks_red_qc_base_run_and_reuses_single_sqlite_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs_store, "probe_tool_versions", lambda _tools: {})
    monkeypatch.setattr(runs_store, "_workflow_git", lambda _dir: ("test", False))
    home = tmp_path / "home"
    home.mkdir()
    refs_dir = tmp_path / "refs"
    refs_dir.mkdir()
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    now = datetime.now(UTC)
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        for i in range(15):
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at) VALUES (?, 'analyze', 'failed', '{}', 'alice', ?, ?)",
                (f"fail-{i:02d}", now.isoformat(), now.isoformat()),
            )
        for tid in ("base-red-summary", "base-red-checkm2", "base-green"):
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at) VALUES (?, 'analyze', 'succeeded', '{}', 'alice', ?, ?)",
                (tid, now.isoformat(), now.isoformat()),
            )

    wf_dir = home / "wf"
    wf_dir.mkdir(parents=True)
    base_t = now - timedelta(minutes=30)
    rec_red = runs_store.create_run(
        "analyze",
        wf_dir,
        ["S_RED"],
        db_path=home / "runs.sqlite",
        task_id="base-red-summary",
        refs_dir=refs_dir,
        started_at=base_t,
    )
    for i in range(15):
        runs_store.create_run(
            "analyze",
            wf_dir,
            ["S_RED"],
            db_path=home / "runs.sqlite",
            task_id=f"fail-{i:02d}",
            refs_dir=refs_dir,
            started_at=base_t + timedelta(minutes=i + 1),
        )
    rec_red_cm2 = runs_store.create_run(
        "analyze",
        wf_dir,
        ["S_CM2"],
        db_path=home / "runs.sqlite",
        task_id="base-red-checkm2",
        refs_dir=refs_dir,
        started_at=base_t,
    )
    rec_green = runs_store.create_run(
        "analyze",
        wf_dir,
        ["S_OK"],
        db_path=home / "runs.sqlite",
        task_id="base-green",
        refs_dir=refs_dir,
        started_at=base_t,
    )

    # 1. Base run with red summary
    rd_red = home / "results" / "runs" / "base-red-summary"
    (rd_red / "S_RED" / "report").mkdir(parents=True)
    (rd_red / "S_RED" / "typing").mkdir(parents=True)
    (rd_red / "S_RED" / "typing" / "mlst.json").write_text("{}", encoding="utf-8")
    (rd_red / "S_RED" / "report" / "S_RED_summary.json").write_text(
        json.dumps(
            {
                "sample": "S_RED",
                "qc_blocked": True,
                "genome_qc": {"status": "red", "completeness": 62.0, "contamination": 35.0},
                "steps": {},
            }
        ),
        encoding="utf-8",
    )

    # 2. Base run with red checkm2.json only (no summary)
    rd_cm2 = home / "results" / "runs" / "base-red-checkm2"
    (rd_cm2 / "S_CM2" / "qc").mkdir(parents=True)
    (rd_cm2 / "S_CM2" / "qc" / "checkm2.json").write_text(
        json.dumps({"completeness": 70.0, "contamination": 25.0}),
        encoding="utf-8",
    )

    # 3. Clean green base run
    rd_ok = home / "results" / "runs" / "base-green"
    (rd_ok / "S_OK" / "report").mkdir(parents=True)
    (rd_ok / "S_OK" / "typing").mkdir(parents=True)
    (rd_ok / "S_OK" / "typing" / "mlst.json").write_text("{}", encoding="utf-8")
    (rd_ok / "S_OK" / "report" / "S_OK_summary.json").write_text(
        json.dumps(
            {
                "sample": "S_OK",
                "genome_qc": {
                    "status": "green",
                    "label": "通过",
                    "completeness": 99.0,
                    "contamination": 0.5,
                },
                "steps": {},
            }
        ),
        encoding="utf-8",
    )

    # resolve_base_run must open at most 1 tasks.sqlite connection across 16 candidates
    tasks_connects = 0
    orig_connect = sqlite3.connect

    def _counting_connect(*args: Any, **kwargs: Any) -> Any:
        nonlocal tasks_connects
        if args and "tasks.sqlite" in str(args[0]):
            tasks_connects += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(reanalyze.sqlite3, "connect", _counting_connect)
    resolved = reanalyze.resolve_base_run(home, ["S_RED"])
    assert resolved["run_id"] == rec_red.run_id
    assert tasks_connects == 1

    # prepare_reanalysis rejects explicit red-QC base run (summary and checkm2.json)
    with pytest.raises(reanalyze.ReanalyzeError, match="CheckM2"):
        reanalyze.prepare_reanalysis(
            home, ["S_RED"], ["mlst"], "new-reanalyze-1", base_run_id=rec_red.run_id
        )
    assert not (home / "results" / "runs" / "new-reanalyze-1").exists()

    with pytest.raises(reanalyze.ReanalyzeError, match="CheckM2"):
        reanalyze.prepare_reanalysis(
            home, ["S_CM2"], ["mlst"], "new-reanalyze-2", base_run_id=rec_red_cm2.run_id
        )
    assert not (home / "results" / "runs" / "new-reanalyze-2").exists()

    # Green base run still succeeds
    prepared_ok = reanalyze.prepare_reanalysis(
        home, ["S_OK"], ["mlst"], "new-reanalyze-ok", base_run_id=rec_green.run_id
    )
    assert prepared_ok["base"]["run_id"] == rec_green.run_id


# ---------------------------------------------------------------------------
# W11-S09-5: dag_engine intra-task D2 artifact reuse + dag_runner resource/inspect hardening
# ---------------------------------------------------------------------------


def test_w11_s09_5_dag_engine_allows_intra_task_d2_output_after_d3_shared_hash(
    tmp_path: Path,
) -> None:
    class _P(BaseModel):
        tag: str = "x"

    @operator(
        name="test.w11s09_prod",
        version="1.0",
        doc="prod",
        inputs={},
        outputs={"t": PortType.TABLE},
        params=_P,
        data_class=1,
        determinism="deterministic",
    )
    def _prod(_ctx: Any) -> dict[str, Any]:
        return {"t": {"empty": True}}

    @operator(
        name="test.w11s09_cons",
        version="1.0",
        doc="cons",
        inputs={"t": PortType.TABLE},
        outputs={"out": PortType.TABLE},
        params=_P,
        data_class=1,
        determinism="deterministic",
    )
    def _cons(ctx: Any) -> dict[str, Any]:
        return {"out": {"got": ctx.inputs["t"]}}

    try:
        # 1. D3 task produces content hash {"empty": True} -> dag_artifacts.data_class = 3
        r_d3 = dag_engine.run_dag(
            {
                "home": str(tmp_path),
                "task_id": "t_d3_shared",
                "dag": {
                    "schema": "bacmap.research.dag/1",
                    "data_class": 3,
                    "nodes": [
                        {"id": "n1", "op": "test.w11s09_prod@1.0", "params": {"tag": "d3"}}
                    ],
                },
            }
        )
        assert r_d3["status"] == "SUCCEEDED"

        # 2. Legitimate D2 multi-node DAG producing same content hash in n1 must succeed in n2
        r_d2 = dag_engine.run_dag(
            {
                "home": str(tmp_path),
                "task_id": "t_d2_multi",
                "dag": {
                    "schema": "bacmap.research.dag/1",
                    "data_class": 2,
                    "nodes": [
                        {"id": "n1", "op": "test.w11s09_prod@1.0", "params": {"tag": "d2"}},
                        {
                            "id": "n2",
                            "op": "test.w11s09_cons@1.0",
                            "params": {"tag": "d2"},
                            "inputs": {"t": "n1.t"},
                        },
                    ],
                },
            }
        )
        assert r_d2["status"] == "SUCCEEDED", r_d2

        # Global artifact data_class must stay 3 (never downgraded)
        with DagStore(tmp_path) as store:
            aid = store.node_outputs("t_d3_shared", "n1")["t"]
            assert store.artifact_data_class(aid) == 3

        # 3. Direct cross-task injection of D3 artifact into an unrelated D2 task must STILL fail
        with DagStore(tmp_path) as store:
            store.ensure_run("t_d2_inject", "h_inj", 2)
        r_inj = dag_engine.execute_node(
            {
                "home": str(tmp_path),
                "task_id": "t_d2_inject",
                "node_id": "n2",
                "op": "test.w11s09_cons@1.0",
                "params": {"tag": "inj"},
                "inputs": {"t": aid},
                "data_class": 2,
            }
        )
        assert r_inj["status"] == "failed"
        assert "data class violation" in str(r_inj.get("error", ""))
    finally:
        unregister("test.w11s09_prod@1.0")
        unregister("test.w11s09_cons@1.0")


def test_w11_s09_5_dag_runner_build_formats_fractional_limits_and_surfaces_inspect_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dag_runner.shutil, "which", lambda _n: "/usr/bin/podman")
    captured_cmds: list[list[str]] = []
    inspect_rc = 0
    inspect_out = "sha256:" + "a" * 64
    inspect_err = ""

    def _fake_run(cmd: list[str], **_kw: Any) -> Any:
        captured_cmds.append(list(cmd))

        class _P:
            returncode = 0 if cmd[:2] == ["podman", "build"] else inspect_rc
            stdout = "" if cmd[:2] == ["podman", "build"] else inspect_out
            stderr = "" if cmd[:2] == ["podman", "build"] else inspect_err

        return _P()

    monkeypatch.setattr(dag_runner.subprocess, "run", _fake_run)

    # 1. Fractional <1 and >1 limits must never truncate to 0g/0
    res_frac = dag_runner.run_sandbox(
        SandboxRequest(
            kind="build",
            workspace=tmp_path,
            dockerfile="FROM scratch\n",
            tag="bacmap-env:frac01",
            cpu=0.5,
            mem_gb=0.5,
        )
    )
    assert res_frac.returncode == 0
    build_cmd = captured_cmds[-2]
    assert "--memory=512m" in build_cmd
    assert "--cpus=0.5" in build_cmd
    assert "--memory=0g" not in build_cmd
    assert "--cpus=0" not in build_cmd

    # 2. Integer limits preserve --memory=8g and --cpus=2
    res_int = dag_runner.run_sandbox(
        SandboxRequest(
            kind="build",
            workspace=tmp_path,
            dockerfile="FROM scratch\n",
            tag="bacmap-env:int01",
            cpu=2,
            mem_gb=8,
        )
    )
    assert res_int.returncode == 0
    assert "--memory=8g" in captured_cmds[-2]
    assert "--cpus=2" in captured_cmds[-2]

    # 3. Non-finite / bool limits return structured error (no OverflowError)
    for bad_cpu, bad_mem in ((float("inf"), 2.0), (2.0, float("nan")), (True, 2.0)):
        res_bad = dag_runner.run_sandbox(
            SandboxRequest(
                kind="build",
                workspace=tmp_path,
                dockerfile="FROM scratch\n",
                tag="bacmap-env:bad01",
                cpu=bad_cpu,
                mem_gb=bad_mem,
            )
        )
        assert res_bad.returncode == -1
        assert "resource limit" in res_bad.stderr.lower() or "invalid" in res_bad.stderr.lower()

    # 4. Non-zero podman image inspect must fail and surface stderr
    inspect_rc = 125
    inspect_out = ""
    inspect_err = "image vanished during inspect"
    res_insp = dag_runner.run_sandbox(
        SandboxRequest(
            kind="build",
            workspace=tmp_path,
            dockerfile="FROM scratch\n",
            tag="bacmap-env:insp01",
            cpu=1,
            mem_gb=1,
        )
    )
    assert res_insp.returncode == 125
    assert "image vanished during inspect" in res_insp.stderr
