"""`docs/install.sh` 的静态与行为约定（发布为 https://bacmap.dev/install.sh）。

只做低成本检查：语法、帮助/版本、i18n 覆盖、非交互守卫、dry-run 计划，
以及 CI 依赖的「绝不阻塞在提示上」。真正的安装流程靠人工/发布前冒烟。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "docs" / "install.sh"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    base = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        # 隔离宿主环境影响
        "BACMAP_SKIP_DOCTOR": "1",
    }
    if env:
        base.update(env)
    for key in ("BACMAP_INSTALL_LANG", "BACMAP_INSTALL_MODE", "BACMAP_INSTALL_DIR"):
        base.pop(key, None)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,  # 模拟 `curl | bash`（stdin 不是终端）
        env=base,
    )


def test_script_is_present_and_executable_syntax():
    assert SCRIPT.is_file()
    res = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_help_and_version():
    help_out = _run("--help")
    assert help_out.returncode == 0
    for flag in ("--lang", "--mode", "--dry-run", "--uninstall", "--skip-deps", "--skip-db"):
        assert flag in help_out.stdout
    # 默认安装目录是隐藏目录（不再污染 $HOME 顶层）
    assert "~/.bacmap" in help_out.stdout

    ver = _run("--version")
    assert ver.returncode == 0
    assert ver.stdout.startswith("install.sh ")


def test_git_is_optional_and_falls_back_to_a_source_archive():
    """缺 git 时不能卡在 preflight：应改用源码归档安装。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert "BACMAP_TARBALL_URL" in src
    assert "archive/refs/heads/main.tar.gz" in src
    # 默认安装拉最新发布 tag（不是移动的 main）；归档回退仍保留。
    assert "ls-remote --tags --refs --sort=-v:refname" in src
    assert "archive/refs/tags/$LATEST_TAG.tar.gz" in src
    assert "--branch \"$LATEST_TAG\"" in src
    # git 不再是硬性依赖（curl 才是）
    assert "for cmd in git curl" not in src
    assert "command -v curl" in src
    assert "fetch_tarball" in src


def test_non_interactive_without_mode_explains_itself():
    """`curl | bash` 没有终端又没给 --mode 时：给出可复制的命令行，而不是默默安装。"""
    res = _run("--dry-run")
    assert res.returncode == 1
    combined = res.stdout + res.stderr
    assert "--mode workstation" in combined
    assert "--mode lab" in combined


def test_dry_run_plans_without_touching_the_system(tmp_path: Path):
    target = tmp_path / "bacmap-dry"
    res = _run(
        "--yes",
        "--dry-run",
        "--lang",
        "zh",
        "--mode",
        "lab",
        "--dir",
        str(target),
        "--port",
        "8899",
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        env={"HOME": str(tmp_path / "home")},
    )
    assert res.returncode == 0, res.stderr
    out = res.stdout
    # 中文界面 + 计划内容
    assert "安装方案" in out
    assert "lab" in out
    # dry-run 必须不落盘：目录/配置/入口都不应出现
    assert not target.exists()
    home = tmp_path / "home"
    assert not (home / ".local/bin/bacmap").exists()
    assert not (home / ".config/bacmap/install.env").exists()


@pytest.mark.parametrize("lang,needle", [("en", "Install mode"), ("zh", "安装模式")])
def test_language_switch(lang: str, needle: str, tmp_path: Path):
    res = _run(
        "--yes",
        "--dry-run",
        "--lang",
        lang,
        "--mode",
        "workstation",
        "--dir",
        str(tmp_path / "d"),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        env={"HOME": str(tmp_path / "h")},
    )
    # --yes 时不打印菜单，但横幅/阶段标题应已本地化
    combined = res.stdout + res.stderr
    assert ("installer" if lang == "en" else "安装向导") in combined
    assert res.returncode == 0


def test_shims_add_the_pixi_environment_to_path():
    """Doctor/Snakemake must find gside/gspec/gmlst from the installed env."""
    src = SCRIPT.read_text(encoding="utf-8")
    assert 'PATH="$INSTALL_DIR/.pixi/envs/default/bin:$PATH"' in src
    assert 'PATH="$INSTALL_DIR/.pixi/envs/default/bin:$PATH" "$BACMAP_BIN"' in src


def test_non_loopback_bind_requires_lab_accounts(tmp_path: Path):
    wildcard = "0.0.0.0"  # noqa: S104 — test input, not a listener
    res = _run(
        "--yes",
        "--dry-run",
        "--mode",
        "workstation",
        "--bind",
        wildcard,
        "--dir",
        str(tmp_path / "d"),
        "--skip-deps",
        env={"HOME": str(tmp_path / "h")},
    )
    assert res.returncode == 1
    assert "lab mode" in (res.stdout + res.stderr)

    ok = _run(
        "--yes",
        "--dry-run",
        "--mode",
        "lab",
        "--bind",
        wildcard,
        "--dir",
        str(tmp_path / "d"),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
        env={"HOME": str(tmp_path / "h")},
    )
    assert ok.returncode == 0, ok.stderr
    combined = ok.stdout + ok.stderr
    assert wildcard in combined
    assert "External bind" in combined


def test_database_download_is_opt_in(tmp_path: Path):
    base = [
        "--yes",
        "--dry-run",
        "--mode",
        "lab",
        "--dir",
        str(tmp_path / "d"),
        "--skip-deps",
        "--no-start",
        "--no-systemd",
    ]
    default = _run(*base, env={"HOME": str(tmp_path / "h1")})
    assert default.returncode == 0
    assert "db      : skip" in default.stdout

    with_db = _run(*base, "--with-db", env={"HOME": str(tmp_path / "h2")})
    assert with_db.returncode == 0
    assert "db      : full" in with_db.stdout

    core = _run(*base, "--db-profile", "core", env={"HOME": str(tmp_path / "h3")})
    assert core.returncode == 0
    assert "db      : core" in core.stdout
    standard = _run(
        *base,
        "--db-profile",
        "standard",
        "--typing-species",
        "SAL,ECO",
        "--typing-mode",
        "mlst",
        env={"HOME": str(tmp_path / "h4")},
    )
    assert standard.returncode == 0
    assert "db      : standard" in standard.stdout
    assert "typing  : SAL,ECO (mlst)" in standard.stdout


def test_prompts_use_dev_tty_for_pipe_installs():
    """`curl ... | bash` 时 stdin 是脚本本身：交互必须走 /dev/tty。"""
    src = SCRIPT.read_text(encoding="utf-8")
    assert "/dev/tty" in src
    assert "read -r ans <&" in src
