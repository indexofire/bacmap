"""Post-Wave-13 hardening regression tests: zero-warning cleanup, update timeouts & SQLite session unification."""

from __future__ import annotations

import argparse
import asyncio
import gc
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from bacmap.agent.chat.acp import _AcpProcess
from bacmap.agent.chat.config import ExternalAgentConfig
from bacmap.agent.chat.pi_rpc import _PiProcess
from bacmap.interfaces.cli import approval, ops, research_dag, update_cmd, wetlab
from bacmap.interfaces.tui import pty_smoke


def test_update_cmd_restart_daemon_enforces_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_timeouts: list[Any] = []

    def _timeout_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 60))

    monkeypatch.setattr(update_cmd.subprocess, "run", _timeout_run)
    ok = update_cmd.restart_daemon(tmp_path, quiet=True)
    assert ok is False
    assert seen_timeouts == [update_cmd._RESTART_TIMEOUT_S]


def test_update_cmd_sync_dependencies_enforces_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_timeouts: list[Any] = []

    def _timeout_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 1800))

    monkeypatch.setattr(update_cmd, "find_pixi", lambda: "/usr/bin/pixi")
    monkeypatch.setattr(update_cmd, "installed_environments", lambda _repo: ["default"])
    monkeypatch.setattr(update_cmd, "env_tool_drift", lambda _repo, _envs: [])
    monkeypatch.setattr(update_cmd.subprocess, "run", _timeout_run)

    ns = argparse.Namespace(skip_deps=False, sync_deps=True, dry_run=False)
    with pytest.raises(SystemExit) as exc_info:
        update_cmd._update_deps(tmp_path, {"deps_changed": True}, ns, quiet=True)
    assert "default" in str(exc_info.value)
    assert seen_timeouts == [update_cmd._PIXI_INSTALL_TIMEOUT_S]


def test_update_cmd_migrations_subprocess_enforces_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_timeouts: list[Any] = []

    def _timeout_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 300))

    monkeypatch.setattr(update_cmd.subprocess, "run", _timeout_run)
    with pytest.raises(SystemExit) as exc_info:
        update_cmd._run_migrations_subprocess(tmp_path, None)
    assert str(update_cmd._MIGRATION_TIMEOUT_S) in str(exc_info.value)
    assert seen_timeouts == [update_cmd._MIGRATION_TIMEOUT_S]


def test_acp_process_kill_closes_transport_when_already_exited(tmp_path: Path) -> None:
    cfg = ExternalAgentConfig(
        id="dsh",
        name="DSH",
        protocol="dsh",
        command=[sys.executable, "-c", "pass"],
    )
    closed_calls: list[str] = []

    class _FakeStdin:
        def close(self) -> None:
            closed_calls.append("stdin")

    class _FakeTransport:
        def close(self) -> None:
            closed_calls.append("transport")

    async def _run() -> None:
        proc = _AcpProcess(cfg, tmp_path)
        proc._loop = asyncio.get_running_loop()
        fake_proc: Any = SimpleNamespace(
            pid=999999,
            returncode=-9,
            stdin=_FakeStdin(),
            _transport=_FakeTransport(),
        )
        proc.proc = fake_proc
        await proc.kill()

    asyncio.run(_run())
    gc.collect()
    assert "stdin" in closed_calls
    assert "transport" in closed_calls


def test_pi_process_kill_closes_transport_when_already_exited(tmp_path: Path) -> None:
    cfg = ExternalAgentConfig(
        id="pi",
        name="Pi",
        protocol="pi-rpc",
        command=[sys.executable, "-c", "pass"],
    )
    closed_calls: list[str] = []

    class _FakeStdin:
        def close(self) -> None:
            closed_calls.append("stdin")

    class _FakeTransport:
        def close(self) -> None:
            closed_calls.append("transport")

    async def _run() -> None:
        proc = _PiProcess(cfg, tmp_path)
        proc._loop = asyncio.get_running_loop()
        fake_proc: Any = SimpleNamespace(
            pid=999999,
            returncode=-9,
            stdin=_FakeStdin(),
            _transport=_FakeTransport(),
        )
        proc.proc = fake_proc
        await proc.kill()

    asyncio.run(_run())
    gc.collect()
    assert "stdin" in closed_calls
    assert "transport" in closed_calls


def test_pty_smoke_uses_openpty_and_popen_without_pty_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbid_fork() -> Any:
        raise AssertionError("pty.fork() must not be called")

    monkeypatch.setattr(pty_smoke.pty, "fork", _forbid_fork)
    helper = tmp_path / "quick_exit.py"
    helper.write_text("import sys; sys.stdout.write('hello\\n'); sys.exit(0)\n", encoding="utf-8")
    with patch.object(
        pty_smoke, "_build_tui_cmd", return_value=[sys.executable, str(helper)]
    ):
        rc = pty_smoke.run(str(tmp_path), timeout=2.0)
    # Process exited cleanly without matching TUI markers (rc == 1), without calling pty.fork()
    assert rc == 1


def test_interfaces_sqlite_helpers_pass_explicit_timeout_via_sqlite_session(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)

    tasks_db = home / "tasks.sqlite"
    with sqlite3.connect(tasks_db) as con:
        con.execute(
            "CREATE TABLE tasks ("
            "task_id TEXT, task_type TEXT, state TEXT, submitted_by TEXT,"
            " current_step TEXT, message TEXT, params_json TEXT)"
        )
        con.execute(
            "INSERT INTO tasks VALUES ('t1','analyze','running','u','s','m','{}')"
        )

    gom_db = home / "gom.sqlite"
    with sqlite3.connect(gom_db) as con:
        con.execute("CREATE TABLE strain_genotype_index (strain_id TEXT)")
        con.execute("INSERT INTO strain_genotype_index VALUES ('S1')")

    data_db = home / "data" / "bacmap.sqlite"
    with sqlite3.connect(data_db) as con:
        con.execute("CREATE TABLE isolates (isolate_id TEXT, specimen_id TEXT)")
        con.execute("CREATE TABLE specimens (specimen_id TEXT)")
        con.execute("INSERT INTO isolates VALUES ('ISO1', 'SP1')")
        con.execute("INSERT INTO specimens VALUES ('SP1')")

    research_db = home / "research.sqlite"
    with sqlite3.connect(research_db) as con:
        con.execute("CREATE TABLE research_artifacts (path TEXT, sha256 TEXT)")

    orig_connect = sqlite3.connect
    observed_timeouts: list[Any] = []

    def _spy_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        if args and str(home) in str(args[0]):
            observed_timeouts.append(kwargs.get("timeout"))
        return orig_connect(*args, **kwargs)

    with patch("sqlite3.connect", side_effect=_spy_connect):
        row = approval._load_task_row(home, "t1")
        assert row is not None and row["task_id"] == "t1"
        ops._verify_dbs(home)
        assert ops._verify_research_references(home, None) == 0
        assert ops._existing_strain_ids_ro(gom_db) == {"S1"}
        assert research_dag._load_task_dag(home, "t1") is None
        iso_map, _, sp_ids, _ = wetlab._load_db_identities(
            data_db, owner_user_id=None, tsv_iso_specimens={}
        )
        assert "ISO1" in iso_map and "SP1" in sp_ids

    assert len(observed_timeouts) >= 6
    assert all(isinstance(t, (int, float)) and t >= 10.0 for t in observed_timeouts)


def test_connect_sqlite_concurrent_wal_first_open_avoids_busy_deadlock(
    tmp_path: Path,
) -> None:
    """Concurrent first-open WAL transitions must not fail with SQLITE_BUSY."""
    import threading

    from bacmap.store._sqlite import connect_sqlite

    for round_idx in range(15):
        db = tmp_path / f"fresh_{round_idx}.sqlite"
        barrier = threading.Barrier(8)
        errors: list[BaseException] = []

        def _opener(
            target: Path = db,
            gate: threading.Barrier = barrier,
            out_errors: list[BaseException] = errors,
        ) -> None:
            try:
                gate.wait(5)
                conn = connect_sqlite(target, wal=True, timeout=5.0)
                try:
                    row = conn.execute("PRAGMA journal_mode").fetchone()
                    assert row is not None and str(row[0]).lower() == "wal"
                finally:
                    conn.close()
            except BaseException as exc:
                out_errors.append(exc)

        threads = [threading.Thread(target=_opener) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        assert not errors, f"round {round_idx} hit WAL race: {errors!r}"
