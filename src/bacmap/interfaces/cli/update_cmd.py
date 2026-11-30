"""``bacmap update``：升级代码、依赖与数据库 schema（ADR-13 的运维入口）。

设计取舍：

- **只升级，不做迁移魔术**：代码用 ``git pull --ff-only``，依赖在 ``pixi.toml`` /
  ``pixi.lock`` 变化时才重装，数据库用各 store 已声明的编号迁移（迁移本身负责备份、
  IMMEDIATE 事务与拒绝降级，本命令只负责“列出待迁移项 → 触发 → 报告”）；
- **可预演**：``--check`` 只读地报告本地/远端提交、依赖是否变化、待迁移库与条数；
- **不猜路径**：先读安装器写的 ``$BACMAP_HOME/install.json``，再按源码布局 /
  pixi 环境布局推断 checkout，找不到就给可执行的报错（``bacmap update --repo``）；
- **谨慎重启**：只有检测到正在运行的 Web 守护进程时才重启（``--no-restart`` 可关），
  重启发生在代码与迁移都完成之后，用新代码拉起；
- **可脚本化**：``--json`` 输出一份结构化报告，``--dry-run`` 只打印计划。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from bacmap.interfaces.i18n import T

_INSTALL_META = "install.json"
_DEPS_FILES = ("pixi.toml", "pixi.lock", "pyproject.toml")


# ── 定位 checkout ───────────────────────────────────────────────────────────
def _looks_like_checkout(path: Path) -> bool:
    return (path / ".git").exists() and (path / "pyproject.toml").is_file()


def _repo_from_install_meta(home: Path) -> Path | None:
    meta = home / _INSTALL_META
    if not meta.is_file():
        return None
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    raw = str(data.get("repo_dir") or "")
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    return candidate if _looks_like_checkout(candidate) else None


def _repo_from_source_layout() -> Path | None:
    # 可编辑安装：bacmap.__file__ = <repo>/src/bacmap/interfaces/cli/update_cmd.py
    candidate = Path(__file__).resolve().parents[3]
    return candidate if _looks_like_checkout(candidate) else None


def _repo_from_executable() -> Path | None:
    # pixi 环境：<repo>/.pixi/envs/default/bin/bacmap
    exe = Path(sys.argv[0]).resolve()
    for parent in exe.parents:
        if _looks_like_checkout(parent):
            return parent
    return None


def repo_root(home: Path) -> Path | None:
    for finder in (_repo_from_install_meta, lambda h: _repo_from_source_layout()):
        found = finder(home)
        if found is not None:
            return found
    return _repo_from_executable()


# ── git ─────────────────────────────────────────────────────────────────────
def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=120,
            check=check,
        )
    except FileNotFoundError as exc:  # pragma: no cover - 环境缺 git
        raise SystemExit(
            T("git is required for `bacmap update`", "`bacmap update` 需要 git")
        ) from exc


def _git_out(repo: Path, *args: str) -> str:
    return _git(repo, *args).stdout.strip()


def git_state(repo: Path) -> dict[str, Any]:
    branch = _git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    head = _git_out(repo, "rev-parse", "--short", "HEAD")
    dirty = bool(_git_out(repo, "status", "--porcelain"))
    upstream = _git(
        repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False
    ).stdout.strip()
    return {"branch": branch, "head": head, "dirty": dirty, "upstream": upstream}


def remote_behind(repo: Path, upstream: str) -> int | None:
    """落后多少个提交；无 upstream（离线/游离 HEAD）返回 None。"""
    if not upstream:
        return None
    _git(repo, "fetch", "--quiet", check=False)
    out = _git_out(repo, "rev-list", "--count", f"HEAD..{upstream}")
    try:
        return int(out)
    except ValueError:
        return None


def deps_changed(repo: Path, old: str, new: str) -> bool:
    diff = _git(repo, "diff", "--name-only", f"{old}..{new}", check=False).stdout
    touched = {line.strip() for line in diff.splitlines() if line.strip()}
    return any(name in touched for name in _DEPS_FILES)


# ── migrations ──────────────────────────────────────────────────────────────
def migration_report(home: Path) -> list[dict[str, Any]]:
    """每个已存在的库：当前版本、最新版本、待迁移条数。"""
    from bacmap.store.schema import pending_migrations, schema_targets

    rows: list[dict[str, Any]] = []
    for db_path, migrations in schema_targets(home):
        if not db_path.is_file():
            continue
        latest = len(migrations)
        try:
            pending = pending_migrations(db_path, migrations)
        except Exception as exc:  # 库损坏/版本超前：如实报告，不中断整个升级
            rows.append(
                {
                    "db": str(db_path.relative_to(home)),
                    "current": None,
                    "latest": latest,
                    "pending": 0,
                    "error": str(exc),
                }
            )
            continue
        rows.append(
            {
                "db": str(db_path.relative_to(home)),
                "current": latest - len(pending),
                "latest": latest,
                "pending": len(pending),
                "pending_names": [m.name for m in pending],
            }
        )
    return rows


def apply_migrations(home: Path) -> list[dict[str, Any]]:
    from bacmap.store.migrations import migrate
    from bacmap.store.schema import schema_targets

    applied: list[dict[str, Any]] = []
    for db_path, migrations in schema_targets(home):
        if not db_path.is_file():
            continue
        before = len(migrations) - len(_pending(db_path, migrations))
        after = migrate(db_path, migrations)
        applied.append(
            {
                "db": str(db_path.relative_to(home)),
                "from": before,
                "to": after,
                "changed": after != before,
            }
        )
    return applied


def _pending(db_path: Path, migrations: Any) -> list[Any]:
    from bacmap.store.schema import pending_migrations

    return pending_migrations(db_path, migrations)


# ── 重启 ───────────────────────────────────────────────────────────────────
def web_daemon_running(home: Path) -> bool:
    pid_path = home / "web.pid"
    if not pid_path.is_file():
        return False
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        import os

        os.kill(pid, 0)
    except OSError:
        return False
    return True


def restart_daemon(home: Path) -> bool:
    """用新代码重新拉起守护进程（沿用 daemon 状态里的 host/port）。"""
    result = subprocess.run(
        [sys.executable, "-m", "bacmap.interfaces.cli", "restart", "--home", str(home)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        print(T("  restart failed: ", "  重启失败：") + (detail[-1] if detail else "?"))
    return result.returncode == 0


# ── CLI ────────────────────────────────────────────────────────────────────
def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser(
        "update",
        help=T(
            "update code, dependencies and database schema",
            "升级代码、依赖与数据库 schema",
        ),
    )
    p.add_argument(
        "--check",
        action="store_true",
        help=T("report what would change; change nothing", "只报告将发生的变化，不做改动"),
    )
    p.add_argument(
        "--repo",
        default="",
        help=T(
            "explicit checkout path (default: auto-detect)",
            "显式指定 checkout 路径（默认自动探测）",
        ),
    )
    p.add_argument(
        "--force",
        action="store_true",
        help=T("allow updating a checkout with local changes", "允许在工作区有改动时升级"),
    )
    p.add_argument(
        "--skip-deps",
        action="store_true",
        help=T("never run `pixi install`", "不执行 pixi install"),
    )
    p.add_argument(
        "--no-restart",
        action="store_true",
        help=T("do not restart the running web daemon", "不重启正在运行的 Web 守护进程"),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help=T("print the plan only", "只打印计划"),
    )
    add_home(p)
    add_json(p)
    p.set_defaults(func=run_update)


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _emit_check(report: dict[str, Any], *, behind: int | None, deps_pending: bool) -> None:
    print(T(f"checkout : {report['repo']}", f"代码目录 : {report['repo']}"))
    print(
        T(
            f"branch   : {report['branch']} @ {report['head']}",
            f"分支     : {report['branch']} @ {report['head']}",
        )
    )
    if behind is None:
        print(
            T(
                "remote   : no upstream (offline or detached HEAD)",
                "远端     : 无 upstream（离线或游离 HEAD）",
            )
        )
    elif behind == 0:
        print(T("remote   : up to date", "远端     : 已是最新"))
    else:
        print(T(f"remote   : {behind} commit(s) behind", f"远端     : 落后 {behind} 个提交"))
    print(
        T(
            f"deps     : {'pixi install needed' if deps_pending else 'unchanged'}",
            f"依赖     : {'需要 pixi install' if deps_pending else '未变化'}",
        )
    )
    _print_databases(report["databases"])


def _update_code(
    repo: Path, state: dict[str, Any], behind: int | None, args: argparse.Namespace
) -> bool:
    if behind is None:
        print(T("no upstream configured; code left as is", "未配置 upstream；跳过代码更新"))
        return False
    if behind == 0:
        print(T("code already up to date", "代码已是最新"))
        return False
    if state["dirty"] and not args.force:
        raise SystemExit(
            T(
                f"{repo} has local changes; commit/stash them or pass --force",
                f"{repo} 有未提交改动；请先提交/暂存，或加 --force",
            )
        )
    if args.dry_run:
        print(T(f"would pull {behind} commit(s)", f"将拉取 {behind} 个提交"))
        return False
    pull = _git(repo, "pull", "--ff-only", check=False)
    if pull.returncode != 0:
        raise SystemExit(
            T(
                "git pull failed:\n" + (pull.stderr or pull.stdout).strip(),
                "git pull 失败：\n" + (pull.stderr or pull.stdout).strip(),
            )
        )
    print(T(f"pulled {behind} commit(s)", f"已拉取 {behind} 个提交"))
    return True


def _update_deps(repo: Path, *, needed: bool, args: argparse.Namespace) -> bool:
    if args.skip_deps:
        print(T("dependencies skipped (--skip-deps)", "已跳过依赖（--skip-deps）"))
        return False
    if not needed:
        print(T("dependencies unchanged", "依赖未变化"))
        return False
    pixi = shutil.which("pixi")
    if pixi is None:
        print(
            T(
                "pixi not found; run `pixi install` manually",
                "未找到 pixi；请手动执行 pixi install",
            )
        )
        return False
    if args.dry_run:
        print(T("would run pixi install", "将执行 pixi install"))
        return False
    print(T("installing dependencies (pixi install)…", "正在安装依赖（pixi install）…"))
    result = subprocess.run([pixi, "install", "--manifest-path", str(repo / "pixi.toml")])
    if result.returncode != 0:
        raise SystemExit(T("pixi install failed", "pixi install 失败"))
    return True


def _update_databases(
    home: Path, rows: list[dict[str, Any]], args: argparse.Namespace
) -> list[dict[str, Any]]:
    pending_total = sum(int(row["pending"]) for row in rows)
    if pending_total == 0:
        print(T("database schema up to date", "数据库 schema 已是最新"))
        return []
    if args.dry_run:
        print(T(f"would apply {pending_total} migration(s)", f"将执行 {pending_total} 条迁移"))
        return []
    applied = apply_migrations(home)
    for row in applied:
        if row["changed"]:
            print(
                T(
                    f"  {row['db']}: v{row['from']} → v{row['to']}",
                    f"  {row['db']}：v{row['from']} → v{row['to']}",
                )
            )
    return applied


def _maybe_restart(home: Path, args: argparse.Namespace) -> bool:
    if args.no_restart:
        print(T("web daemon not restarted (--no-restart)", "未重启 Web 守护进程（--no-restart）"))
        return False
    if not web_daemon_running(home):
        print(T("web daemon not running; nothing to restart", "Web 守护进程未运行，无需重启"))
        return False
    if args.dry_run:
        print(T("would restart the web daemon", "将重启 Web 守护进程"))
        return False
    restarted = restart_daemon(home)
    if restarted:
        print(T("web daemon restarted", "Web 守护进程已重启"))
    return restarted


def run_update(args: argparse.Namespace) -> None:
    home = Path(args.home).expanduser()
    as_json = bool(getattr(args, "json", False))

    repo = Path(args.repo).expanduser() if args.repo else repo_root(home)
    if repo is None:
        raise SystemExit(
            T(
                "cannot locate the bacmap checkout; pass --repo PATH "
                "(or run the installer, which records it in $BACMAP_HOME/install.json)",
                "找不到 bacmap 代码目录；请用 --repo PATH 指定"
                "（或先用安装脚本安装，它会把路径写进 $BACMAP_HOME/install.json）",
            )
        )

    state = git_state(repo)
    behind = remote_behind(repo, state["upstream"])
    deps_pending = False
    if behind:
        old = _git_out(repo, "rev-parse", "HEAD")
        target = _git_out(repo, "rev-parse", state["upstream"]) if state["upstream"] else ""
        if target:
            deps_pending = deps_changed(repo, old, target)
    databases = migration_report(home)

    report: dict[str, Any] = {
        "repo": str(repo),
        "branch": state["branch"],
        "head": state["head"],
        "upstream": state["upstream"],
        "dirty": state["dirty"],
        "behind": behind,
        "deps_changed": deps_pending,
        "databases": databases,
        "code_updated": False,
        "deps_updated": False,
        "migrations_applied": [],
        "restarted": False,
    }

    if args.check:
        if not as_json:
            _emit_check(report, behind=behind, deps_pending=deps_pending)
        _emit(report, as_json)
        return

    report["code_updated"] = _update_code(repo, state, behind, args)
    report["deps_updated"] = _update_deps(repo, needed=deps_pending, args=args)
    report["migrations_applied"] = _update_databases(home, databases, args)
    report["restarted"] = _maybe_restart(home, args)
    _emit(report, as_json)


def _print_databases(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print(T("databases : none created yet", "数据库   : 尚未创建"))
        return
    for row in rows:
        if row.get("error"):
            print(T(f"  {row['db']}: {row['error']}", f"  {row['db']}：{row['error']}"))
        else:
            state = (
                T(f"v{row['current']} → v{row['latest']}", f"v{row['current']} → v{row['latest']}")
                if row["pending"]
                else T(f"v{row['current']} (current)", f"v{row['current']}（最新）")
            )
            print(f"  {row['db']}: {state}")
