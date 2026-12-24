"""`bacmap update`：只跟随发布 tag 的升级契约（不跑真实安装）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from bacmap.interfaces.cli.db_inventory import schema_targets
from bacmap.interfaces.cli.main import build_parser
from bacmap.interfaces.cli.update_cmd import (
    _apply_release,
    _update_deps,
    deps_changed,
    env_tool_drift,
    fetch_tags,
    find_pixi,
    head_tag,
    installed_bio_tool_versions,
    installed_environments,
    latest_tag,
    list_tags,
    plan_update,
    repo_root,
)
from bacmap.store.migrations import Migration, MigrationError, migrate
from bacmap.store.schema import pending_migrations


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit(repo: Path, name: str, content: str, tag: str = "") -> None:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"touch {name}")
    if tag:
        _git(repo, "tag", tag)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """带 origin 的 checkout；origin 上有一个发布 tag v0.1.0。"""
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
    _commit(work, "README.md", "v0.1.0\n", tag="v0.1.0")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "-u", "origin", "main")
    _git(work, "push", "-q", "--tags", "origin")
    return work


def _publish_tag(work: Path, tag: str, *, deps: bool = False) -> None:
    """在 origin 上补一个发布 tag（另开 clone，避免污染被测 checkout）。"""
    scratch = work.parent / f"scratch-{tag}"
    subprocess.run(
        ["git", "clone", "-q", str(work.parent / "origin.git"), str(scratch)], check=True
    )
    _git(scratch, "config", "user.email", "t@example.com")
    _git(scratch, "config", "user.name", "t")
    if deps:
        (scratch / "pixi.lock").write_text(f"version: {tag}\n", encoding="utf-8")
    else:
        (scratch / "notes.md").write_text(tag, encoding="utf-8")
    _git(scratch, "add", "-A")
    _git(scratch, "commit", "-q", "-m", f"release {tag}")
    _git(scratch, "tag", tag)
    _git(scratch, "push", "-q", "origin", "main")
    _git(scratch, "push", "-q", "--tags", "origin")


class TestRepoDetection:
    def test_repo_root_finds_this_checkout(self, tmp_path: Path):
        found = repo_root(tmp_path)
        assert found is not None and (found / ".git").exists()


class TestTagListing:
    def test_latest_tag_uses_semver_order(self, checkout: Path):
        _publish_tag(checkout, "v0.1.9")
        _publish_tag(checkout, "v0.1.10")
        fetch_tags(checkout)  # 新 tag 只在 origin 上，先取回本地
        names = [tag for tag, _ in list_tags(checkout)]
        assert names[:2] == ["v0.1.10", "v0.1.9"]  # 字符串排序会错成 v0.1.9 在前
        assert latest_tag(checkout) == "v0.1.10"

    def test_head_tag_none_after_local_commit(self, checkout: Path):
        assert head_tag(checkout) == "v0.1.0"
        _commit(checkout, "wip.md", "wip")
        assert head_tag(checkout) is None


class TestPlan:
    def test_update_available(self, checkout: Path, tmp_path: Path):
        _publish_tag(checkout, "v0.1.1", deps=True)
        plan = plan_update(checkout, tmp_path / "home")
        assert plan["action"] == "update"
        assert plan["target_tag"] == "v0.1.1"
        assert plan["behind"] == 1
        assert plan["deps_changed"] is True

    def test_already_on_latest(self, checkout: Path, tmp_path: Path):
        assert plan_update(checkout, tmp_path / "home")["action"] == "none"

    def test_local_commits_ahead_are_not_installed(self, checkout: Path, tmp_path: Path):
        _commit(checkout, "wip.md", "wip")
        plan = plan_update(checkout, tmp_path / "home")
        assert plan["action"] == "ahead"
        assert plan["ahead"] == 1

    def test_deps_unchanged_between_tags(self, checkout: Path, tmp_path: Path):
        _publish_tag(checkout, "v0.1.2")
        assert plan_update(checkout, tmp_path / "home")["deps_changed"] is False

    def test_no_tags(self, tmp_path: Path):
        repo = tmp_path / "plain"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        _git(repo, "config", "user.email", "t@example.com")
        _git(repo, "config", "user.name", "t")
        (repo / "pyproject.toml").write_text("[project]\nname='bacmap'\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "init")
        assert plan_update(repo, tmp_path / "home")["action"] == "no_tags"


class TestApply:
    def _args(self, **overrides):
        argv = ["update", "--skip-deps", "--no-restart"]
        for key in overrides:
            argv.append(f"--{key.replace('_', '-')}")
        return build_parser().parse_args(argv)

    def test_apply_checks_out_tag(self, checkout: Path, tmp_path: Path):
        _publish_tag(checkout, "v0.1.1")
        plan = plan_update(checkout, tmp_path / "home")
        assert _apply_release(checkout, plan, self._args()) is True
        assert _git(checkout, "describe", "--tags", "--exact-match", "HEAD") == "v0.1.1"

    def test_dirty_checkout_refuses_without_force(self, checkout: Path, tmp_path: Path):
        _publish_tag(checkout, "v0.1.1")
        (checkout / "local.txt").write_text("uncommitted", encoding="utf-8")
        plan = plan_update(checkout, tmp_path / "home")
        with pytest.raises(SystemExit) as exc:
            _apply_release(checkout, plan, self._args())
        assert "local changes" in str(exc.value.code) or "未提交改动" in str(exc.value.code)

    def test_dirty_checkout_force_switches(self, checkout: Path, tmp_path: Path):
        _publish_tag(checkout, "v0.1.1")
        (checkout / "local.txt").write_text("uncommitted", encoding="utf-8")
        plan = plan_update(checkout, tmp_path / "home")
        assert _apply_release(checkout, plan, self._args(force=True)) is True
        assert _git(checkout, "describe", "--tags", "--exact-match", "HEAD") == "v0.1.1"

    def test_ahead_plan_is_not_applied(self, checkout: Path, tmp_path: Path):
        _commit(checkout, "wip.md", "wip")
        plan = plan_update(checkout, tmp_path / "home")
        head_before = _git(checkout, "rev-parse", "HEAD")
        assert _apply_release(checkout, plan, self._args()) is False
        assert _git(checkout, "rev-parse", "HEAD") == head_before


class TestMigrations:
    def test_pending_migrations_reports_only_unapplied(self, tmp_path: Path):
        db = tmp_path / "x.sqlite"
        migrations = [
            Migration(1, "t1", ("CREATE TABLE a (id INTEGER)",)),
            Migration(2, "t2", ("ALTER TABLE a ADD COLUMN b TEXT",)),
        ]
        assert migrate(db, migrations) == 2
        assert pending_migrations(db, migrations) == []
        # 拒绝降级：库版本高于代码已知版本时 migrate 直接报错
        with pytest.raises(MigrationError):
            migrate(db, migrations[:1])

        db2 = tmp_path / "y.sqlite"
        migrate(db2, migrations[:1])
        assert [m.version for m in pending_migrations(db2, migrations)] == [2]

    def test_pending_empty_for_missing_database(self, tmp_path: Path):
        assert pending_migrations(tmp_path / "nope.sqlite", [Migration(1, "x", ())]) == []

    def test_schema_targets_cover_known_files(self, tmp_path: Path):
        names = {db.name for db, _ in schema_targets(tmp_path)}
        assert {"tasks.sqlite", "gom.sqlite", "runs.sqlite", "bacmap.sqlite"} <= names

    def test_deps_changed_detects_lockfile(self, checkout: Path):
        _publish_tag(checkout, "v0.1.1", deps=True)
        fetch_tags(checkout)
        assert deps_changed(checkout, "HEAD", "v0.1.1") is True


def _write_fake_dist(
    env_dir: Path, name: str, version: str, *, commit_id: str = "", py: str = "3.12"
) -> None:
    dist = env_dir / "lib" / f"python{py}" / "site-packages" / f"{name}-{version}.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    if commit_id:
        (dist / "direct_url.json").write_text(
            f'{{"url": "https://example.com/{name}.git", '
            f'"vcs_info": {{"vcs": "git", "commit_id": "{commit_id}"}}}}',
            encoding="utf-8",
        )


class TestPixiSyncAndToolDrift:
    def test_fetch_tags_updates_moved_remote_tag(self, checkout: Path):
        # Move v0.1.0 on origin to a newer commit (force-retagged release).
        scratch = checkout.parent / "scratch-retag"
        subprocess.run(
            ["git", "clone", "-q", str(checkout.parent / "origin.git"), str(scratch)],
            check=True,
        )
        _git(scratch, "config", "user.email", "t@example.com")
        _git(scratch, "config", "user.name", "t")
        (scratch / "pixi.toml").write_text('[pypi-dependencies]\ngspec = "==0.11.1"\n')
        _git(scratch, "add", "-A")
        _git(scratch, "commit", "-q", "-m", "retag v0.1.0")
        _git(scratch, "tag", "-f", "v0.1.0")
        _git(scratch, "push", "-q", "origin", "main")
        _git(scratch, "push", "-q", "--force", "origin", "refs/tags/v0.1.0")
        expected_sha = _git(scratch, "rev-parse", "v0.1.0^{commit}")

        assert fetch_tags(checkout) is True
        assert _git(checkout, "rev-parse", "v0.1.0^{commit}") == expected_sha

    def test_find_pixi_falls_back_to_home_pixi_bin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake_home = tmp_path / "home"
        pixi_bin = fake_home / ".pixi" / "bin" / "pixi"
        pixi_bin.parent.mkdir(parents=True)
        pixi_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        pixi_bin.chmod(0o755)
        monkeypatch.delenv("BACMAP_PIXI_BIN", raising=False)
        monkeypatch.delenv("PIXI_BIN", raising=False)
        monkeypatch.delenv("PIXI_HOME", raising=False)
        monkeypatch.setattr("bacmap.interfaces.cli.update_cmd.shutil.which", lambda _: None)
        monkeypatch.setattr("bacmap.interfaces.cli.update_cmd.Path.home", lambda: fake_home)
        assert find_pixi() == str(pixi_bin)

    def test_tool_drift_detected_across_default_and_taxonomy_envs(
        self, checkout: Path, tmp_path: Path
    ):
        (checkout / "pixi.toml").write_text(
            '[pypi-dependencies]\n'
            'gmlst = "==0.6.4"\n'
            'gside = "==0.2.6"\n'
            'gspec = "==0.11.1"\n'
            'gaxis = { git = "https://github.com/indexofire/gaxis.git", rev = "d6d8821" }\n'
            '\n'
            '[feature.taxonomy.pypi-dependencies]\n'
            'gside = "==0.2.6"\n'
            '\n'
            '[environments]\n'
            'taxonomy = { features = ["taxonomy"], no-default-feature = true }\n'
            'recomb = { features = ["recomb"], no-default-feature = true }\n',
            encoding="utf-8",
        )
        default_env = checkout / ".pixi" / "envs" / "default"
        tax_env = checkout / ".pixi" / "envs" / "taxonomy"
        _write_fake_dist(default_env, "gmlst", "0.6.3")
        _write_fake_dist(default_env, "gside", "0.2.6")
        _write_fake_dist(default_env, "gspec", "0.10.6")
        _write_fake_dist(default_env, "gaxis", "0.1.0", commit_id="3db0d47abcdef")
        _write_fake_dist(tax_env, "gside", "0.2.4")

        assert installed_environments(checkout) == ["default", "taxonomy"]
        drifts = env_tool_drift(checkout)
        by_key = {(d["env"], d["package"]): d for d in drifts}
        assert by_key[("default", "gmlst")]["installed"] == "0.6.3"
        assert by_key[("default", "gmlst")]["expected"] == "0.6.4"
        assert by_key[("default", "gspec")]["installed"] == "0.10.6"
        assert by_key[("default", "gspec")]["expected"] == "0.11.1"
        assert by_key[("default", "gaxis")]["expected"] == "@d6d8821"
        assert by_key[("taxonomy", "gside")]["installed"] == "0.2.4"
        assert ("default", "gside") not in by_key

        # Even when already on the latest tag, drifted tools trigger deps_changed=True.
        plan = plan_update(checkout, tmp_path / "home")
        assert plan["action"] == "none"
        assert plan["deps_changed"] is True
        assert installed_bio_tool_versions(checkout)["gspec"] == "0.10.6"

    def test_update_deps_syncs_all_installed_envs_with_locked(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ):
        (checkout / "pixi.toml").write_text(
            '[pypi-dependencies]\ngspec = "==0.11.1"\n'
            '[feature.taxonomy.pypi-dependencies]\ngside = "==0.2.6"\n'
            '[environments]\n'
            'taxonomy = { features = ["taxonomy"], no-default-feature = true }\n',
            encoding="utf-8",
        )
        _write_fake_dist(checkout / ".pixi" / "envs" / "default", "gspec", "0.10.6")
        _write_fake_dist(checkout / ".pixi" / "envs" / "taxonomy", "gside", "0.2.4")

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr("bacmap.interfaces.cli.update_cmd.find_pixi", lambda: "/opt/bin/pixi")
        monkeypatch.setattr("bacmap.interfaces.cli.update_cmd.subprocess.run", fake_run)

        args = build_parser().parse_args(["update", "--no-restart"])
        updated, synced = _update_deps(checkout, {"deps_changed": False}, args)
        assert updated is True
        assert synced == ["default", "taxonomy"]
        assert calls == [
            ["/opt/bin/pixi", "install", "--manifest-path", str(checkout / "pixi.toml"), "--locked"],
            [
                "/opt/bin/pixi",
                "install",
                "--manifest-path",
                str(checkout / "pixi.toml"),
                "--locked",
                "-e",
                "taxonomy",
            ],
        ]

    def test_update_deps_errors_loudly_when_pixi_missing(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr("bacmap.interfaces.cli.update_cmd.find_pixi", lambda: None)
        args = build_parser().parse_args(["update", "--sync-deps", "--no-restart"])
        with pytest.raises(SystemExit) as exc:
            _update_deps(checkout, {"deps_changed": True}, args)
        assert "pixi" in str(exc.value.code).lower()
