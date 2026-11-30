"""`bacmap update` 的只读与安全检查（不跑真实升级）。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from bacmap.interfaces.cli.update_cmd import (
    deps_changed,
    git_state,
    migration_report,
    remote_behind,
    repo_root,
)
from bacmap.store.migrations import (
    Migration,
    MigrationError,
    migrate,
    schema_version,
)
from bacmap.store.schema import pending_migrations, schema_targets


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """一个带 upstream 的 checkout（origin 是本地 bare 仓库）。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    # bare 仓库默认 HEAD=refs/heads/master，克隆会拿不到分支
    subprocess.run(
        ["git", "-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/main"], check=True
    )
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    (work / "pyproject.toml").write_text("[project]\nname='bacmap'\n", encoding="utf-8")
    (work / "pixi.lock").write_text("version: 1\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "-u", "origin", "main")
    return work


def _commit_upstream(work: Path, name: str, content: str) -> None:
    scratch = work.parent / "scratch"
    subprocess.run(["git", "clone", "-q", str(work.parent / "origin.git"), str(scratch)], check=True)
    _git(scratch, "config", "user.email", "t@example.com")
    _git(scratch, "config", "user.name", "t")
    (scratch / name).write_text(content, encoding="utf-8")
    _git(scratch, "add", "-A")
    _git(scratch, "commit", "-q", "-m", f"touch {name}")
    _git(scratch, "push", "-q", "origin", "main")


class TestRepoDetection:
    def test_repo_root_finds_this_checkout(self, tmp_path: Path):
        """源码布局下应能定位到仓库根（有 .git + pyproject.toml）。"""
        found = repo_root(tmp_path)
        assert found is not None and (found / ".git").exists()

    def test_repo_root_prefers_install_metadata(self, tmp_path: Path, checkout: Path):
        (tmp_path / "install.json").write_text(
            json.dumps({"repo_dir": str(checkout)}), encoding="utf-8"
        )
        assert repo_root(tmp_path) == checkout


class TestGitState:
    def test_behind_and_deps_detection(self, checkout: Path):
        assert remote_behind(checkout, "origin/main") == 0
        _commit_upstream(checkout, "pixi.lock", "version: 2\n")
        assert remote_behind(checkout, "origin/main") == 1
        old = _git(checkout, "rev-parse", "HEAD")
        new = _git(checkout, "rev-parse", "origin/main")
        assert deps_changed(checkout, old, new) is True

    def test_dirty_flag(self, checkout: Path):
        (checkout / "notes.txt").write_text("x", encoding="utf-8")
        assert git_state(checkout)["dirty"] is True

    def test_no_upstream_returns_none(self, checkout: Path):
        _git(checkout, "checkout", "-q", "--detach", "HEAD")
        assert remote_behind(checkout, git_state(checkout)["upstream"]) is None


class TestMigrations:
    def test_pending_migrations_reports_only_unapplied(self, tmp_path: Path):
        db = tmp_path / "x.sqlite"
        migrations = [
            Migration(1, "t1", ("CREATE TABLE a (id INTEGER)",)),
            Migration(2, "t2", ("ALTER TABLE a ADD COLUMN b TEXT",)),
        ]
        assert migrate(db, migrations) == 2
        assert schema_version(db) == 2
        assert pending_migrations(db, migrations) == []

        # 拒绝降级：库版本高于代码已知版本时 migrate 直接报错
        with pytest.raises(MigrationError):
            migrate(db, migrations[:1])

        db2 = tmp_path / "y.sqlite"
        migrate(db2, migrations[:1])
        pending = pending_migrations(db2, migrations)
        assert [m.version for m in pending] == [2]

    def test_pending_empty_for_missing_database(self, tmp_path: Path):
        assert pending_migrations(tmp_path / "nope.sqlite", [Migration(1, "x", ())]) == []

    def test_schema_targets_cover_known_files(self, tmp_path: Path):
        names = {db.name for db, _ in schema_targets(tmp_path)}
        assert {"tasks.sqlite", "gom.sqlite", "runs.sqlite", "bacmap.sqlite"} <= names

    def test_migration_report_skips_missing_databases(self, tmp_path: Path):
        assert migration_report(tmp_path) == []
        migrate(tmp_path / "tasks.sqlite", schema_targets(tmp_path)[0][1])
        rows = migration_report(tmp_path)
        assert [r["db"] for r in rows] == ["tasks.sqlite"]
        assert rows[0]["pending"] == 0
