"""``bacmap update``：升级到**发布 tag**（不做分支 pull）。

策略（用户裁定）：

- 只认 tag（默认 ``v*``，按语义版本倒序取最新）。**不跟踪分支 HEAD**——`main` 上
  未发布的提交不会被装上，避免把半成品带到生产；
- 已显式 ``--tag`` 时按指定发布装（允许降级，但会打醒目提示，schema 降级仍被拒绝）；
- 本地 HEAD 已有提交在最新 tag 之上（开发分支）时默认**不动**，只报告；
- 依赖只在 ``pixi.toml`` / ``pixi.lock`` / ``pyproject.toml`` 有变化时重装；
- 数据库按各 store 已声明的编号迁移（ADR-13：备份、IMMEDIATE 事务、拒绝降级）；
- 检测到 Web 守护进程在跑时用新代码重启（``--no-restart`` 关闭）。

``--check`` 只读报告；``--list`` 列可用发布；``--dry-run`` 只打印计划；``--json`` 结构化。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.interfaces.i18n import T

_INSTALL_META = "install.json"
_DEPS_FILES = ("pixi.toml", "pixi.lock", "pyproject.toml")
_TAG_GLOB = "v*"
_BIO_TOOLS = ("gmlst", "gside", "gspec", "gseek", "gmeta", "gaxis")
_EXACT_SPEC_RE = re.compile(r"^==\s*([0-9A-Za-z._+-]+)$")
_NORM_PKG_RE = re.compile(r"[-_.]+")
_RESTART_TIMEOUT_S = 60
_PIXI_INSTALL_TIMEOUT_S = 1800
_MIGRATION_TIMEOUT_S = 300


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
    # parents[0]=cli, [1]=interfaces, [2]=bacmap, [3]=src, [4]=<repo>
    candidate = Path(__file__).resolve().parents[4]
    return candidate if _looks_like_checkout(candidate) else None


def _repo_from_executable() -> Path | None:
    # pixi 环境：<repo>/.pixi/envs/default/bin/bacmap
    exe = Path(sys.argv[0]).resolve()
    for parent in exe.parents:
        if _looks_like_checkout(parent):
            return parent
    return None


def repo_root(home: Path) -> Path | None:
    found = _repo_from_install_meta(home)
    if found is not None:
        return found
    found = _repo_from_source_layout()
    if found is not None:
        return found
    return _repo_from_executable()


# ── git ─────────────────────────────────────────────────────────────────────
def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(repo), *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=check,
        )
    except FileNotFoundError as exc:  # pragma: no cover - 环境缺 git
        raise SystemExit(
            T("git is required for `bacmap update`", "`bacmap update` 需要 git")
        ) from exc
    except subprocess.TimeoutExpired as exc:
        if check:
            raise SystemExit(
                T(
                    f"git command timed out after {exc.timeout:g}s: {' '.join(args)}",
                    f"git 命令超时（{exc.timeout:g}s）：{' '.join(args)}",
                )
            ) from exc
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=124,
            stdout="",
            stderr=f"timed out after {exc.timeout:g}s",
        )


def _git_out(repo: Path, *args: str) -> str:
    return _git(repo, *args, check=False).stdout.strip()


def fetch_tags(repo: Path, *, quiet: bool = False) -> bool:
    """从 origin 同步发布 tag（带 ``--force``，避免远端重打/移动 tag 时本地静默卡旧）。"""
    result = _git(repo, "fetch", "--tags", "--force", "--quiet", "origin", check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        msg = detail[-1] if detail else f"exit {result.returncode}"
        if not quiet:
            safe_print(
                T(
                    f"warning: could not fetch tags from origin ({msg}); using local tags",
                    f"警告：无法从 origin 同步 tag（{msg}），暂用本地 tag",
                )
            )
        return False
    return True


def list_tags(repo: Path) -> list[tuple[str, str]]:
    """发布 tag（``v*``，按语义版本倒序）：[(tag, 日期)]。"""
    out = _git_out(
        repo,
        "for-each-ref",
        "--sort=-v:refname",
        "--format=%(refname:short)\t%(creatordate:short)",
        f"refs/tags/{_TAG_GLOB}",
    )
    rows: list[tuple[str, str]] = []
    for line in out.splitlines():
        name, _, date = line.partition("\t")
        if name:
            rows.append((name, date))
    return rows


def latest_tag(repo: Path) -> str | None:
    tags = list_tags(repo)
    return tags[0][0] if tags else None


def head_tag(repo: Path) -> str | None:
    """HEAD 恰好落在某个 tag 上时返回该 tag，否则 None。"""
    out = _git_out(repo, "describe", "--tags", "--exact-match", "HEAD")
    return out or None


def head_commit(repo: Path) -> str:
    return _git_out(repo, "rev-parse", "--short", "HEAD")


def _is_known_tag(repo: Path, ref: str) -> bool:
    if not ref or ref.startswith("-") or any(ch.isspace() for ch in ref):
        return False
    return (
        _git(
            repo,
            "show-ref",
            "--verify",
            "--quiet",
            f"refs/tags/{ref}",
            check=False,
        ).returncode
        == 0
    )


def commit_of(repo: Path, ref: str) -> str:
    return _git_out(repo, "rev-parse", f"{ref}^{{commit}}")


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return _git(repo, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def commits_between(repo: Path, older: str, newer: str) -> int | None:
    out = _git_out(repo, "rev-list", "--count", f"{older}..{newer}")
    try:
        return int(out)
    except ValueError:
        return None


def deps_changed(repo: Path, older: str, newer: str) -> bool:
    diff = _git(repo, "diff", "--name-only", f"{older}..{newer}", check=False).stdout
    touched = {line.strip() for line in diff.splitlines() if line.strip()}
    return any(name in touched for name in _DEPS_FILES)


# ── pixi 环境与依赖漂移检测 ──────────────────────────────────────────────────
def _norm_pkg(name: str) -> str:
    return _NORM_PKG_RE.sub("-", name).lower()


def find_pixi() -> str | None:
    """定位 pixi 可执行文件：先看显式环境变量与 PATH，再兜底 ``$PIXI_HOME`` 与 ``~/.pixi/bin``。"""
    for env_key in ("BACMAP_PIXI_BIN", "PIXI_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    which = shutil.which("pixi")
    if which:
        return which
    candidates: list[Path] = []
    pixi_home = os.environ.get("PIXI_HOME", "").strip()
    if pixi_home:
        candidates.append(Path(pixi_home).expanduser() / "bin" / "pixi")
    candidates.append(Path.home() / ".pixi" / "bin" / "pixi")
    candidates.append(Path("/usr/local/bin/pixi"))
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _load_pixi_manifest(repo: Path) -> dict[str, Any]:
    manifest = repo / "pixi.toml"
    if not manifest.is_file():
        return {}
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def declared_environments(repo: Path) -> list[str]:
    """返回 ``pixi.toml`` 中声明的环境列表（``default`` 始终排第一）。"""
    data = _load_pixi_manifest(repo)
    envs = ["default"]
    raw_envs = data.get("environments")
    if isinstance(raw_envs, dict):
        for name in raw_envs:
            key = str(name).strip()
            if key and key not in envs:
                envs.append(key)
    return envs


def installed_environments(repo: Path) -> list[str]:
    """返回本 checkout 下实际已安装的 pixi 环境（``default`` + 已存在的具名环境）。"""
    declared = declared_environments(repo)
    envs_dir = repo / ".pixi" / "envs"
    if not envs_dir.is_dir():
        return ["default"]
    found = ["default"]
    for name in declared:
        if name == "default":
            continue
        if (envs_dir / name).is_dir():
            found.append(name)
    return found


def _env_features(data: dict[str, Any], env: str) -> tuple[bool, list[str]]:
    """返回 ``(是否包含 default feature, 附加 feature 列表)``。"""
    if env == "default":
        return True, []
    raw_envs = data.get("environments")
    if not isinstance(raw_envs, dict) or env not in raw_envs:
        return False, []
    entry = raw_envs[env]
    if isinstance(entry, list):
        return True, [str(x) for x in entry]
    if isinstance(entry, dict):
        include_default = not bool(entry.get("no-default-feature", False))
        feats = entry.get("features")
        feat_list = [str(x) for x in feats] if isinstance(feats, list) else []
        return include_default, feat_list
    return False, []


def _extract_pinned_spec(raw: Any) -> tuple[str, str] | None:
    """从 pixi pypi-dependencies 值中提取精确约束：``("version", x)`` 或 ``("rev", sha)``。"""
    if isinstance(raw, str):
        match = _EXACT_SPEC_RE.match(raw.strip())
        if match:
            return ("version", match.group(1))
        return None
    if isinstance(raw, dict):
        rev = str(raw.get("rev") or "").strip()
        if rev:
            return ("rev", rev)
        ver = raw.get("version")
        if isinstance(ver, str):
            match = _EXACT_SPEC_RE.match(ver.strip())
            if match:
                return ("version", match.group(1))
    return None


def pinned_pypi_specs(repo: Path, env: str = "default") -> dict[str, tuple[str, str]]:
    """读取 ``pixi.toml`` 中 ``env`` 精确钉死的 PyPI/git 依赖（如 gmlst/gside/gspec/gaxis）。"""
    data = _load_pixi_manifest(repo)
    if not data:
        return {}
    include_default, features = _env_features(data, env)
    merged: dict[str, Any] = {}
    if include_default:
        top = data.get("pypi-dependencies")
        if isinstance(top, dict):
            merged.update(top)
    all_features = data.get("feature")
    if isinstance(all_features, dict):
        for feat in features:
            feat_tbl = all_features.get(feat)
            if isinstance(feat_tbl, dict):
                feat_pypi = feat_tbl.get("pypi-dependencies")
                if isinstance(feat_pypi, dict):
                    merged.update(feat_pypi)
    pinned: dict[str, tuple[str, str]] = {}
    for pkg, raw in merged.items():
        spec = _extract_pinned_spec(raw)
        if spec is not None:
            pinned[_norm_pkg(str(pkg))] = spec
    return pinned


def _env_site_packages(env_dir: Path) -> Path | None:
    """定位 pixi 环境当前活跃 Python 的 ``site-packages``（避开残留旧 Python 版本目录）。"""
    lib_dir = env_dir / "lib"
    if not lib_dir.is_dir():
        return None
    py_bin = env_dir / "bin" / "python"
    if py_bin.exists():
        try:
            target_name = py_bin.resolve().name
            match = re.match(r"python(\d+\.\d+)", target_name)
            if match:
                preferred = lib_dir / f"python{match.group(1)}" / "site-packages"
                if preferred.is_dir():
                    return preferred
        except OSError:
            pass
    candidates = sorted(
        (p for p in lib_dir.glob("python*/site-packages") if p.is_dir()),
        key=lambda p: [int(x) for x in re.findall(r"\d+", p.parent.name)] or [0],
        reverse=True,
    )
    return candidates[0] if candidates else None


def _installed_dist_info(env_dir: Path) -> dict[str, tuple[str, str]]:
    """扫描环境 ``site-packages/*.dist-info``，返回 ``{norm_name: (version, git_commit_id)}``。"""
    site_pkgs = _env_site_packages(env_dir)
    if site_pkgs is None:
        return {}
    installed: dict[str, tuple[str, str]] = {}
    for dist_dir in site_pkgs.glob("*.dist-info"):
        meta = dist_dir / "METADATA"
        if not meta.is_file():
            continue
        name = ""
        version = ""
        try:
            for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line:
                    break
                if line.startswith("Name:"):
                    name = line.partition(":")[2].strip()
                elif line.startswith("Version:"):
                    version = line.partition(":")[2].strip()
        except OSError:
            continue
        if not name:
            continue
        commit_id = ""
        direct_url = dist_dir / "direct_url.json"
        if direct_url.is_file():
            try:
                du = json.loads(direct_url.read_text(encoding="utf-8"))
                vcs = du.get("vcs_info") if isinstance(du, dict) else None
                if isinstance(vcs, dict):
                    commit_id = str(vcs.get("commit_id") or "")
            except (OSError, json.JSONDecodeError):
                pass
        installed[_norm_pkg(name)] = (version, commit_id)
    return installed


def env_tool_drift(repo: Path, envs: list[str] | None = None) -> list[dict[str, str]]:
    """对比 ``pixi.toml`` 钉死版本与已安装环境中的实际版本，返回所有漂移项。"""
    envs_dir = repo / ".pixi" / "envs"
    if not envs_dir.is_dir():
        return []
    targets = envs if envs is not None else installed_environments(repo)
    drifts: list[dict[str, str]] = []
    for env in targets:
        env_dir = envs_dir / env
        if not env_dir.is_dir():
            continue
        specs = pinned_pypi_specs(repo, env)
        if not specs:
            continue
        installed = _installed_dist_info(env_dir)
        for pkg, (kind, expected) in sorted(specs.items()):
            current = installed.get(pkg)
            if current is None:
                drifts.append(
                    {
                        "env": env,
                        "package": pkg,
                        "installed": "(missing)",
                        "expected": f"@{expected}" if kind == "rev" else expected,
                    }
                )
                continue
            inst_ver, inst_rev = current
            if kind == "version" and inst_ver != expected:
                drifts.append(
                    {
                        "env": env,
                        "package": pkg,
                        "installed": inst_ver or "(unknown)",
                        "expected": expected,
                    }
                )
            elif kind == "rev" and (not inst_rev or not inst_rev.startswith(expected)):
                drifts.append(
                    {
                        "env": env,
                        "package": pkg,
                        "installed": f"@{inst_rev[:7]}" if inst_rev else inst_ver,
                        "expected": f"@{expected}",
                    }
                )
    return drifts


def installed_bio_tool_versions(repo: Path, env: str = "default") -> dict[str, str]:
    """返回 ``env`` 中核心生信包（gmlst/gside/gspec/gseek/gmeta/gaxis）的当前安装版本。"""
    env_dir = repo / ".pixi" / "envs" / env
    if not env_dir.is_dir():
        return {}
    installed = _installed_dist_info(env_dir)
    out: dict[str, str] = {}
    for pkg in _BIO_TOOLS:
        hit = installed.get(pkg)
        if hit is not None:
            ver, rev = hit
            out[pkg] = f"{ver}@{rev[:7]}" if (pkg == "gaxis" and rev) else ver
    return out


# ── migrations ──────────────────────────────────────────────────────────────
def migration_report(home: Path) -> list[dict[str, Any]]:
    """每个已存在的库：当前版本、最新版本、待迁移条数。"""
    from bacmap.interfaces.cli.db_inventory import schema_targets
    from bacmap.store.schema import pending_migrations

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
    from bacmap.interfaces.cli.db_inventory import schema_targets
    from bacmap.store.migrations import migrate
    from bacmap.store.schema import pending_migrations

    applied: list[dict[str, Any]] = []
    for db_path, migrations in schema_targets(home):
        if not db_path.is_file():
            continue
        before = len(migrations) - len(pending_migrations(db_path, migrations))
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


# ── 重启 ───────────────────────────────────────────────────────────────────
def web_daemon_running(home: Path) -> bool:
    from bacmap.interfaces.cli.main import _web_daemon_running

    return _web_daemon_running(home)


def restart_daemon(
    home: Path, *, repo: Path | None = None, quiet: bool = False
) -> bool:
    """用新代码重新拉起守护进程（沿用 daemon 状态里的 host/port）。"""
    env = dict(os.environ)
    if repo is not None and (repo / "src").is_dir():
        prev = env.get("PYTHONPATH", "")
        src_dir = str((repo / "src").resolve())
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{prev}" if prev else src_dir
    try:
        result = subprocess.run(
            [sys.executable, "-m", "bacmap.interfaces.cli", "restart", "--home", str(home)],
            capture_output=True,
            text=True,
            env=env,
            timeout=_RESTART_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        if not quiet:
            safe_print(
                T(
                    f"  restart timed out after {_RESTART_TIMEOUT_S}s",
                    f"  重启超时（超过 {_RESTART_TIMEOUT_S} 秒）",
                )
            )
        return False
    if result.returncode != 0 and not quiet:
        detail = (result.stderr or result.stdout).strip().splitlines()
        safe_print(T("  restart failed: ", "  重启失败：") + (detail[-1] if detail else "?"))
    return result.returncode == 0


# ── 计划 ───────────────────────────────────────────────────────────────────
def plan_update(
    repo: Path, home: Path, *, requested: str = "", quiet: bool = False
) -> dict[str, Any]:
    """算出「当前 → 目标」的差异（只读）。不改变工作区。"""
    fetch_tags(repo, quiet=quiet)
    tags = list_tags(repo)
    current_tag = head_tag(repo)
    current_commit = head_commit(repo)
    target = requested or (tags[0][0] if tags else "")
    envs = installed_environments(repo)
    drift = env_tool_drift(repo, envs)

    plan: dict[str, Any] = {
        "repo": str(repo),
        "current_tag": current_tag or "",
        "current_commit": current_commit,
        "latest_tag": tags[0][0] if tags else "",
        "target_tag": target,
        "tags_available": len(tags),
        "action": "none",
        "behind": 0,
        "ahead": 0,
        "deps_changed": bool(drift),
        "installed_envs": envs,
        "tool_drift": drift,
        "tool_versions": installed_bio_tool_versions(repo),
        "databases": migration_report(home),
    }
    if not target:
        plan["action"] = "no_tags"
        return plan
    if not _is_known_tag(repo, target):
        plan["action"] = "unknown_tag"
        return plan
    target_ref = f"refs/tags/{target}"
    target_commit = commit_of(repo, target_ref)
    if not target_commit:
        plan["action"] = "unknown_tag"
        return plan
    if target_commit == commit_of(repo, "HEAD"):
        return plan  # 已在目标发布上

    target_ancestor = is_ancestor(repo, target_ref, "HEAD")
    if target_ancestor and not requested:
        # 本地已超过最新发布（开发分支）：不降级
        plan["action"] = "ahead"
        plan["ahead"] = commits_between(repo, target_ref, "HEAD") or 0
        return plan

    plan["action"] = "downgrade" if target_ancestor else "update"
    plan["behind"] = (
        (commits_between(repo, target_ref, "HEAD") or 0)
        if target_ancestor
        else (commits_between(repo, "HEAD", target_ref) or 0)
    )
    plan["deps_changed"] = deps_changed(repo, "HEAD", target_ref) or bool(drift)
    return plan


def _print_deps_summary(plan: dict[str, Any]) -> None:
    changed = bool(plan["deps_changed"])
    envs = plan.get("installed_envs") or ["default"]
    env_label = ", ".join(str(e) for e in envs)
    safe_print(
        T(
            f"deps     : {'pixi install needed' if changed else 'unchanged'} (envs: {env_label})",
            f"依赖     : {'需要 pixi install' if changed else '未变化'}（环境：{env_label}）",
        )
    )
    for item in plan.get("tool_drift") or []:
        safe_print(
            f"  [{item['env']}] {item['package']}: {item['installed']} → {item['expected']}"
        )
    versions = plan.get("tool_versions") or {}
    if versions:
        summary = ", ".join(f"{k} {v}" for k, v in versions.items())
        safe_print(T(f"tools    : {summary}", f"生信工具 : {summary}"))


def _print_plan(plan: dict[str, Any]) -> None:
    safe_print(T(f"checkout : {plan['repo']}", f"代码目录 : {plan['repo']}"))
    current = plan["current_tag"] or f"HEAD@{plan['current_commit']}"
    safe_print(T(f"current  : {current}", f"当前版本 : {current}"))
    latest = plan["latest_tag"] or T("(none)", "（无）")
    safe_print(T(f"latest   : {latest}", f"最新发布 : {latest}"))
    action = plan["action"]
    if action == "no_tags":
        safe_print(
            T(
                "publish : no v* tag found in this checkout",
                "发布     : 本 checkout 没有任何 v* tag",
            )
        )
    elif action == "unknown_tag":
        safe_print(
            T(
                f"publish : unknown release tag {plan['target_tag']}",
                f"发布     : 未找到发布 tag {plan['target_tag']}",
            )
        )
    elif action == "ahead":
        safe_print(
            T(
                f"publish : local commits are {plan['ahead']} ahead of the latest tag "
                "(branch work is never installed by update)",
                f"发布     : 本地提交比最新 tag 多 {plan['ahead']} 个"
                "（update 只装发布 tag，不上分支提交）",
            )
        )
    elif plan["target_tag"] and action == "none":
        safe_print(T("publish : already on the target release", "发布     : 已在目标发布上"))
    else:
        verb = "downgrade" if action == "downgrade" else "update"
        safe_print(
            T(
                f"publish : {verb} {plan['target_tag']} ({plan['behind']} commit(s))",
                f"发布     : {'降级到' if action == 'downgrade' else '升级到'}"
                f" {plan['target_tag']}（{plan['behind']} 个提交）",
            )
        )
    _print_deps_summary(plan)
    for row in plan["databases"]:
        if row.get("error"):
            safe_print(T(f"  {row['db']}: {row['error']}", f"  {row['db']}：{row['error']}"))
        elif row["pending"]:
            safe_print(
                T(
                    f"  {row['db']}: v{row['current']} → v{row['latest']} "
                    f"({row['pending']} pending)",
                    f"  {row['db']}：v{row['current']} → v{row['latest']}"
                    f"（待迁移 {row['pending']} 条）",
                )
            )
        else:
            safe_print(
                T(
                    f"  {row['db']}: v{row['current']} (current)",
                    f"  {row['db']}：v{row['current']}（最新）",
                )
            )


# ── CLI ────────────────────────────────────────────────────────────────────
def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser(
        "update",
        help=T(
            "update to the latest release tag (code, deps, schema)",
            "升级到最新发布 tag（代码/依赖/schema）",
        ),
    )
    p.add_argument(
        "--check",
        action="store_true",
        help=T("report what would change; change nothing", "只报告将发生的变化，不做改动"),
    )
    p.add_argument(
        "--list",
        action="store_true",
        help=T("list available release tags", "列出可用发布 tag"),
    )
    p.add_argument(
        "--tag",
        default="",
        help=T(
            "install a specific release tag (allows downgrade)",
            "安装指定发布 tag（允许降级）",
        ),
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
        help=T(
            "allow switching tags with local changes (they are discarded)",
            "允许在有本地改动时切换 tag（改动会被丢弃）",
        ),
    )
    p.add_argument(
        "--skip-deps",
        action="store_true",
        help=T("never run `pixi install`", "不执行 pixi install"),
    )
    p.add_argument(
        "--sync-deps",
        action="store_true",
        help=T(
            "force syncing all installed pixi environments (incl. gmlst/gside/gspec)",
            "强制按 pixi.toml/pixi.lock 同步所有已安装 pixi 环境（含 gmlst/gside/gspec）",
        ),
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
        safe_print_json(payload, indent=2, default=str)


def _pixi_install_cmd(pixi: str, repo: Path, env: str) -> list[str]:
    cmd = [pixi, "install", "--manifest-path", str(repo / "pixi.toml")]
    if (repo / "pixi.lock").is_file():
        cmd.append("--locked")
    if env != "default":
        cmd.extend(["-e", env])
    return cmd


def _update_deps(
    repo: Path, plan: dict[str, Any], args: argparse.Namespace, *, quiet: bool = False
) -> tuple[bool, list[str]]:
    force_sync = bool(getattr(args, "sync_deps", False))
    if args.skip_deps and force_sync:
        raise SystemExit(
            T(
                "--skip-deps and --sync-deps cannot be used together",
                "--skip-deps 与 --sync-deps 不能同时使用",
            )
        )
    if args.skip_deps:
        if not quiet:
            safe_print(T("dependencies skipped (--skip-deps)", "已跳过依赖（--skip-deps）"))
        return False, []
    envs = installed_environments(repo)
    post_drift = env_tool_drift(repo, envs)
    if not (plan["deps_changed"] or post_drift or force_sync):
        if not quiet:
            safe_print(T("dependencies unchanged", "依赖未变化"))
        return False, []
    if args.dry_run:
        if not quiet:
            safe_print(
                T(
                    f"would run pixi install for: {', '.join(envs)}",
                    f"将对以下环境执行 pixi install：{', '.join(envs)}",
                )
            )
        return False, []
    pixi = find_pixi()
    if pixi is None:
        raise SystemExit(
            T(
                "pixi not found in PATH or ~/.pixi/bin; install pixi, set BACMAP_PIXI_BIN, "
                "or pass --skip-deps",
                "在 PATH 与 ~/.pixi/bin 中未找到 pixi；请安装 pixi、设置 BACMAP_PIXI_BIN，"
                "或显式加 --skip-deps 跳过依赖同步",
            )
        )
    synced: list[str] = []
    for env in envs:
        if not quiet:
            safe_print(
                T(
                    f"syncing pixi environment '{env}' (pixi install)…",
                    f"正在同步 pixi 环境「{env}」（pixi install）…",
                )
            )
        try:
            result = subprocess.run(
                _pixi_install_cmd(pixi, repo, env),
                capture_output=quiet,
                text=quiet,
                timeout=_PIXI_INSTALL_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            raise SystemExit(
                T(
                    f"pixi install timed out for environment '{env}' "
                    f"after {_PIXI_INSTALL_TIMEOUT_S}s",
                    f"pixi 环境「{env}」依赖同步超时（超过 {_PIXI_INSTALL_TIMEOUT_S} 秒）",
                )
            ) from exc
        if result.returncode != 0:
            detail_lines = ((result.stderr or "") or (result.stdout or "")).strip().splitlines()
            tail = f": {detail_lines[-1]}" if detail_lines else ""
            raise SystemExit(
                T(
                    f"pixi install failed for environment '{env}'{tail}",
                    f"pixi 环境「{env}」依赖同步失败{tail}",
                )
            )
        synced.append(env)
    versions = installed_bio_tool_versions(repo)
    if versions and not quiet:
        summary = ", ".join(f"{k} {v}" for k, v in versions.items())
        safe_print(T(f"synced tools: {summary}", f"已同步生信工具：{summary}"))
    remaining = env_tool_drift(repo, envs)
    if remaining and not quiet:
        details = "; ".join(
            f"[{d['env']}] {d['package']}={d['installed']} (expected {d['expected']})"
            for d in remaining
        )
        safe_print(
            T(
                f"warning: tool versions still differ from pixi.toml: {details}",
                f"警告：以下工具版本仍与 pixi.toml 不一致：{details}",
            )
        )
    return True, synced


def _run_migrations_subprocess(home: Path, repo: Path | None) -> list[dict[str, Any]]:
    """在全新子进程中按新检出代码重新加载迁移清单并执行迁移。"""
    env = dict(os.environ)
    if repo is not None and (repo / "src").is_dir():
        prev = env.get("PYTHONPATH", "")
        src_dir = str((repo / "src").resolve())
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{prev}" if prev else src_dir
    cmd = [
        sys.executable,
        "-m",
        "bacmap.interfaces.cli.update_cmd",
        "--apply-migrations-json",
        str(home),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=_MIGRATION_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(
            T(
                f"database migration timed out after checkout (>{_MIGRATION_TIMEOUT_S}s)",
                f"切换版本后数据库迁移超时（超过 {_MIGRATION_TIMEOUT_S} 秒）",
            )
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SystemExit(
            T(
                f"database migration failed after checkout:\n{detail}",
                f"切换版本后数据库迁移失败：\n{detail}",
            )
        )
    loaded = json.loads((proc.stdout or "[]").strip() or "[]")
    return loaded if isinstance(loaded, list) else []


def _update_databases(
    home: Path,
    rows: list[dict[str, Any]],
    args: argparse.Namespace,
    *,
    code_updated: bool = False,
    repo: Path | None = None,
    quiet: bool = False,
) -> list[dict[str, Any]]:
    error_rows = [row for row in rows if row.get("error")]
    if error_rows and (not code_updated or args.dry_run):
        detail = "; ".join(f"{r.get('db', '?')}: {r['error']}" for r in error_rows)
        raise SystemExit(
            T(
                f"database schema inspection failed: {detail}",
                f"数据库 schema 检查失败：{detail}",
            )
        )
    pending_total = sum(int(row["pending"]) for row in rows)
    if not code_updated and pending_total == 0:
        if not quiet:
            safe_print(T("database schema up to date", "数据库 schema 已是最新"))
        return []
    if args.dry_run:
        if not quiet:
            safe_print(
                T(f"would apply {pending_total} migration(s)", f"将执行 {pending_total} 条迁移")
            )
        return []
    try:
        applied = (
            _run_migrations_subprocess(home, repo)
            if code_updated
            else apply_migrations(home)
        )
    except (RuntimeError, sqlite3.Error, OSError) as exc:
        raise SystemExit(
            T(f"database migration failed: {exc}", f"数据库迁移失败：{exc}")
        ) from exc
    if not quiet:
        changed_rows = [r for r in applied if r.get("changed")]
        if not changed_rows:
            safe_print(T("database schema up to date", "数据库 schema 已是最新"))
        for row in changed_rows:
            safe_print(
                T(
                    f"  {row['db']}: v{row['from']} → v{row['to']}",
                    f"  {row['db']}：v{row['from']} → v{row['to']}",
                )
            )
    return applied


def _maybe_restart(
    home: Path,
    args: argparse.Namespace,
    *,
    repo: Path | None = None,
    quiet: bool = False,
) -> tuple[bool, bool]:
    """按需重启 Web 守护进程；返回 ``(restarted, attempted)``。"""
    if args.no_restart:
        if not quiet:
            safe_print(
                T(
                    "web daemon not restarted (--no-restart)",
                    "未重启 Web 守护进程（--no-restart）",
                )
            )
        return False, False
    if not web_daemon_running(home):
        if not quiet:
            safe_print(
                T("web daemon not running; nothing to restart", "Web 守护进程未运行，无需重启")
            )
        return False, False
    if args.dry_run:
        if not quiet:
            safe_print(T("would restart the web daemon", "将重启 Web 守护进程"))
        return False, False
    restarted = restart_daemon(home, repo=repo, quiet=quiet)
    if restarted and not quiet:
        safe_print(T("web daemon restarted", "Web 守护进程已重启"))
    return restarted, True


def _apply_release(
    repo: Path, plan: dict[str, Any], args: argparse.Namespace, *, quiet: bool = False
) -> bool:
    """把工作区切到目标 tag（不碰分支）。返回是否发生切换。"""
    if plan["action"] == "none":
        if not quiet:
            safe_print(T("already on the target release", "已在目标发布上"))
        return False
    if plan["action"] == "ahead":
        if not quiet:
            safe_print(
                T(
                    "local commits are ahead of the latest tag; nothing to install "
                    "(update only follows release tags)",
                    "本地提交已超过最新 tag；不会安装分支提交（update 只跟随发布 tag）",
                )
            )
        return False
    if plan["action"] == "no_tags":
        raise SystemExit(
            T(
                "this checkout has no v* release tag; nothing to update to",
                "该 checkout 没有任何 v* 发布 tag，无可升级目标",
            )
        )
    if plan["action"] == "unknown_tag":
        raise SystemExit(
            T(
                f"unknown release tag: {plan['target_tag']}",
                f"未找到指定发布 tag：{plan['target_tag']}",
            )
        )
    if plan["action"] == "downgrade" and not quiet:
        safe_print(
            T(
                f"warning: downgrading from {plan['current_tag'] or plan['current_commit']} "
                f"to {plan['target_tag']}",
                f"警告：从 {plan['current_tag'] or plan['current_commit']} 降级到 "
                f"{plan['target_tag']}",
            )
        )
    dirty = bool(_git_out(repo, "status", "--porcelain"))
    if dirty and not args.force:
        raise SystemExit(
            T(
                f"{repo} has local changes; commit/stash them or pass --force "
                "(local changes will be discarded)",
                f"{repo} 有未提交改动；请先提交/暂存，或加 --force（本地改动会被丢弃）",
            )
        )
    if args.dry_run:
        if not quiet:
            safe_print(T(f"would check out {plan['target_tag']}", f"将切换到 {plan['target_tag']}"))
        return False
    checkout = _git(
        repo,
        "checkout",
        "-q",
        *(["-f"] if dirty else []),
        f"refs/tags/{plan['target_tag']}",
        check=False,
    )
    if checkout.returncode != 0:
        raise SystemExit(
            T(
                "git checkout failed:\n" + (checkout.stderr or checkout.stdout).strip(),
                "git checkout 失败：\n" + (checkout.stderr or checkout.stdout).strip(),
            )
        )
    if not quiet:
        safe_print(
            T(
                f"checked out {plan['target_tag']} ({plan['behind']} commit(s))",
                f"已切换到 {plan['target_tag']}（{plan['behind']} 个提交）",
            )
        )
    return True


def run_update(args: argparse.Namespace) -> None:
    if bool(getattr(args, "skip_deps", False)) and bool(
        getattr(args, "sync_deps", False)
    ):
        raise SystemExit(
            T(
                "--skip-deps and --sync-deps cannot be used together",
                "--skip-deps 与 --sync-deps 不能同时使用",
            )
        )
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
    if not (repo / ".git").exists():
        raise SystemExit(
            T(
                f"not a bacmap git checkout: {repo}",
                f"不是有效的 bacmap git 代码目录：{repo}",
            )
        )

    if args.list:
        fetch_tags(repo, quiet=as_json)
        rows = list_tags(repo)
        current = head_tag(repo)
        if as_json:
            payload = {
                "current": current or "",
                "tags": [{"tag": t, "date": d} for t, d in rows],
            }
            _emit(payload, True)
            return
        if not rows:
            safe_print(T("no v* release tag in this checkout", "该 checkout 没有任何 v* 发布 tag"))
            return
        for tag, date in rows:
            mark = " *" if tag == current else ""
            safe_print(f"  {tag:14s} {date}{mark}")
        return

    plan = plan_update(repo, home, requested=args.tag, quiet=as_json)
    if args.check:
        if not as_json:
            _print_plan(plan)
        _emit(plan, as_json)
        if plan["action"] == "unknown_tag":
            raise SystemExit(1)
        return

    if not as_json:
        _print_plan(plan)
    code_updated = _apply_release(repo, plan, args, quiet=as_json)
    deps_updated, envs_synced = _update_deps(repo, plan, args, quiet=as_json)
    applied = _update_databases(
        home,
        plan["databases"],
        args,
        code_updated=code_updated,
        repo=repo,
        quiet=as_json,
    )
    restarted, restart_attempted = _maybe_restart(
        home, args, repo=repo, quiet=as_json
    )
    _emit(
        {
            **plan,
            "code_updated": code_updated,
            "deps_updated": deps_updated,
            "envs_synced": envs_synced,
            "tool_versions": installed_bio_tool_versions(repo),
            "tool_drift_after": env_tool_drift(repo),
            "migrations_applied": applied,
            "restarted": restarted,
        },
        as_json,
    )
    if restart_attempted and not restarted:
        raise SystemExit(1)


if __name__ == "__main__":
    _cli = argparse.ArgumentParser(add_help=False)
    _cli.add_argument("--apply-migrations-json", default="")
    _ns, _ = _cli.parse_known_args()
    if _ns.apply_migrations_json:
        _res = apply_migrations(Path(_ns.apply_migrations_json).expanduser())
        print(json.dumps(_res, ensure_ascii=False))
