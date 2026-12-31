"""Wave 5 Batch 5E regression tests: CLI, TUI, Bio Tools, Task Helpers & Store Ordering."""

from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bacmap.interfaces.cli import console as cli_console
from bacmap.interfaces.cli import imports_cmd, quickwin, terminal, wetlab
from bacmap.interfaces.tui.app import BacmapTUI
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.ordering import sort_dicts
from bacmap.store.specimens import validate_specimen_id
from bacmap.tasks import progress as task_progress
from bacmap.tasks.engine import _outcomes, step_watch, task_engine
from bacmap.tasks.engine.dbos_engine import shutdown_dbos
from bacmap.tasks.engine.task_engine import DbosTaskEngine
from bacmap.tasks.spec import TaskState, TaskType
from bacmap.tools import cli as tools_cli
from bacmap.tools._common import _validate_sample_id
from bacmap.tools._scripts._common import validate_sample_name

# ---------------------------------------------------------------------------
# W5-S5-1 (P1): safe_print_json / JSON output with DEL & C1 control characters
# ---------------------------------------------------------------------------


def test_w5_s5_1_safe_print_json_preserves_valid_json_with_c1_and_del() -> None:
    payload = {"note": "don\x92t", "nel": "\x85", "del": "\x7f"}
    buf = io.StringIO()
    terminal.safe_print_json(payload, file=buf)
    rendered = buf.getvalue()
    # Must neutralize raw control bytes while remaining 100% valid RFC 8259 JSON
    assert "\x7f" not in rendered
    assert "\x85" not in rendered
    assert "\x92" not in rendered
    assert json.loads(rendered) == payload


# ---------------------------------------------------------------------------
# W5-S5-2 (P1): store.ordering.sort_dicts must use mapped field name (st -> sts)
# ---------------------------------------------------------------------------


def test_w5_s5_2_sort_dicts_uses_mapped_target_field_name() -> None:
    rows = [
        {"isolate_id": "ISO-1", "sts": ["ST99"], "serotypes": ["Typhimurium"]},
        {"isolate_id": "ISO-2", "sts": ["ST11"], "serotypes": ["Enteritidis"]},
    ]
    fields = {"isolate_id": "isolate_id", "st": "sts", "serotype": "serotypes"}
    by_st = sort_dicts(rows, fields, "st", "asc", tiebreak="isolate_id", default="isolate_id")
    assert [r["isolate_id"] for r in by_st] == ["ISO-2", "ISO-1"]
    by_sero = sort_dicts(
        rows, fields, "serotype", "asc", tiebreak="isolate_id", default="isolate_id"
    )
    assert [r["isolate_id"] for r in by_sero] == ["ISO-2", "ISO-1"]


# ---------------------------------------------------------------------------
# W5-S5-3 (P1): StepWatcher must not permanently suppress regenerated reanalyze files
# ---------------------------------------------------------------------------


def test_w5_s5_3_step_watcher_emits_event_after_reanalyze_overwrites_old_artifact(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    run_dir = tmp_path / "run"
    sp = run_dir / "S1" / "species" / "species_id.json"
    sp.parent.mkdir(parents=True)
    sp.write_text(json.dumps({"species": "Old"}), encoding="utf-8")
    now = time.time()
    os.utime(sp, (now - 100, now - 100))

    watcher = step_watch.StepWatcher(home, "task-1", run_dir, ["S1"], since=now)
    # First poll before Snakemake overwrites the old artifact
    assert watcher.scan() == 0

    # Snakemake now regenerates the artifact with a newer mtime
    sp.write_text(json.dumps({"species": "Salmonella enterica"}), encoding="utf-8")
    os.utime(sp, (now + 5, now + 5))
    assert watcher.scan(force=True) == 1


# ---------------------------------------------------------------------------
# W5-S5-4 (P1): sample/specimen ID validators reject ., .., leading -, trailing \n
# ---------------------------------------------------------------------------


def test_w5_s5_4_sample_and_specimen_validators_reject_traversal_flags_and_newlines() -> None:
    for bad in (".", "..", "S1\n", "-rf"):
        with pytest.raises(ValueError):
            validate_sample_name(bad)
    assert _validate_sample_id("S1\n") is False
    assert validate_specimen_id("A01\n") is False


# ---------------------------------------------------------------------------
# W5-S5-5 (P1): bacmap imports prune resolves relative --home & fixes dry-run msg
# ---------------------------------------------------------------------------


def test_w5_s5_5_imports_prune_resolves_relative_home_and_reports_real_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    db = home / "data" / "bacmap.sqlite"
    db.parent.mkdir(parents=True)
    with ImportJobService(db) as svc:
        job_id = "imp-test-1"
        job_dir = (home / "imports" / job_id).resolve()
        job_dir.mkdir(parents=True)
        uploaded = job_dir / "data.csv"
        uploaded.write_text("strain_id\nS1\n", encoding="utf-8")
        svc.create(
            job_id=job_id,
            filename="data.csv",
            file_sha256="0" * 64,
            file_path=uploaded,
            created_by="u1",
            sheet_args={},
            summary={},
            errors=[],
        )
        old_ts = (datetime.now(UTC) - timedelta(days=45)).isoformat()
        with sqlite3.connect(db) as con:
            con.execute(
                "UPDATE import_jobs SET status = 'rejected', created_at = ?, updated_at = ? WHERE job_id = ?",
                (old_ts, old_ts, job_id),
            )

    monkeypatch.chdir(tmp_path)
    imports_cmd.run_prune(
        argparse.Namespace(home="home", days=30, dry_run=False, json=False)
    )
    out = capsys.readouterr().out
    assert not job_dir.exists()
    assert "dry-run" not in out.lower()


# ---------------------------------------------------------------------------
# W5-S5-6 (P1) & W5-S5-9 (P2): TUI /approve <prefix> resolves full ID & bare "/" safe
# ---------------------------------------------------------------------------


def test_w5_s5_6_and_9_tui_approve_prefix_resolution_and_bare_slash_no_crash(
    tmp_path: Path,
) -> None:
    engine = DbosTaskEngine(tmp_path)
    tid = engine.submit(TaskType.CURATE, {"scope": {"pathogen": "SAL"}}, "alice")
    # Force state to awaiting_approval for approval preview test
    with sqlite3.connect(engine.db) as con:
        con.execute("UPDATE tasks SET state = 'awaiting_approval' WHERE task_id = ?", (str(tid),))

    tui = BacmapTUI(engine)
    tui._tasks_cache = {}
    logs: list[str] = []
    hints: list[str] = []
    tui._logline = logs.append  # type: ignore[method-assign]
    tui._set_hint = hints.append  # type: ignore[method-assign]
    tui._prepare_approval(str(tid)[:8])
    assert tui._pending_approval is not None
    assert tui._pending_approval["lookup_id"] == str(tid)
    assert tui._pending_approval["snapshot"].get("task_type") == "curate"

    # Bare "/" must not raise IndexError
    help_called = False

    def _help() -> None:
        nonlocal help_called
        help_called = True

    tui.action_help = _help  # type: ignore[method-assign]
    tui._run_slash("/")
    assert help_called is True


# ---------------------------------------------------------------------------
# W5-S5-7 (P1): Wet-lab .xlsx ignores empty sheets & honors explicit --*-sheet
# ---------------------------------------------------------------------------


def test_w5_s5_7_wetlab_xlsx_skips_empty_sheets_and_honors_explicit_sheet_target(
    tmp_path: Path,
) -> None:
    from openpyxl import Workbook

    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    from bacmap.store.isolates import IsolateService

    with IsolateService(home / "data" / "bacmap.sqlite") as isvc:
        isvc.ensure("ISO-1", specimen_id="SP-1")
    wf_cfg = home / "workflows" / "bacmap" / "config"
    wf_cfg.mkdir(parents=True)
    (wf_cfg / "samples.tsv").write_text(
        "sample\tisolate\tspecimen\tr1\tr2\nLIB-1\tISO-1\tSP-1\tr1.fq\tr2.fq\n",
        encoding="utf-8",
    )

    xlsx = tmp_path / "batch.xlsx"
    wb = Workbook()
    ws1 = wb.active
    assert ws1 is not None
    ws1.title = "Sheet1"
    ws1.append(["sample_id", "province"])
    ws1.append(["LIB-1", "Guangdong"])
    wb.create_sheet("Sheet2")  # completely empty unused sheet
    wb.save(xlsx)

    batch, summary, errors = wetlab.parse_import_file(
        xlsx,
        home=home,
        isolate_sheet="Sheet1",
    )
    assert errors == []
    assert batch is not None
    assert summary["isolate_rows"] == 1
    assert summary["library_rows"] == 0
    assert len(batch.rows) == 1
    assert getattr(batch.rows[0], "strain_id", "") == "ISO-1"
    fields = getattr(batch.rows[0], "fields", {})
    assert fields.get("province") == "Guangdong"


# ---------------------------------------------------------------------------
# W5-S5-8 (P1): run_analysis --snp / --cgmlst-cohort exits non-zero when no cohort
# ---------------------------------------------------------------------------


def test_w5_s5_8_run_analysis_cohort_returns_nonzero_when_no_group_has_two_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    scripts_dir = str(Path(__file__).resolve().parents[2] / "src" / "bacmap" / "tools" / "_scripts")
    monkeypatch.syspath_prepend(scripts_dir)
    run_analysis = importlib.import_module("run_analysis")
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    samples_tsv = cfg_dir / "samples.tsv"
    samples_tsv.write_text("sample\tspecies\nS1\tSAL\n", encoding="utf-8")
    monkeypatch.setattr(run_analysis, "WORKFLOW_DIR", tmp_path)
    monkeypatch.setattr(run_analysis, "validate_all_sample_names", lambda: ["S1"])

    snakemake_calls: list[list[str]] = []

    def _fake_smk(targets: list[str], *_a: Any, **_k: Any) -> bool:
        snakemake_calls.append(list(targets))
        return True

    monkeypatch.setattr(run_analysis, "run_snakemake", _fake_smk)
    monkeypatch.setattr("sys.argv", ["run_analysis.py", "--snp"])
    rc = run_analysis.main()
    assert rc != 0
    assert snakemake_calls == []


# ---------------------------------------------------------------------------
# W5-S5-10 (P2): bacmap start console resolves 12-char prefix in approval flow
# ---------------------------------------------------------------------------


def test_w5_s5_10_console_approvals_resolve_short_task_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
    try:
        engine = DbosTaskEngine(tmp_path)
        tid = engine.submit(TaskType.CURATE, {"scope": {"pathogen": "SAL"}}, "alice")
        with sqlite3.connect(engine.db) as con:
            con.execute(
                "UPDATE tasks SET state = 'awaiting_approval' WHERE task_id = ?", (str(tid),)
            )

        answers = iter(["4", str(tid)[:12], "bob", "reject", "sig-1", "0"])
        monkeypatch.setattr(cli_console.Prompt, "ask", lambda *_a, **_k: next(answers))
        cli_console.interactive_menu(engine)
        row = engine.get_task(tid)
        assert row is not None
        assert row["state"] != "awaiting_approval"
    finally:
        shutdown_dbos()


# ---------------------------------------------------------------------------
# W5-S5-11 (P2): species list --query substring match & reference list --home
# ---------------------------------------------------------------------------


def test_w5_s5_11_species_list_query_substring_match(
    capsys: pytest.CaptureFixture[str],
) -> None:
    quickwin.run_species_ls(argparse.Namespace(query="coli", json=True))
    rows = json.loads(capsys.readouterr().out)
    codes = {r["code"] for r in rows}
    assert {"CCO", "YEN"}.issubset(codes)
    quickwin.run_species_ls(argparse.Namespace(query="salm", json=True))
    sal_codes = {r["code"] for r in json.loads(capsys.readouterr().out)}
    assert "SAL" in sal_codes


# ---------------------------------------------------------------------------
# W5-S5-12 (P2): complete_finalization preserves empty finished_at & non-failed status on RUNNING
# ---------------------------------------------------------------------------


def test_w5_s5_12_complete_finalization_non_terminal_state_preserves_running(
    tmp_path: Path,
) -> None:
    engine = DbosTaskEngine(tmp_path)
    tid = engine.submit(TaskType.MINE, {"script": "print(1)"}, "alice")
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(engine.db) as con:
        con.execute(
            "UPDATE tasks SET state = 'running', finished_at = '' WHERE task_id = ?",
            (str(tid),),
        )
        con.execute(
            "INSERT INTO approval_finalizations (task_id, task_type, approver, signature, status, created_at, updated_at)"
            " VALUES (?, 'mine', 'alice', 'sig', 'pending', ?, ?)",
            (str(tid), now, now),
        )

    changed = _outcomes.complete_finalization(
        tmp_path, str(tid), TaskState.RUNNING, "code approved"
    )
    assert changed is True
    with sqlite3.connect(engine.db) as con:
        con.row_factory = sqlite3.Row
        trow = con.execute("SELECT state, finished_at FROM tasks WHERE task_id = ?", (str(tid),)).fetchone()
        frow = con.execute(
            "SELECT status FROM approval_finalizations WHERE task_id = ?", (str(tid),)
        ).fetchone()
    assert trow["state"] == "running"
    assert trow["finished_at"] == ""
    assert frow["status"] != "failed"


# ---------------------------------------------------------------------------
# W5-S5-13 (P2 extras): progress._median_duration tuple rows & samtools ~ ref
# ---------------------------------------------------------------------------


def test_w5_s5_13_progress_median_duration_tuple_rows_and_samtools_ref_expand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "tasks.sqlite"
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE tasks (task_id TEXT, task_type TEXT, state TEXT, created_at TEXT, updated_at TEXT)"
        )
        t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        t1 = t0 + timedelta(seconds=120)
        con.execute(
            "INSERT INTO tasks VALUES ('t1', 'analyze', 'succeeded', ?, ?)",
            (t0.isoformat(), t1.isoformat()),
        )
        # Standard connection with row_factory=None must not crash
        med = task_progress._median_duration(con, "analyze")
        assert med == 120.0

    monkeypatch.setenv("HOME", str(tmp_path))
    cmd = tools_cli._samtools_build_cmd(
        "mpileup", {"reference": "~/ref.fa"}, "/in.bam", "/out.pileup"
    )
    assert cmd is not None
    assert str(tmp_path / "ref.fa") in cmd
