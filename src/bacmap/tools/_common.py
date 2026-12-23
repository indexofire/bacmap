"""Shared infrastructure for tool handlers.

Holds config aliases, subprocess helpers, the Biopython availability check,
and the tool_handler catch-all decorator. Submodules import the names they
need so tests can monkeypatch them per-module.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from bacmap.config import (
    BACMAP_HOME as _BACMAP_HOME,
)
from bacmap.config import (
    DB_PATH as _DEFAULT_DB_PATH,
)
from bacmap.config import (
    RESULTS_DIR as _RESULTS_DIR,
)

# ADR-03：解释器与工具取自当前运行环境（pixi 激活后即正确）。
# 旧名 PIXI_PYTHON/PIXI_BIN 保留（handlers 与测试 monkeypatch 引用）。
# 数据类路径（results / DB / workflows）一律来自 bacmap.config，本模块不再
# 暴露 _PROJECT_ROOT——包内脚本经 __file__ 定位属代码资源，非数据路径。

PIXI_PYTHON = sys.executable
PIXI_BIN = str(Path(PIXI_PYTHON).resolve().parent)

__all__ = [
    "_BIOPYTHON_AVAILABLE",
    "_DEFAULT_DB_PATH",
    "_PIXI_ENV",
    "_RESULTS_DIR",
    "_detect_format",
    "_ensure_biopython",
    "_resolve_path",
    "_run_cmd",
    "_run_project_script",
    "_validate_input_file",
    "_validate_sample_id",
    "_which_or_error",
    "logger",
    "tool_handler",
]

logger = logging.getLogger(__name__)

_BIOPYTHON_AVAILABLE: bool | None = None


_PIXI_ENV: dict[str, str] = dict(os.environ)
_PIXI_ENV["PATH"] = ":".join([PIXI_BIN, _PIXI_ENV.get("PATH", "")])


def _run_project_script(script_name: str, args: list[str], timeout: int = 3600) -> str:
    """Run a script from scripts/ with pixi PATH injected. Returns stdout or error JSON."""
    env = dict(_PIXI_ENV)
    src_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = src_root + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    cmd = [PIXI_PYTHON, str(Path(__file__).resolve().parent / "_scripts" / script_name), *args]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    if result.returncode != 0:
        return json.dumps({"error": f"{script_name} failed", "stderr": result.stderr[-500:]})
    return result.stdout


def _ensure_biopython() -> bool:
    """Return True if Biopython can be imported; never installs at runtime."""
    global _BIOPYTHON_AVAILABLE
    if _BIOPYTHON_AVAILABLE is not None:
        return _BIOPYTHON_AVAILABLE
    try:
        import Bio  # noqa: F401
    except ImportError:
        logger.error(
            "Biopython is not installed in this environment; "
            "install project dependencies with `pixi install` instead of runtime pip"
        )
        _BIOPYTHON_AVAILABLE = False
        return False
    _BIOPYTHON_AVAILABLE = True
    return True


def _which_or_error(cmd: str) -> str | None:
    """Return path to cmd or None. Caller shows a helpful error."""
    return shutil.which(cmd)


def _resolve_path(p: str) -> str:
    """Expand ~ and make absolute."""
    return os.path.abspath(os.path.expanduser(p))


def _detect_format(path: str, hint: str = "auto") -> str:
    ext = Path(path).suffix.lower().lstrip(".")
    aliases = {
        "fa": "fasta",
        "fna": "fasta",
        "ffn": "fasta",
        "faa": "fasta",
        "frn": "fasta",
        "fq": "fastq",
        "gb": "genbank",
        "gbk": "genbank",
    }
    fmt = aliases.get(ext, ext)
    if hint != "auto":
        return hint
    return fmt if fmt else "fasta"


def _run_cmd(
    cmd: list[str],
    timeout: int = 3600,
    *,
    max_stdout: int | None = 8000,
) -> dict[str, Any]:
    """Run a subprocess, return {returncode, stdout, stderr}."""
    logger.info("Running: %s", " ".join(cmd))
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_PIXI_ENV,
    )
    stdout = (
        proc.stdout[-max_stdout:]
        if max_stdout is not None and len(proc.stdout) > max_stdout
        else proc.stdout
    )
    return {
        "returncode": proc.returncode,
        "stdout": stdout,
        "stderr": proc.stderr[-4000:] if len(proc.stderr) > 4000 else proc.stderr,
    }


def tool_handler[F: Callable[..., str]](func: F) -> F:
    """Catch-all wrapper for tool handlers.

    Handlers with their own try/except keep their error paths; this decorator
    only catches otherwise-unhandled exceptions, logging them and returning
    an {"error": ...} JSON string so a handler never raises into the caller.
    """

    @functools.wraps(func)
    def wrapper(args: dict[str, Any], **kwargs: Any) -> str:
        try:
            return func(args, **kwargs)
        except Exception as e:
            logger.exception("%s failed", func.__name__)
            # 错误信封只报异常类型：异常原文常含宿主绝对路径，经 MCP 进入客户端
            # 与 LLM 工具上下文（信息泄漏面，L2）；排障细节看服务日志的完整堆栈。
            return json.dumps(
                {"error": f"{func.__name__} failed: {type(e).__name__}"}, ensure_ascii=False
            )

    return cast(F, wrapper)


# P2-2（安全，沿袭 scripts/_common.validate_sample_name 决策）：LLM 可控的
# sample_id 直接进路径拼接，绝对路径/遍历串可读取任意 *_summary.json 形文件。
# 白名单 ^[A-Za-z0-9._-]+$ 在单一入口收敛全部 summary 读取 handler；
# 路径仍由各 handler 用本模块 _RESULTS_DIR 拼接（保持测试沙箱可注入）。
_SAMPLE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_sample_id(sample_id: str) -> bool:
    """summary 读取前的 sample_id 白名单校验（不过 → handler 返回错误 JSON）。

    正则本身允许 ``.``/``..``（它们是合法字符），但这两个名字会逃出样本目录
    （``results/../report``），因此单独拒绝。
    """
    if not sample_id or sample_id in (".", ".."):
        return False
    return _SAMPLE_ID_RE.match(sample_id) is not None


_SENSITIVE_SYSTEM_ROOTS = tuple(
    Path(p)
    for p in (
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/lib",
        "/lib64",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/sys",
        "/usr",
        "/var",
    )
)
_SENSITIVE_COMPONENTS = frozenset(
    {".ssh", ".gnupg", ".aws", ".kube", ".docker", ".password-store"}
)


def _configured_allowed_roots() -> tuple[Path, ...]:
    """Optional explicit root allowlist from BACMAP_ALLOWED_ROOTS / BACMAP_TOOL_ALLOWED_ROOTS."""
    raw = (
        os.environ.get("BACMAP_TOOL_ALLOWED_ROOTS")
        or os.environ.get("BACMAP_ALLOWED_ROOTS")
        or ""
    ).strip()
    if not raw:
        return ()
    roots: list[Path] = []
    for entry in raw.split(os.pathsep):
        token = entry.strip()
        if token:
            roots.append(Path(token).expanduser().resolve())
    home_root = Path(_BACMAP_HOME).expanduser().resolve()
    if home_root not in roots:
        roots.append(home_root)
    return tuple(roots)


def _validate_input_file(
    raw_path: str,
    *,
    not_found_label: str = "File",
) -> tuple[Path | None, str]:
    """Resolve and confine a tool input file path.

    Rejects control characters, sensitive system/credential paths, non-regular
    files (directories/devices/FIFOs), and escapes outside configured allowed
    roots when ``BACMAP_ALLOWED_ROOTS``/``BACMAP_TOOL_ALLOWED_ROOTS`` is set.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, f"{not_found_label} not found: {raw_path}"
    if any(ord(ch) < 32 for ch in raw_path):
        return None, f"Invalid {not_found_label.lower()} path: control characters are not allowed"

    resolved = Path(raw_path).expanduser().resolve()
    if resolved == Path(resolved.anchor):
        return None, f"Access denied: refusing sensitive system path ({not_found_label.lower()})"
    if any(resolved == root or root in resolved.parents for root in _SENSITIVE_SYSTEM_ROOTS):
        return None, f"Access denied: refusing sensitive system path ({not_found_label.lower()})"
    if {p.lower() for p in resolved.parts} & _SENSITIVE_COMPONENTS:
        return (
            None,
            f"Access denied: refusing sensitive credential path ({not_found_label.lower()})",
        )

    allowed = _configured_allowed_roots()
    if allowed and not any(resolved == root or root in resolved.parents for root in allowed):
        return None, f"Access denied: {not_found_label.lower()} path is outside allowed roots"

    try:
        st = resolved.stat()
    except OSError:
        return None, f"{not_found_label} not found: {resolved}"
    if not stat.S_ISREG(st.st_mode):
        return None, f"{not_found_label} not found (not a regular file): {resolved}"
    return resolved, ""
