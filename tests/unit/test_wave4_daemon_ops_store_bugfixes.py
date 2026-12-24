"""Wave 4 Batch 4A regression tests: daemon/lifecycle, resource governor, ops/restore, cold artifacts, runs, events, SQLite URIs.

Strict Red -> Fix -> Green tests covering 14 confirmed defects from Wave 4 Subagents 1 & 2.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
import zipfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bacmap.core import resources
from bacmap.core.resources import HostResources, detect_resources, plan_resources
from bacmap.interfaces.cli import main as cli
from bacmap.interfaces.cli import ops
from bacmap.interfaces.views import sample_detail
from bacmap.interfaces.web.hotspot_watch import HotspotWatcher
from bacmap.research.hotspots import HotspotService
from bacmap.store import runs as runs_store
from bacmap.store._sqlite import connect_sqlite
from bacmap.store.migrations import Migration, migrate, schema_version
from bacmap.store.results_layout import (
    compact_run_artifacts,
    expand_run_artifacts,
    repair_flat_aliases,
    run_results_dir,
)
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.notifier import TaskNotifier
from bacmap.tasks.spec import TASKS_MIGRATIONS


def test_w4_s1_1_notifier_and_hotspot_watcher_stop_join_is_alive(tmp_path: Path) -> None:
    """TaskNotifier and HotspotWatcher must not shadow Thread._stop() in Python 3.12."""
    for worker in (
        TaskNotifier(tmp_path, 600.0),
        HotspotWatcher(tmp_path, poll_seconds=1.0),
    ):
        worker.start()
        time.sleep(0.05)
        worker.stop()
        worker.join(timeout=2.0)
        assert worker.is_alive() is False


def test_w4_s1_2_non_positive_pidfile_rejected_and_permission_error_handled(
    tmp_path: Path,
) -> None:
    """Zero/negative PIDs must never pass _pid_alive/_read_pidfile; PermissionError must not crash stop."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        assert cli._pid_alive(0) is False
        assert cli._pid_alive(-1) is False
    finally:
        child.kill()
        child.wait(timeout=5)

    for bad in ("0\n", "-1\n", "-42\n"):
        (tmp_path / "web.pid").write_text(bad, encoding="utf-8")
        assert cli._read_pidfile(tmp_path / "web.pid") is None

    (tmp_path / "web.pid").write_text("424242\n", encoding="utf-8")
    with patch.object(
        os, "kill", side_effect=PermissionError(1, "Operation not permitted")
    ):
        rc = cli._stop_web_daemon(tmp_path, timeout=0.1)
    assert rc == 1


def test_w4_s1_3_transient_sqlite_lock_preserves_hotspot_matches_and_cursor(
    tmp_path: Path,
) -> None:
    """Transient SQLite lock on gom.sqlite must keep watcher cursor and existing matches intact."""
    (tmp_path / "data").mkdir()
    with StrainGenotypeIndex(tmp_path / "gom.sqlite") as idx:
        idx.upsert(
            strain_id="S1",
            organism="Klebsiella pneumoniae",
            species="Klebsiella pneumoniae",
            serotype="",
            serotype_method="",
            mlst_scheme="",
            mlst_st="ST11",
            plasmid_types=[],
            amr_genes=[],
            object_id="O1",
            analysis_date="2026-01-01",
            pipeline_version="1",
        )
    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as meta:
        meta.upsert("S1", {"province": "浙江"})

    svc = HotspotService(tmp_path)
    hs = svc.create_hotspot("KPN", actor="t")
    svc.create_queryer(
        hs.hotspot_id,
        "q",
        {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
        actor="t",
    )
    migrate(tmp_path / "tasks.sqlite", TASKS_MIGRATIONS)
    with sqlite3.connect(tmp_path / "tasks.sqlite") as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id)"
            " VALUES ('T1','analyze','succeeded','{\"samples\":[\"S1\"]}','cli',"
            " '2026-01-01','2026-01-01','')"
        )
    EventLog(tmp_path / "tasks.sqlite").append(
        EventType.TASK_STATE, task_id="T1", payload={"state": "succeeded"}
    )

    orig_connect = sqlite3.connect

    def locked_gom(target: Any, *a: Any, **kw: Any) -> sqlite3.Connection:
        if "gom.sqlite" in str(target) and "mode=ro" in str(target):
            raise sqlite3.OperationalError("database is locked")
        return orig_connect(target, *a, **kw)

    watcher = HotspotWatcher(tmp_path)
    with patch.object(sqlite3, "connect", side_effect=locked_gom):
        cursor = watcher.scan_once(0)
    assert cursor == 0
    assert svc.get_hotspot(hs.hotspot_id)["match_total"] == 1


def test_w4_s1_4_resource_governor_cgroup_v2_oom_and_invalid_inputs(
    tmp_path: Path,
) -> None:
    """Resource governor must honor cgroup v2 paths, not fabricate RAM on OOM, and guard bad inputs."""
    # 1. OOMing host (512 kB free) must report 0 MB available, never fabricate 32000 MB
    meminfo = "MemTotal: 65536000 kB\nMemFree: 100 kB\nMemAvailable: 512 kB\n"
    with (
        patch.object(resources.Path, "read_text", return_value=meminfo),
        patch.object(resources, "_cgroup_limit_mb", return_value=(None, None)),
    ):
        host = detect_resources()
        assert host.available_mb == 0

    # 2. Non-root cgroup v2 path via /proc/self/cgroup
    cg_root = tmp_path / "cgroup"
    cg_slice = cg_root / "user.slice" / "job.scope"
    cg_slice.mkdir(parents=True)
    (cg_slice / "memory.max").write_text(str(4096 * 1024 * 1024) + "\n", encoding="utf-8")
    (cg_slice / "memory.current").write_text(str(1024 * 1024 * 1024) + "\n", encoding="utf-8")
    proc_cg = tmp_path / "proc_cgroup"
    proc_cg.write_text("0::/user.slice/job.scope\n", encoding="utf-8")
    lim, cur = resources._cgroup_limit_mb(
        cgroup_v2_root=cg_root,
        cgroup_v1_root=tmp_path / "cgv1",
        proc_cgroup=proc_cg,
    )
    assert lim == 4096
    assert cur == 1024

    # 3. NaN/inf load1, bad requested_cores, and negative reserves
    p_nan = plan_resources(HostResources(8, 16000, 8000, float("nan"), 0.0, 0.0, 50.0))
    p_inf = plan_resources(HostResources(8, 16000, 8000, float("inf"), 0.0, 0.0, 50.0))
    bad_req: Any = "auto"
    p_bad = plan_resources(
        HostResources(8, 16000, 8000, 0.5, 0.5, 0.5, 50.0),
        requested_cores=bad_req,
    )
    assert p_nan.cores >= 1 and p_inf.cores == 1 and p_bad.cores >= 1

    p_neg = plan_resources(
        HostResources(4, 4096, 4096, 0.0, 0.0, 0.0, 50.0),
        configured_cores=32,
        reserve_cores=-20,
        reserve_mb=-100000,
    )
    assert p_neg.cores <= 4
    assert p_neg.mem_budget_mb <= 4096


def test_w4_s1_5_orphan_discovery_home_equals_module_mode_and_non_daemon_args(
    tmp_path: Path,
) -> None:
    """_web_daemon_pids must handle --home=, python -m, and ignore unrelated commands with 'restart'."""
    home_a, home_b = tmp_path / "a", tmp_path / "b"
    home_a.mkdir()
    home_b.mkdir()
    script = tmp_path / "fakebin" / "bacmap"
    script.parent.mkdir()
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    env = {**os.environ, "BACMAP_HOME": str(home_a)}

    p_eq = subprocess.Popen(
        [sys.executable, str(script), "start", "web", "-D", f"--home={home_b}"],
        env=env,
    )
    p_unrelated = subprocess.Popen(
        [sys.executable, str(script), "search", "--query", "restart", "--home", str(home_b)],
        env=env,
    )
    try:
        assert p_eq.pid in cli._web_daemon_pids(home_b)
        assert p_eq.pid not in cli._web_daemon_pids(home_a)
        assert p_unrelated.pid not in cli._web_daemon_pids(home_b)
    finally:
        for p in (p_eq, p_unrelated):
            p.kill()
            p.wait(timeout=5)


def test_w4_s1_6_daemon_auth_before_fork_handshake_after_app_and_restart_guards(
    tmp_path: Path,
) -> None:
    """Daemon must validate auth before fork/state-save, handshake after create_app, and abort restart on stop failure."""
    r_fd, w_fd = os.pipe()
    args = argparse.Namespace(
        daemon=True,
        host="127.0.0.1",
        port=18897,
        home=str(tmp_path),
        token_env="BACMAP_WEB_TOKEN",
    )
    with (
        patch.object(cli, "_daemonize", return_value=w_fd),
        patch.object(cli, "_engine", return_value=object()),
        patch("bacmap.interfaces.web.app.create_app", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        cli._run_web(args)
    assert os.read(r_fd, 1) == b""
    os.close(r_fd)

    cli._save_daemon_state(
        tmp_path,
        argparse.Namespace(host="127.0.0.1", port=8800, token_env="BACMAP_WEB_TOKEN"),
    )
    bad_args = argparse.Namespace(
        daemon=True,
        host="0.0.0.0",  # noqa: S104 — test non-loopback auth guard
        port=9999,
        home=str(tmp_path),
        token_env="MISSING_TOK",
    )
    with (
        patch.object(cli, "_daemonize", side_effect=AssertionError("must not fork before auth")),
        patch.dict(os.environ, {"BACMAP_DEBUG": "0", "BACMAP_WEB_AUTH": "bearer"}, clear=False),
        pytest.raises(SystemExit),
    ):
        cli._run_web(bad_args)
    assert json.loads((tmp_path / "web.daemon.json").read_text(encoding="utf-8"))["host"] == "127.0.0.1"

    # _run_restart must exit non-zero if _stop_web_daemon fails
    (tmp_path / "web.daemon.json").write_text('{"host":"127.0.0.1","port":"corrupt"}', encoding="utf-8")
    with patch.object(cli, "_stop_web_daemon", return_value=1), pytest.raises(SystemExit):
        cli._run_restart(
            argparse.Namespace(host="", port=0, token_env="", home=str(tmp_path), timeout=0.1)
        )


def test_w4_s2_1_restore_force_clears_stale_wal_sidecars(tmp_path: Path) -> None:
    """restore --force must clear stale -wal/-shm sidecars so stale frames cannot overwrite restored DB."""
    home = tmp_path / "home"
    home.mkdir()
    db = home / "tasks.sqlite"
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    con.execute("INSERT INTO t VALUES (1, 'good_backup')")
    con.commit()
    con.close()

    out = tmp_path / "backup.zip"
    ops.backup(argparse.Namespace(home=str(home), out=str(out), with_results=False))

    con2 = sqlite3.connect(db)
    con2.execute("PRAGMA journal_mode=WAL")
    con2.execute("PRAGMA wal_autocheckpoint=0")
    con2.execute("UPDATE t SET v = 'stale_newer' WHERE id = 1")
    con2.commit()
    wal_bytes = (home / "tasks.sqlite-wal").read_bytes()
    shm_path = home / "tasks.sqlite-shm"
    shm_bytes = shm_path.read_bytes() if shm_path.exists() else b""
    con2.close()
    (home / "tasks.sqlite-wal").write_bytes(wal_bytes)
    if shm_bytes:
        shm_path.write_bytes(shm_bytes)

    ops.restore(argparse.Namespace(home=str(home), from_zip=str(out), force=True))
    with sqlite3.connect(db) as con3:
        assert con3.execute("SELECT id, v FROM t").fetchall() == [(1, "good_backup")]
    assert not (home / "tasks.sqlite-wal").exists()
    assert not (home / "tasks.sqlite-shm").exists()


def test_w4_s2_2_restore_atomic_staging_strict_manifest_and_no_zip_symlinks(
    tmp_path: Path,
) -> None:
    """restore must stage atomically, require valid manifest hashes/coverage, and reject zip symlinks."""
    live = tmp_path / "live"
    live.mkdir()
    (live / "config.toml").write_text("GOOD\n", encoding="utf-8")
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as z:
        z.writestr("config.toml", "TAMPERED\n")
        z.writestr(
            "backup_manifest.json",
            json.dumps(
                {
                    "schema": "bacmap.backup_manifest/1",
                    "files": [{"path": "config.toml", "size": 9, "sha256": "0" * 64}],
                }
            ),
        )
    with pytest.raises(SystemExit):
        ops.restore(argparse.Namespace(home=str(live), from_zip=str(bad_zip), force=True))
    assert (live / "config.toml").read_text(encoding="utf-8") == "GOOD\n"

    bypass = tmp_path / "bypass.zip"
    with zipfile.ZipFile(bypass, "w") as z:
        z.writestr("config.toml", "TAMPERED\n")
        z.writestr("unlisted.txt", "EXTRA\n")
        z.writestr(
            "backup_manifest.json",
            json.dumps(
                {
                    "schema": "bacmap.backup_manifest/1",
                    "files": [{"path": "config.toml", "sha256": ""}],
                }
            ),
        )
    with pytest.raises(SystemExit):
        ops.restore(
            argparse.Namespace(home=str(tmp_path / "out2"), from_zip=str(bypass), force=False)
        )

    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as z:
        info = zipfile.ZipInfo("evil_link")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(info, "/etc/passwd")
    with pytest.raises(SystemExit):
        ops.restore(
            argparse.Namespace(home=str(tmp_path / "out3"), from_zip=str(sym_zip), force=False)
        )


def test_w4_s2_3_compact_expand_and_repair_aliases_confinement_and_quarantine(
    tmp_path: Path,
) -> None:
    """compact/expand must never follow symlinks or traverse; repair_flat_aliases must skip .purging-*."""
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_text("KEEP_ME", encoding="utf-8")
    home = tmp_path / "home"
    run1 = home / "results" / "runs" / "r1"
    (run1 / "S1" / "annotation").mkdir(parents=True)
    (run1 / "S1" / "annotation" / "bakta").symlink_to(outside)

    compact_run_artifacts(run1, ["S1"])
    assert victim.is_file()
    assert not (outside / "victim.txt.gz").exists()

    other = home / "results" / "runs" / "r2" / "S2" / "annotation"
    other.mkdir(parents=True)
    (other / "annotation.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        compact_run_artifacts(run1, ["../r2/S2"])
    with pytest.raises(ValueError):
        expand_run_artifacts(run1, ["../r2/S2"])
    assert (other / "annotation.json").is_file()

    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET", encoding="utf-8")
    (run1 / "S3" / "annotation" / "bakta").mkdir(parents=True)
    (run1 / "S3" / "annotation" / "bakta" / "leak.txt").symlink_to(secret)
    compact_run_artifacts(run1, ["S3"])
    assert not (run1 / "S3" / "annotation" / "bakta" / "leak.txt.gz").exists()

    with pytest.raises(ValueError):
        run_results_dir(home, "../escape")

    # repair_flat_aliases must skip hidden .purging-* quarantine directories
    quarantine_rep = home / "results" / "runs" / ".r_old.purging-deadbeef" / "SQ" / "report"
    quarantine_rep.mkdir(parents=True)
    (quarantine_rep / "SQ_report.html").write_text("<html></html>", encoding="utf-8")
    broken_run = home / "results" / "runs" / "r_incomplete" / "SQ"
    broken_run.mkdir(parents=True)
    (home / "results" / "SQ").symlink_to("runs/r_incomplete/SQ")
    repair_flat_aliases(home)
    assert ".purging-" not in str((home / "results" / "SQ").resolve())


def test_w4_s2_4_backup_restore_preserves_catalog_personal_pipelines_and_result_aliases(
    tmp_path: Path,
) -> None:
    """backup + restore must preserve samples.tsv, personal.json, custom pipelines, and result symlinks."""
    src = tmp_path / "src"
    (src / "workflows" / "bacmap" / "config").mkdir(parents=True)
    (src / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tspecies\nS1\tSAL\n", encoding="utf-8"
    )
    (src / "personal.json").write_text(
        json.dumps({"version": 1, "username": "owner", "key_hash": "h"}), encoding="utf-8"
    )
    (src / "config" / "pipelines").mkdir(parents=True)
    (src / "config" / "pipelines" / "custom.yaml").write_text(
        "name: custom\n", encoding="utf-8"
    )
    rep = src / "results" / "runs" / "t1" / "S1" / "report"
    rep.mkdir(parents=True)
    (rep / "S1_summary.json").write_text(
        json.dumps({"sample": "S1", "steps": {}}), encoding="utf-8"
    )
    (src / "results" / "S1").symlink_to("runs/t1/S1")

    out = tmp_path / "full.zip"
    ops.backup(argparse.Namespace(home=str(src), out=str(out), with_results=True))
    dst = tmp_path / "restored"
    ops.restore(argparse.Namespace(home=str(dst), from_zip=str(out), force=False))

    assert (dst / "workflows" / "bacmap" / "config" / "samples.tsv").is_file()
    assert (dst / "personal.json").is_file()
    assert (dst / "config" / "pipelines" / "custom.yaml").is_file()
    assert (dst / "results" / "S1").is_symlink()
    assert sample_detail(dst, "S1") is not None


def test_w4_s2_5_runs_manifest_verify_compare_and_safe_id_guards(tmp_path: Path) -> None:
    """verify_run_manifest must reject cross-run substitution & traversal; compare_runs must diff workflow."""
    runs_root = tmp_path / "runs"
    run_a = runs_store.AnalysisRun(
        run_id="run-A", workflow="bacmap", finished_at=datetime.now(UTC)
    )
    run_a.manifest_sha256 = runs_store.compute_manifest_sha256(run_a)
    run_b = runs_store.AnalysisRun(
        run_id="run-B", workflow="snv", finished_at=datetime.now(UTC)
    )
    run_b.manifest_sha256 = runs_store.compute_manifest_sha256(run_b)
    manifest_b = runs_store.write_manifest(run_b, runs_root)

    (runs_root / "run-A").mkdir(parents=True)
    (runs_root / "run-A" / "run_manifest.json").write_text(
        manifest_b.read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert runs_store.verify_run_manifest("run-A", runs_root) is False
    assert runs_store.verify_run_manifest("../runs/run-B", runs_root) is False

    diff = runs_store.compare_runs(run_a, run_b)
    assert diff["same_provenance"] is False
    assert "workflow" in diff["changed_categories"]

    with pytest.raises(ValueError):
        runs_store.write_manifest(
            runs_store.AnalysisRun(run_id="..", workflow="bacmap"), runs_root
        )


def test_w4_s2_6_events_prune_rejects_negative_days_and_compares_utc_instants(
    tmp_path: Path,
) -> None:
    """events prune must reject negative days and compare true UTC instants across offsets and Z."""
    db = tmp_path / "tasks.sqlite"
    log = EventLog(db)
    log.append(EventType.TASK_STEP, task_id="t1")

    with pytest.raises(ValueError):
        log.prune(older_than_days=-7)
    with pytest.raises(SystemExit):
        ops.events_prune(argparse.Namespace(home=str(tmp_path), days=-7, json=True))
    assert len(log.list()) == 1

    now = datetime.now(UTC)
    keep_23h = (now - timedelta(hours=23)).astimezone(timezone(timedelta(hours=-5))).isoformat()
    drop_25h = (now - timedelta(hours=25)).astimezone(timezone(timedelta(hours=8))).isoformat()
    now_z = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM events")
        c.executemany(
            "INSERT INTO events (event_id, type, occurred_at, actor, data_class, payload_json)"
            " VALUES (?,?,?,?,?,?)",
            [
                ("keep_23h", "task.step", keep_23h, "a", 0, "{}"),
                ("drop_25h", "task.step", drop_25h, "a", 0, "{}"),
                ("now_z", "task.step", now_z, "a", 0, "{}"),
            ],
        )
    assert log.prune(older_than_days=1) == 1
    assert {e.event_id for e in log.list()} == {"keep_23h", "now_z"}
    assert log.prune(older_than_days=0) == 2
    assert log.list() == []


def test_w4_s2_b1_sqlite_readonly_uri_handles_hash_and_question_mark_paths(
    tmp_path: Path,
) -> None:
    """SQLite read-only URIs must percent-encode '#' and '?' so backup/ro-connect never truncate."""
    tricky = tmp_path / "dir#1?v=2"
    tricky.mkdir()
    db = tricky / "test.sqlite"
    m1 = (Migration(1, "init", ("CREATE TABLE items (id INTEGER PRIMARY KEY)",)),)
    m2 = (
        *m1,
        Migration(2, "add_col", ("ALTER TABLE items ADD COLUMN name TEXT",)),
    )
    migrate(db, m1)
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO items (id) VALUES (42)")
    # Read-only connect must read row 42, not truncate at '#'
    conn = connect_sqlite(db, read_only=True, wal=False, foreign_keys=False)
    try:
        assert conn.execute("SELECT id FROM items").fetchall()[0]["id"] == 42
    finally:
        conn.close()

    # Upgrading triggers _backup(db, 1), which must produce a non-empty backup with items table
    migrate(db, m2)
    bak = tricky / "test.sqlite.bak-v1"
    assert bak.is_file()
    with sqlite3.connect(bak) as c:
        assert c.execute("SELECT id FROM items").fetchall() == [(42,)]
    assert schema_version(tricky / "missing.sqlite") == 0
    assert not (tricky / "missing.sqlite").exists()
