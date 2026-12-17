"""Phase-1 high-priority CLI/TUI/ops fixes regression tests."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import bacmap.interfaces.cli.main as cli
from bacmap.store.migrations import migrate


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


# ---------------------------------------------------------------------------
# 1. Direct task submission goes through typed pydantic params
# ---------------------------------------------------------------------------


class _SubmitEngine:
    def __init__(self) -> None:
        self.home = Path("/tmp")
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def submit(self, task_type: Any, params: dict[str, Any], submitted_by: str) -> str:
        self.calls.append((str(task_type), dict(params), submitted_by))
        return "a" * 32

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        return []


def test_cli_task_submit_rejects_unknown_scope_field_and_engine_not_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _SubmitEngine()
    monkeypatch.setattr(cli, "_engine", lambda home: engine)
    with pytest.raises(SystemExit):
        cli.main(
            [
                "task",
                "submit",
                "--type",
                "curate",
                "--scope",
                '{"unexpected": 1}',
                "--home",
                str(tmp_path),
            ]
        )
    assert engine.calls == []
    # Also reject a known curate scope passed to analyze.
    with pytest.raises(SystemExit):
        cli.main(
            [
                "task",
                "submit",
                "--type",
                "analyze",
                "--samples",
                "SAM-001",
                "--scope",
                '{"pathogen": "Salmonella"}',
                "--home",
                str(tmp_path),
            ]
        )
    assert engine.calls == []


def test_cli_task_submit_rejects_relative_dir_and_bad_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _SubmitEngine()
    monkeypatch.setattr(cli, "_engine", lambda home: engine)
    (tmp_path / "rel_data").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BACMAP_LANG", "en")
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "task",
                "submit",
                "--type",
                "analyze",
                "--fasta-dir",
                "rel_data",
                "--home",
                str(tmp_path),
            ]
        )
    assert "absolute" in str(exc.value).lower()
    with pytest.raises(SystemExit):
        cli.main(
            [
                "task",
                "submit",
                "--type",
                "analyze",
                "--samples",
                "../evil",
                "--home",
                str(tmp_path),
            ]
        )
    assert engine.calls == []


def test_tui_slash_submit_validates_typed_params(tmp_path: Path) -> None:
    from textual.widgets import Input

    from bacmap.interfaces.tui.app import BacmapTUI

    engine = _SubmitEngine()
    engine.home = tmp_path

    async def _run() -> None:
        app = BacmapTUI(engine)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app._slash_submit("curate", '[1, 2]')
            await asyncio.sleep(0.2)
            await pilot.pause()
            app._slash_submit("curate", '{"unexpected": 1}')
            await asyncio.sleep(0.2)
            await pilot.pause()
            app._slash_submit("analyze", "../evil")
            await asyncio.sleep(0.2)
            await pilot.pause()
            assert engine.calls == []
            text = "".join(
                str(w.render()) for w in app.query("#conversation Static")
            )
            assert "JSON 对象" in text and "提交失败" in text
            # Valid scope succeeds after validation.
            inp = app.query_one("#prompt", Input)
            inp.value = "/curate {\"pathogen\": \"Salmonella\"}"
            inp.focus()
            await pilot.press("enter")
            await asyncio.sleep(0.2)
            await pilot.pause()
            assert engine.calls
            assert engine.calls[-1][0] == "curate"
            assert engine.calls[-1][1] == {"scope": {"pathogen": "Salmonella"}}

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Backup/restore includes research/** and selection overlays + verifies
# ---------------------------------------------------------------------------


def _seed_backup_home(home: Path) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text("[ui]\nlanguage = \"en\"\n", encoding="utf-8")
    cfg = home / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "tool_selection.yaml").write_text(
        "schema: bacmap.tool_selection/1\nspecies: {}\n", encoding="utf-8"
    )
    (cfg / "db_selection.yaml").write_text(
        "schema: bacmap.db_selection/1\nspecies: {}\n", encoding="utf-8"
    )
    from bacmap.research.store import RESEARCH_MIGRATIONS
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)

    migrate(home / "research.sqlite", RESEARCH_MIGRATIONS)

    research = home / "research"
    fig = research / "rs-1" / "figure.svg"
    fig.parent.mkdir(parents=True)
    fig.write_text("<svg>figure</svg>", encoding="utf-8")
    draft = research / "rs-1" / "drafts" / "draft.svg"
    draft.parent.mkdir(parents=True)
    draft.write_text("<svg>draft</svg>", encoding="utf-8")
    pkg = research / "packages" / "study-1" / "pkg-1"
    pkg.mkdir(parents=True)
    manifest = pkg / "submission_manifest.json"
    manifest.write_text('{"files": []}', encoding="utf-8")
    artifact = home / "artifacts" / "aa" / "artifact.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text('{"type":"Text","value":"ok"}', encoding="utf-8")

    def sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    with sqlite3.connect(home / "research.sqlite") as conn:
        conn.execute(
            "INSERT INTO research_artifacts"
            " (session_id, kind, path, sha256, created_at) VALUES (?,?,?,?,?)",
            ("rs-1", "figure", str(fig), sha(fig), "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO figure_drafts"
            " (draft_id, session_id, path, sha256, status, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (
                "draft-1",
                "rs-1",
                str(draft),
                sha(draft),
                "draft",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO submission_packages"
            " (package_id, study_id, path, created_at, manifest_sha256)"
            " VALUES (?,?,?,?,?)",
            (
                "pkg-1",
                "study-1",
                str(pkg),
                "2026-01-01T00:00:00+00:00",
                sha(manifest),
            ),
        )
        conn.execute(
            "INSERT INTO dag_artifacts"
            " (artifact_id, type, sha256, path, created_at) VALUES (?,?,?,?,?)",
            (
                "sha256:" + sha(artifact),
                "Text",
                sha(artifact),
                "artifacts/aa/artifact.json",
                "2026-01-01T00:00:00+00:00",
            ),
        )
    return home


def test_backup_includes_research_and_selection_and_restore_verifies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _seed_backup_home((tmp_path / "src-home").resolve())
    out = tmp_path / "backup.zip"
    cli.main(["backup", "--home", str(home), "--out", str(out)])
    capsys.readouterr()
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        assert "research/rs-1/figure.svg" in names
        assert "research/rs-1/drafts/draft.svg" in names
        assert "research/packages/study-1/pkg-1/submission_manifest.json" in names
        assert "artifacts/aa/artifact.json" in names
        assert "config/tool_selection.yaml" in names
        assert "config/db_selection.yaml" in names
        assert "backup_manifest.json" in names
        manifest = json.loads(z.read("backup_manifest.json"))
    entries = {entry["path"]: entry for entry in manifest["files"]}
    assert "research/rs-1/figure.svg" in entries
    assert "config/tool_selection.yaml" in entries
    assert entries["research/rs-1/figure.svg"]["sha256"]

    target = (tmp_path / "restored").resolve()
    cli.main(["restore", "--from", str(out), "--home", str(target)])
    capsys.readouterr()
    assert (target / "research/rs-1/figure.svg").is_file()
    assert (target / "config/tool_selection.yaml").is_file()
    assert (target / "config/db_selection.yaml").is_file()
    with sqlite3.connect(target / "research.sqlite") as conn:
        new_path = conn.execute("SELECT path FROM research_artifacts").fetchone()[0]
    assert Path(new_path) == (target / "research/rs-1/figure.svg").resolve()

    # Reference verification rejects missing or corrupted research artifacts.
    fig = target / "research/rs-1/figure.svg"
    original = fig.read_bytes()
    fig.write_bytes(b"tampered")
    from bacmap.interfaces.cli import ops

    with pytest.raises(SystemExit, match=r"hash mismatch|哈希不匹配|校验失败"):
        ops._verify_research_references(target, None)
    fig.unlink()
    with pytest.raises(SystemExit, match=r"missing|缺少|校验失败"):
        ops._verify_research_references(target, None)
    fig.write_bytes(original)


def test_restore_rejects_tampered_backup_hash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _seed_backup_home((tmp_path / "src-home-2").resolve())
    out = tmp_path / "backup.zip"
    cli.main(["backup", "--home", str(home), "--out", str(out)])
    capsys.readouterr()
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(out) as src, zipfile.ZipFile(tampered, "w") as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "research/rs-1/figure.svg":
                data = b"<svg>changed</svg>"
            dst.writestr(info, data)
    with pytest.raises(SystemExit, match=r"hash mismatch|哈希不匹配|校验失败"):
        cli.main(
            ["restore", "--from", str(tampered), "--home", str(tmp_path / "out")]
        )


# ---------------------------------------------------------------------------
# 3. CLI JSON branches return non-zero on failed state
# ---------------------------------------------------------------------------


class _FailingPlanEngine:
    def submit(self, task_type: Any, params: dict[str, Any], submitted_by: str, *, task_id: Any = None):
        raise ValueError("engine rejected submission")


@pytest.mark.parametrize("as_json", [True, False])
def test_plan_confirm_failed_exits_nonzero_in_both_output_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    from bacmap.application.plans import PlanService
    from bacmap.tasks.params import AnalyzeParams

    engine = _FailingPlanEngine()
    monkeypatch.setattr(cli, "_engine", lambda home: engine)
    home = tmp_path / ("json" if as_json else "text")
    home.mkdir()
    service = PlanService(engine, home / "tasks.sqlite")
    rec = service.create([AnalyzeParams(samples=["SAM-001"])], "r", "mcp-x")
    argv = [
        "plan",
        "confirm",
        rec.plan_id,
        "--version",
        "1",
        "--hash",
        rec.short_hash,
        "--home",
        str(home),
    ]
    if as_json:
        argv.append("--json")
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 1
    out = capsys.readouterr().out
    if as_json:
        payload = json.loads(out)
        assert payload["state"] == "failed"
    else:
        assert "failed" in out or "失败" in out


def test_agent_doctor_json_failure_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["agent", "doctor", "--target", str(tmp_path), "--json"])
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_research_dag_replay_mismatch_json_exits_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bacmap.interfaces.cli import research_dag as dag_cli
    from bacmap.tasks.engine import dag_engine
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    home = tmp_path / "home"
    home.mkdir()
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    dag = {
        "schema": "bacmap.research.dag/1",
        "nodes": [
            {"id": "a", "op": "cohort.from_run@1.0", "params": {"run_id": "run-1"}}
        ],
    }
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("t1", "research", "succeeded", json.dumps({"dag": dag}), "t", "now", "now"),
        )

    class _FakeStore:
        def __init__(self, home: Path) -> None:
            self.home = home

        def __enter__(self) -> _FakeStore:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def node_outputs(self, task_id: str, node_id: str) -> dict[str, str]:
            return {"out": "sha256:original"}

        def ensure_run(self, task_id: str, dag_hash: str, data_class: int) -> None:
            return None

    monkeypatch.setattr("bacmap.research.dagstore.DagStore", _FakeStore)
    monkeypatch.setattr(
        dag_engine,
        "execute_node",
        lambda payload: {"status": "succeeded", "outputs": {"out": "sha256:other"}},
    )
    with pytest.raises(SystemExit) as exc:
        dag_cli.run_replay(
            argparse.Namespace(home=str(home), task_id="t1", node="a", json=True)
        )
    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["match"] is False


def test_research_phylo_validate_json_failure_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from bacmap.interfaces.cli import research as research_cli

    monkeypatch.setattr(research_cli, "_load_profile", lambda path: object())
    monkeypatch.setattr(research_cli, "_load_plan", lambda path: object())
    monkeypatch.setattr(research_cli.phylo, "validate_plan", lambda plan, profile: ["bad"])
    with pytest.raises(SystemExit) as exc:
        research_cli.run_phylo_validate(
            argparse.Namespace(profile="p.json", plan="plan.json", json=True)
        )
    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


# ---------------------------------------------------------------------------
# 4. Terminal output sanitisation across CLI commands
# ---------------------------------------------------------------------------


def test_terminal_helpers_preserve_markup_but_neutralise_controls() -> None:
    from bacmap.interfaces.cli.terminal import escape_rich, sanitize_terminal_text

    raw = "[red]secret[/red]\x1b[2J"
    clean = sanitize_terminal_text(raw)
    assert "\x1b" not in clean and "[red]secret[/red]" in clean
    escaped = escape_rich(raw)
    assert r"\[red]secret\[/red]" in escaped and "\x1b" not in escaped


def test_cli_non_json_outputs_literal_markup_without_esc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import bacmap.interfaces.views as views
    from bacmap.interfaces.cli import evidence
    from bacmap.interfaces.cli import research as research_cli
    from bacmap.interfaces.cli import specimens as specimens_cli

    malicious = "[red]secret[/red]\x1b[2J"
    # evidence table path (Rich Table) and dict path (plain JSON output).
    evidence._emit([{"field": malicious}], False)
    out = capsys.readouterr().out
    assert "[red]secret[/red]" in out
    assert "\x1b" not in out

    monkeypatch.setattr(
        views,
        "list_gom_objects",
        lambda *a, **k: [
            {
                "object_id": "obj-1",
                "version": 1,
                "object_type": "sample",
                "strain_id": malicious,
                "created_at": "2026-01-01T00:00:00",
                "payload_keys": [malicious],
            }
        ],
    )
    evidence.gom_ls(
        argparse.Namespace(home=str(tmp_path), type=None, limit=10, json=False)
    )
    out = capsys.readouterr().out
    assert "[red]secret[/red]" in out and "\x1b" not in out

    monkeypatch.setattr(
        views, "run_detail", lambda home, run_id: {"workflow": malicious}
    )
    evidence.run_show(
        argparse.Namespace(home=str(tmp_path), run_id="r1", json=False)
    )
    out = capsys.readouterr().out
    assert "[red]secret[/red]" in out and "\x1b" not in out

    # research reference show (plain print path)
    item = SimpleNamespace(
        reference_id="ref-1",
        title=malicious,
        authors="A",
        journal="J",
        year=2026,
        doi="",
        pmid="",
    )
    monkeypatch.setattr(
        research_cli,
        "_reference_service",
        lambda args: SimpleNamespace(get_reference=lambda rid: item),
    )
    research_cli.run_reference_show(
        argparse.Namespace(home=str(tmp_path), reference_id="ref-1", json=False)
    )
    out = capsys.readouterr().out
    assert "[red]secret[/red]" in out and "\x1b" not in out

    # specimen show
    row = {"specimen_id": "SP-1", "origin": malicious}

    class _SpecSvc:
        def __enter__(self) -> _SpecSvc:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def get(self, specimen_id: str) -> dict[str, Any]:
            return row

        def isolates(self, specimen_id: str) -> list[dict[str, str]]:
            return [{"isolate_id": "ISO-1"}]

    monkeypatch.setattr(specimens_cli, "_service", lambda home: _SpecSvc())
    specimens_cli.run_show(
        argparse.Namespace(home=str(tmp_path), specimen_id="SP-1", json=False)
    )
    out = capsys.readouterr().out
    assert "[red]secret[/red]" in out and "\x1b" not in out

    # main overview (Rich Console) escapes markup and strips controls.
    monkeypatch.setattr(cli, "_engine", lambda home: None)
    monkeypatch.setattr(
        views,
        "overview_data",
        lambda engine: {
            "paths": {"BACMAP_HOME": malicious, "tool_selection": malicious},
            "cloud_max_data_class": "D1",
            "sandbox": malicious,
            "versions": {"bacmap": "0.1"},
            "task_counts": {},
            "endpoints": [],
        },
    )
    cli._run_overview(argparse.Namespace(home=str(tmp_path), json=False))
    out = capsys.readouterr().out
    assert "[red]secret[/red]" in out
    assert "\x1b" not in out


# ---------------------------------------------------------------------------
# 5. TUI approvals bind object hash/task id/timestamp and detect changes
# ---------------------------------------------------------------------------


_TASK_ID = "0123456789abcdef0123456789abcdef"


def _seed_approval_db(home: Path) -> None:
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    params = {"samples": ["SAM-001"], "run_id": "run-123", "objective": "test"}
    message = json.dumps(
        {"gates": {"SAM-001": {"verdict": "needs_human_review"}}}
    )
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step, message)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                _TASK_ID,
                "mine",
                "awaiting_approval",
                json.dumps(params),
                "cli:test",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
                _TASK_ID,
                "mine",
                message,
            ),
        )


class _ApprovalEngine:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.approved: list[tuple[str, Any]] = []

    def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
        return []

    def resolve_task_id(self, prefix: str) -> Any:
        from bacmap.tasks.spec import TaskId

        if _TASK_ID.startswith(prefix):
            return TaskId(_TASK_ID)
        raise KeyError(f"no such task: {prefix}")

    def approve(self, task_id: Any, approval: Any) -> None:
        self.approved.append((str(task_id), approval))


def test_tui_approval_signature_and_display_summary(tmp_path: Path) -> None:
    from bacmap.interfaces.tui.app import BacmapTUI, _default_approver

    _seed_approval_db(tmp_path)
    engine = _ApprovalEngine(tmp_path)

    async def _run() -> None:
        app = BacmapTUI(engine)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app._run_slash(f"/approve {_TASK_ID}")
            await pilot.pause()
            pending = app._pending_approval
            assert pending is not None
            signature = pending["signature"]
            assert signature.startswith("bacmap-approval/v1")
            assert f"task_id={_TASK_ID}" in signature
            assert f"object_sha256={pending['object_hash']}" in signature
            assert ";at=" in signature
            text = "".join(
                str(w.render()) for w in app.query("#conversation Static")
            )
            assert "SAM-001" in text and "run-123" in text
            assert "needs_human_review" in text and "object_sha256=" in text
            app.action_confirm_approval()
            await asyncio.sleep(0.3)
            await pilot.pause()
        assert engine.approved
        task_id, approval = engine.approved[0]
        assert task_id == _TASK_ID
        assert approval.approver == _default_approver()
        assert approval.approver != approval.signature
        assert signature == approval.signature

    asyncio.run(_run())


def test_tui_approval_refuses_changed_task_object(tmp_path: Path) -> None:
    from bacmap.interfaces.tui.app import BacmapTUI

    _seed_approval_db(tmp_path)
    engine = _ApprovalEngine(tmp_path)

    async def _run() -> None:
        app = BacmapTUI(engine)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app._run_slash(f"/approve {_TASK_ID}")
            await pilot.pause()
            assert app._pending_approval is not None
            with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
                conn.execute(
                    "UPDATE tasks SET message = ? WHERE task_id = ?",
                    (json.dumps({"gates": {"SAM-001": {"verdict": "pass"}}}), _TASK_ID),
                )
            app.action_confirm_approval()
            await asyncio.sleep(0.3)
            await pilot.pause()
            text = "".join(
                str(w.render()) for w in app.query("#conversation Static")
            )
        assert engine.approved == []
        assert "签批失败" in text and ("变更" in text or "changed" in text)

    asyncio.run(_run())


def test_cli_task_approve_shows_summary_and_binds_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_approval_db(tmp_path)
    engine = _ApprovalEngine(tmp_path)
    monkeypatch.setattr(cli, "_engine", lambda home: engine)
    cli.main(
        [
            "task",
            "approve",
            _TASK_ID,
            "--approver",
            "Jane",
            "--decision",
            "approve",
            "--signature",
            "jd-note",
            "--home",
            str(tmp_path),
        ]
    )
    out = capsys.readouterr().out
    assert "SAM-001" in out and "run-123" in out
    assert "needs_human_review" in out and "object_sha256=" in out
    assert engine.approved
    task_id, approval = engine.approved[0]
    assert task_id == _TASK_ID and approval.approver == "Jane"
    assert approval.signature.startswith("bacmap-approval/v1")
    assert f"task_id={_TASK_ID}" in approval.signature
    assert "object_sha256=" in approval.signature
    assert ";at=" in approval.signature and "note=jd-note" in approval.signature


def test_default_signature_binds_object_and_timestamp() -> None:
    from bacmap.interfaces.tui.app import _default_signature

    sig = _default_signature(
        task_id="abc123", object_hash="f" * 64, approver="alice"
    )
    assert "task_id=abc123" in sig
    assert f"object_sha256={'f' * 64}" in sig
    assert "approver=alice" in sig
    assert ";at=" in sig
