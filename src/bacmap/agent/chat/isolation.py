"""外部 Harness 子进程隔离（ADR-16 / ADR-21）。

外部智能体是不可信执行体：绝不让其继承 Web/MCP 服务环境变量或默认以
``BACMAP_HOME`` 为 cwd。子进程环境只保留最小基础变量 + 配置显式声明的
``env``；未显式配置工作目录时使用 ``BACMAP_HOME`` 之外的独立空临时目录。
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import threading
from pathlib import Path

from bacmap.agent.chat.config import ExternalAgentConfig

# Minimal environment needed to find executables and run normal CLI tooling.
_ENV_ALLOWLIST = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "TERM",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
)

_FORBIDDEN_ENV_NAMES = frozenset({"BACMAP_HOME", "BACMAP_CONFIG"})
_FORBIDDEN_ENV_PREFIXES = ("BACMAP_WEB_", "BACMAP_MCP_", "BACMAP_DEBUG")

_WORKSPACES: dict[tuple[str, str], Path] = {}
_WORKSPACE_LOCK = threading.Lock()


def _safe_path(path: Path) -> Path | None:
    try:
        return path.resolve()
    except OSError:
        return None


def _unsafe_against_home(path: Path, home: Path) -> bool:
    """True when ``path`` is home itself, an ancestor of home, or inside home."""
    resolved = _safe_path(path)
    home_resolved = _safe_path(home)
    if resolved is None or home_resolved is None:
        return True
    return (
        resolved == home_resolved
        or resolved in home_resolved.parents
        or home_resolved in resolved.parents
    )


def _create_isolated_workspace(home: Path) -> Path:
    """Create a fresh 0700 workspace outside BACMAP_HOME (and not its ancestor)."""
    for base in (None, Path(os.sep) / "tmp"):
        try:
            created = Path(tempfile.mkdtemp(prefix="bacmap-harness-", dir=base))
        except OSError:
            continue
        if not _unsafe_against_home(created, home):
            return created
        shutil.rmtree(created, ignore_errors=True)
    raise ValueError("无法在 BACMAP_HOME 之外创建隔离的外部工作目录")


def external_workspace(home: Path, session_id: str) -> Path:
    """Per-process-per-session neutral workspace, cached until process exit."""
    home_resolved = Path(home).resolve()
    key = (str(home_resolved), session_id)
    with _WORKSPACE_LOCK:
        cached = _WORKSPACES.get(key)
        if cached is not None and cached.is_dir() and not _unsafe_against_home(
            cached, home_resolved
        ):
            return cached
        workspace = _create_isolated_workspace(home_resolved)
        _WORKSPACES[key] = workspace
        return workspace


def resolve_external_workdir(
    home: Path, cfg: ExternalAgentConfig, *, session_id: str
) -> Path:
    """Return validated explicit workdir, else a neutral isolated workspace."""
    home_resolved = Path(home).resolve()
    if cfg.workdir:
        raw = Path(cfg.workdir).expanduser()
        if not raw.is_absolute():
            raise ValueError(
                "外部后端 workdir 必须是 BACMAP_HOME 之外的绝对路径"
            )
        resolved = _safe_path(raw)
        if resolved is None or _unsafe_against_home(resolved, home_resolved):
            raise ValueError(
                "外部后端 workdir 不得是 BACMAP_HOME 或其祖先/子目录"
            )
        if resolved.exists() and not resolved.is_dir():
            raise ValueError("外部后端 workdir 不是目录")
        resolved.mkdir(parents=True, exist_ok=True, mode=0o700)
        return resolved
    return external_workspace(home_resolved, session_id)


def build_external_env(
    cfg: ExternalAgentConfig, workspace: Path
) -> dict[str, str]:
    """Minimal whitelisted child env: no inherited secrets or BACMAP_* vars."""
    env: dict[str, str] = {
        key: os.environ[key]
        for key in _ENV_ALLOWLIST
        if isinstance(os.environ.get(key), str)
    }
    # Isolate HOME from the service account's ~/.bacmap / credentials.
    env["HOME"] = str(workspace)
    for key, value in (cfg.env or {}).items():
        if not isinstance(key, str) or not key.strip():
            continue
        if not isinstance(value, str):
            continue
        if key in _FORBIDDEN_ENV_NAMES or key.startswith(_FORBIDDEN_ENV_PREFIXES):
            continue
        env[key] = value
    for key in list(env):
        if key in _FORBIDDEN_ENV_NAMES or key.startswith(_FORBIDDEN_ENV_PREFIXES):
            env.pop(key, None)
    return env


def cleanup_external_workspace(home: Path, session_id: str) -> None:
    """Remove and delete the isolated temp workspace created for a session."""
    home_resolved = _safe_path(Path(home))
    key = (str(home_resolved) if home_resolved is not None else str(home), session_id)
    with _WORKSPACE_LOCK:
        workspace = _WORKSPACES.pop(key, None)
    if workspace is not None:
        shutil.rmtree(workspace, ignore_errors=True)


def _cleanup_workspaces() -> None:
    with _WORKSPACE_LOCK:
        paths = list(_WORKSPACES.values())
        _WORKSPACES.clear()
    for path in paths:
        shutil.rmtree(path, ignore_errors=True)


atexit.register(_cleanup_workspaces)
