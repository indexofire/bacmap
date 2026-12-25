"""Wave 8 Batch 8B regression tests: CLI, Application Plans, Config, Daemon & Installer.

Strict Red -> Fix -> Green tests covering 12 confirmed defects (W8-S2-1..W8-S2-12).
"""

from __future__ import annotations

import argparse
import io
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import bacmap.config as cfg
from bacmap.application.errors import Conflict
from bacmap.application.plans import PlanService, PlanState, _input_paths
from bacmap.interfaces.cli import imports_cmd, ops, quickwin, update_cmd
from bacmap.interfaces.cli import main as cli_main
from bacmap.interfaces.cli import users as cli_users
from bacmap.tasks.params import AnalyzeParams, ResearchParams
from bacmap.tasks.spec import TaskId

INSTALL_SH = Path(__file__).resolve().parents[2] / "docs" / "install.sh"


def test_w8_s2_1_debug_mode_respects_home_and_dynamic_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """config_path/debug_mode/PlanService must respect explicit home and dynamic BACMAP_HOME."""
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()
    (home_a / "config.toml").write_text("[debug]\nenabled = true\n", encoding="utf-8")
    (home_b / "config.toml").write_text("[debug]\nenabled = false\n", encoding="utf-8")

    monkeypatch.delenv("BACMAP_DEBUG", raising=False)
    monkeypatch.delenv("BACMAP_CONFIG", raising=False)
    monkeypatch.setenv("BACMAP_HOME", str(home_a))

    # Dynamic BACMAP_HOME without explicit home argument
    assert cfg.config_path() == (home_a / "config.toml").resolve()
    assert cfg.debug_mode() is True
    # Explicit home overrides process BACMAP_HOME
    assert cfg.debug_mode(home_b) is False
    monkeypatch.setenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", "1")
    assert cfg.debug_allow_cloud_d4(home_b) is False
    assert cfg.debug_allow_cloud_d4(home_a) is True

    # PlanService bound to home_b must NOT auto-confirm when home_a has debug=true
    fake_engine = MagicMock()
    svc = PlanService(fake_engine, home_b / "tasks.sqlite")
    rec = svc.create([AnalyzeParams(samples=["S1"])], "test", "cli")
    assert rec.state is PlanState.AWAITING_CONFIRMATION


def test_w8_s2_2_daemon_pidfile_verifies_identity_and_starttime(
    tmp_path: Path,
) -> None:
    """PID reuse or cross-home daemon PID in web.pid must not be treated as this home's daemon."""
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()

    # 1. Cross-home bacmap daemon written into home_a/web.pid must NOT be killed by stopping home_a
    script = tmp_path / "fakebin" / "bacmap"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    other_daemon = subprocess.Popen(
        [sys.executable, str(script), "start", "web", "-D", "--home", str(home_b)]
    )
    try:
        (home_a / "web.pid").write_text(f"{other_daemon.pid}\n", encoding="utf-8")
        assert update_cmd.web_daemon_running(home_a) is False
        assert cli_main._stop_web_daemon(home_a, timeout=1) == 0
        # Other home's daemon must still be alive!
        assert other_daemon.poll() is None
    finally:
        other_daemon.kill()
        other_daemon.wait(timeout=5)

    # 2. Unrelated non-python OS binary (/bin/sleep or sleep) must NOT be killed
    sleep_bin = shutil.which("sleep")
    if sleep_bin:
        unrelated = subprocess.Popen([sleep_bin, "60"])
        try:
            (home_a / "web.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
            assert update_cmd.web_daemon_running(home_a) is False
            assert cli_main._stop_web_daemon(home_a, timeout=1) == 0
            assert unrelated.poll() is None
        finally:
            unrelated.kill()
            unrelated.wait(timeout=5)

    # 3. Recorded starttime mismatch in web.pid detects PID reuse even for a python process
    py_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (home_a / "web.pid").write_text(f"{py_proc.pid}\n99999999999999\n", encoding="utf-8")
        assert update_cmd.web_daemon_running(home_a) is False
        assert cli_main._stop_web_daemon(home_a, timeout=1) == 0
        assert py_proc.poll() is None
    finally:
        py_proc.kill()
        py_proc.wait(timeout=5)


def test_w8_s2_3_user_password_stdin_and_install_sh_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bacmap user create supports --password-stdin; install.sh must not pass password on argv or log secrets."""
    parser = cli_main.build_parser()
    args = parser.parse_args(
        ["user", "create", "alice", "--role", "admin", "--password-stdin", "--home", str(tmp_path)]
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("SuperSecret123!\n"))
    cli_users.run_create(args)

    from bacmap.store.users import UserService

    with UserService(tmp_path / "data" / "bacmap.sqlite") as svc:
        user = svc.authenticate("alice", "SuperSecret123!")
        assert user is not None and user.username == "alice"

    src = INSTALL_SH.read_text(encoding="utf-8")
    assert '--password "$pass1"' not in src
    assert "--password-stdin" in src
    assert "install -m 600 /dev/null" in src or "chmod 600 \"$LOG_FILE\"" in src
    assert "exec 4>&1" in src or "SECRET_FD" in src


def test_w8_s2_4_promote_staged_restore_blocks_target_symlink_escape(tmp_path: Path) -> None:
    """_promote_staged_restore must refuse to traverse/unlink/replace through symlinks in target."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "bacmap.sqlite-wal"
    victim.write_text("KEEP ME", encoding="utf-8")

    stage = tmp_path / "stage"
    (stage / "data").mkdir(parents=True)
    (stage / "data" / "bacmap.sqlite").write_bytes(b"SQLite format 3\x00")

    target = tmp_path / "target"
    target.mkdir()
    os.symlink(outside, target / "data")

    with pytest.raises(SystemExit):
        ops._promote_staged_restore(stage, target)
    assert victim.read_text(encoding="utf-8") == "KEEP ME"
    assert not (outside / "bacmap.sqlite").exists()


def test_w8_s2_5_install_sh_systemd_unit_foreground_simple() -> None:
    """Generated systemd Type=simple unit must run foreground ExecStart without -D or bash EnvironmentFile."""
    src = INSTALL_SH.read_text(encoding="utf-8")
    assert "ExecStart=$WEB_SHIM -D" not in src
    assert "ExecStop=$CLI_SHIM stop" not in src
    assert "EnvironmentFile=$ENV_FILE" not in src
    assert "ExecStart=$WEB_SHIM\n" in src


def test_w8_s2_6_install_sh_port_busy_preserves_fd3_and_syntax_ok() -> None:
    """port_busy must not close parent FD 3 (TTY_FD) and install.sh must pass bash -n."""
    src = INSTALL_SH.read_text(encoding="utf-8")
    assert "{ exec 3>&-; return 0; }" not in src
    res = subprocess.run(["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_w8_s2_7_plan_confirm_marks_failed_on_retry_input_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan stuck in CONFIRMED whose inputs changed before retry must transition to FAILED."""
    monkeypatch.setattr("bacmap.config.debug_mode", lambda *a, **kw: False)
    fasta_dir = tmp_path / "fastas"
    fasta_dir.mkdir()
    (fasta_dir / "s1.fasta").write_text(">c1\nACGT\n", encoding="utf-8")

    fake_engine = MagicMock()
    svc = PlanService(fake_engine, tmp_path / "tasks.sqlite")
    rec = svc.create([AnalyzeParams(fasta_dir=str(fasta_dir))], "test", "cli")

    # Simulate crash after claiming CONFIRMED but before submitting tasks
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        conn.execute(
            "UPDATE plans SET state = 'confirmed', confirmed_by = 'alice' WHERE plan_id = ?",
            (rec.plan_id,),
        )

    # Mutate input before retry confirm
    (fasta_dir / "s1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")

    with pytest.raises(Conflict):
        svc.confirm(rec.plan_id, rec.version, rec.plan_hash, "alice")

    after = svc.get(rec.plan_id, rec.version)
    assert after.state is PlanState.FAILED
    assert fake_engine.submit.call_count == 0


def test_w8_s2_8_plan_inputs_fingerprint_custom_pipeline_sheet_and_gaxis_source(
    tmp_path: Path,
) -> None:
    """_input_paths must fingerprint named custom pipelines (.yaml + .smk), sample_sheet_id, and gaxis source."""
    home = tmp_path / "home"
    pipe_dir = home / "config" / "pipelines"
    rules_dir = pipe_dir / "custom_rules"
    rules_dir.mkdir(parents=True)
    pipe_yaml = pipe_dir / "my-pipe.yaml"
    pipe_yaml.write_text(
        "name: my-pipe\nversion: 1\nmodules:\n"
        "  - id: m1\n    rule_file: custom_rules/m1.smk\n",
        encoding="utf-8",
    )
    smk_file = rules_dir / "m1.smk"
    smk_file.write_text("rule m1:\n    output: 'x'\n", encoding="utf-8")

    sheet_id = "a" * 32
    sheet_dir = home / "uploads" / "sample_sheets"
    sheet_dir.mkdir(parents=True)
    sheet_file = sheet_dir / f"{sheet_id}.xlsx"
    sheet_file.write_bytes(b"PK\x03\x04")

    gaxis_src = tmp_path / "chart.png"
    gaxis_src.write_bytes(b"\x89PNG\r\n")

    tasks = [
        AnalyzeParams(sample_sheet_id=sheet_id, pipeline="my-pipe"),
        ResearchParams(analysis="gaxis", gaxis_action="ingest", source=str(gaxis_src)),
    ]
    paths = _input_paths(tasks, home=home)
    assert str(pipe_yaml) in paths
    assert str(smk_file) in paths
    assert str(sheet_file) in paths
    assert str(gaxis_src) in paths


def test_w8_s2_9_cli_console_uses_typed_approval_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bacmap start console approval path must use make_approval_signature bound to object hash."""
    from bacmap.interfaces.cli import console as cli_console

    captured: list[Any] = []

    class _FakeEngine:
        home = tmp_path

        def list_tasks(self, limit: int = 50) -> list[dict[str, Any]]:
            return [
                {
                    "task_id": "t1234567890",
                    "task_type": "analyze",
                    "state": "awaiting_approval",
                    "current_step": "gate",
                    "submitted_by": "cli",
                    "updated_at": "2026-01-01T00:00:00Z",
                    "params": {"samples": ["S1"]},
                }
            ]

        def get_task(self, tid: str) -> dict[str, Any]:
            return self.list_tasks()[0]

        def resolve_task_id(self, tid: str) -> TaskId:
            return TaskId("t1234567890")

        def approve(self, tid: TaskId, approval: Any) -> None:
            captured.append((tid, approval))

    answers = iter(["4", "t1234567890", "alice", "approve", "0"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(answers))

    cli_console.interactive_menu(_FakeEngine())
    assert len(captured) == 1
    _tid, approval = captured[0]
    assert approval.approver == "alice"
    assert "t1234567890" in approval.signature
    assert "object_sha256=" in approval.signature


def test_w8_s2_10_update_cmd_fails_on_db_error_and_restart_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_update_databases fails on schema error rows; restart_daemon sets PYTHONPATH; run_update exits 1 on restart fail."""
    args = argparse.Namespace(
        dry_run=False,
        no_restart=False,
        json=False,
        check=False,
        list=False,
        tag="",
        repo="",
        skip_deps=True,
        force=False,
        home=str(tmp_path),
    )

    with pytest.raises(SystemExit):
        update_cmd._update_databases(
            tmp_path,
            [{"db": "tasks.sqlite", "pending": 0, "error": "schema newer than code"}],
            args,
        )

    # restart_daemon injects repo/src into PYTHONPATH
    fake_repo = tmp_path / "repo"
    (fake_repo / "src").mkdir(parents=True)
    (fake_repo / ".git").mkdir()
    (fake_repo / "pyproject.toml").write_text("[project]\nname='bacmap'\n", encoding="utf-8")
    seen_env: dict[str, str] = {}

    def _fake_run(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_env.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(update_cmd.subprocess, "run", _fake_run)
    assert update_cmd.restart_daemon(tmp_path, repo=fake_repo, quiet=True) is True
    assert str((fake_repo / "src").resolve()) in seen_env.get("PYTHONPATH", "")

    # run_update exits 1 when running daemon fails to restart
    monkeypatch.setattr(update_cmd, "repo_root", lambda _h: fake_repo)
    monkeypatch.setattr(
        update_cmd,
        "plan_update",
        lambda *a, **kw: {
            "repo": str(fake_repo),
            "current_tag": "v0.1.0",
            "current_commit": "abc1234",
            "latest_tag": "v0.1.0",
            "action": "none",
            "deps_changed": False,
            "databases": [],
            "target_tag": "v0.1.0",
        },
    )
    monkeypatch.setattr(update_cmd, "_apply_release", lambda *a, **kw: False)
    monkeypatch.setattr(update_cmd, "_update_deps", lambda *a, **kw: (False, []))
    monkeypatch.setattr(update_cmd, "_update_databases", lambda *a, **kw: [])
    monkeypatch.setattr(update_cmd, "web_daemon_running", lambda _h: True)
    monkeypatch.setattr(update_cmd, "restart_daemon", lambda *a, **kw: False)
    monkeypatch.setattr(update_cmd, "installed_bio_tool_versions", lambda _r: {})
    monkeypatch.setattr(update_cmd, "env_tool_drift", lambda _r: [])

    with pytest.raises(SystemExit) as exc:
        update_cmd.run_update(args)
    assert exc.value.code == 1


def test_w8_s2_11_imports_prune_rejects_negative_days_and_traversal_or_symlink(
    tmp_path: Path,
) -> None:
    """bacmap imports prune must reject negative days and never delete outside imports_base."""
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    imports_base = home / "imports"
    imports_base.mkdir(parents=True)
    outside = tmp_path / "victim_dir"
    outside.mkdir()
    (outside / "keep.txt").write_text("SAFE", encoding="utf-8")

    # Negative days rejected
    with pytest.raises(SystemExit):
        imports_cmd.run_prune(
            argparse.Namespace(home=str(home), days=-5, dry_run=False, json=False)
        )

    # Seed malicious job_id with traversal & symlink job dir in import_jobs table
    from bacmap.store.import_jobs import ImportJobService

    with ImportJobService(home / "data" / "bacmap.sqlite"):
        pass

    symlink_job = imports_base / "symjob"
    os.symlink(outside, symlink_job)
    with sqlite3.connect(home / "data" / "bacmap.sqlite") as conn:
        conn.execute(
            "INSERT INTO import_jobs (job_id, kind, status, filename, file_path, file_sha256,"
            " created_by, created_at, updated_at)"
            " VALUES ('../../victim_dir', 'wetlab', 'rejected', 'x.csv', ?, 'abc', 'u1',"
            " '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00')",
            (str(outside / "keep.txt"),),
        )
        conn.execute(
            "INSERT INTO import_jobs (job_id, kind, status, filename, file_path, file_sha256,"
            " created_by, created_at, updated_at)"
            " VALUES ('symjob', 'wetlab', 'rejected', 'y.csv', ?, 'def', 'u1',"
            " '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00')",
            (str(outside / "keep.txt"),),
        )

    imports_cmd.run_prune(
        argparse.Namespace(home=str(home), days=1, dry_run=False, json=True)
    )
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "SAFE"


def test_w8_s2_12_config_expanduser_cli_lang_precedence_and_reference_ls_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """_env_path expands ~; [ui] cli_language beats BACMAP_LANG; reference ls honors --home; install.sh escapes install.json."""
    # 1. _env_path expands ~
    monkeypatch.setenv("BACMAP_TEST_TILDE_PATH", "~/bacmap_tilde_check")
    expanded = cfg._env_path("BACMAP_TEST_TILDE_PATH", None)
    assert expanded == (Path.home() / "bacmap_tilde_check").resolve()

    # 2. [ui] cli_language > BACMAP_LANG
    conf = tmp_path / "config.toml"
    conf.write_text('[ui]\nlanguage = "en"\ncli_language = "zh"\n', encoding="utf-8")
    monkeypatch.delenv("BACMAP_CLI_LANG", raising=False)
    monkeypatch.setenv("BACMAP_LANG", "en")
    monkeypatch.setenv("BACMAP_CONFIG", str(conf))
    assert cfg.ui_language() == "zh"
    assert cfg.system_language() == "en"

    # 3. run_reference_ls forwards args.home and renders genomes rows
    home = tmp_path / "refhome"
    wf_cfg = home / "workflows" / "bacmap" / "config"
    wf_cfg.mkdir(parents=True)
    (wf_cfg / "reference_accessions.yaml").write_text(
        "genomes:\n  sal:\n    out: sal.fa\n    organism: Salmonella\n"
        "    accessions: [NC_1]\n    version: v1\n",
        encoding="utf-8",
    )
    genomes_dir = home / "data" / "reference" / "genomes"
    genomes_dir.mkdir(parents=True)
    (genomes_dir / "sal.fa").write_text(">c1\nACGT\n", encoding="utf-8")
    quickwin.run_reference_ls(argparse.Namespace(home=str(home), json=False))
    out = capsys.readouterr().out
    assert "sal" in out and "present" in out

    # 4. install.sh honors BACMAP_HOME for install.json and escapes JSON values
    src = INSTALL_SH.read_text(encoding="utf-8")
    assert 'INSTALL_META_HOME="${BACMAP_HOME:-$HOME/.local/share/bacmap}"' in src or "BACMAP_HOME:-$HOME/.local/share/bacmap" in src
    assert 'cat >"$HOME/.local/share/bacmap/install.json"' not in src
