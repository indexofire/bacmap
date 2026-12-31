"""Shared infrastructure for tool handlers.

Holds config aliases, subprocess helpers, the Biopython availability check,
and the tool_handler catch-all decorator. Submodules import the names they
need so tests can monkeypatch them per-module.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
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
    "_validate_output_file",
    "_validate_sample_id",
    "_which_or_error",
    "logger",
    "tool_handler",
]

logger = logging.getLogger(__name__)

_BIOPYTHON_AVAILABLE: bool | None = None


_PIXI_ENV: dict[str, str] = dict(os.environ)
_PIXI_ENV["PATH"] = ":".join([PIXI_BIN, _PIXI_ENV.get("PATH", "")])


_DEFAULT_SUBPROCESS_RUN = subprocess.run


def _scripts_dir() -> Path:
    return Path(__file__).resolve().parent / "_scripts"


def _pgrp_alive(pgid: int) -> bool:
    """Return True if any process still exists in POSIX process group ``pgid``."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pgrp(proc: subprocess.Popen[str], grace: float = 3.0) -> None:
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pgrp_alive(proc.pid):
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=2.0)


def _run_project_script(script_name: str, args: list[str], timeout: int = 7200) -> str:
    """Run a script from scripts/ with pixi PATH injected. Returns stdout or error JSON."""
    env = dict(_PIXI_ENV)
    src_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = src_root + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    cmd = [PIXI_PYTHON, str(_scripts_dir() / script_name), *args]
    if subprocess.run is not _DEFAULT_SUBPROCESS_RUN:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return json.dumps({"error": f"{script_name} timed out after {timeout}s"})
        if result.returncode != 0:
            return json.dumps({"error": f"{script_name} failed", "stderr": result.stderr[-500:]})
        return result.stdout

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_pgrp(proc)
        with contextlib.suppress(Exception):
            proc.communicate(timeout=1.0)
        return json.dumps({"error": f"{script_name} timed out after {timeout}s"})
    except BaseException:
        _terminate_pgrp(proc)
        raise
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    if proc.returncode != 0:
        return json.dumps({"error": f"{script_name} failed", "stderr": (stderr or "")[-500:]})
    return stdout or ""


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


def _detect_format(path: str, hint: str | None = "auto") -> str:
    p = Path(path)
    suffixes = [s.lower() for s in p.suffixes]
    if suffixes and suffixes[-1] == ".gz":
        suffixes.pop()
    ext = suffixes[-1].lstrip(".") if suffixes else ""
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
    clean_hint = str(hint).strip() if hint is not None else ""
    if clean_hint and clean_hint != "auto":
        return clean_hint
    return fmt if fmt else "fasta"


def _run_cmd(
    cmd: list[str],
    timeout: int = 3600,
    *,
    max_stdout: int | None = 8000,
) -> dict[str, Any]:
    """Run a subprocess in an isolated session, returning {returncode, stdout, stderr}."""
    logger.info("Running: %s", " ".join(cmd))
    if subprocess.run is not _DEFAULT_SUBPROCESS_RUN:
        proc_done = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_PIXI_ENV,
        )
        stdout_raw = proc_done.stdout or ""
        stderr_raw = proc_done.stderr or ""
        returncode = proc_done.returncode
    else:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_PIXI_ENV,
            start_new_session=True,
        )
        try:
            stdout_raw, stderr_raw = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate_pgrp(proc)
            with contextlib.suppress(Exception):
                proc.communicate(timeout=1.0)
            raise
        except BaseException:
            _terminate_pgrp(proc)
            raise
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
        stdout_raw = stdout_raw or ""
        stderr_raw = stderr_raw or ""
        returncode = proc.returncode

    stdout = (
        stdout_raw[-max_stdout:]
        if max_stdout is not None and len(stdout_raw) > max_stdout
        else stdout_raw
    )
    return {
        "returncode": returncode,
        "stdout": stdout,
        "stderr": stderr_raw[-4000:] if len(stderr_raw) > 4000 else stderr_raw,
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
_SAMPLE_ID_RE = re.compile(r"\A[A-Za-z0-9._-]+\Z")


def _validate_sample_id(sample_id: str) -> bool:
    """summary 读取前的 sample_id 白名单校验（不过 → handler 返回错误 JSON）。

    正则本身允许 ``.``/``..`` 与前导 ``-``，但前者会逃出样本目录、后者会被外部
    CLI 工具误解析为选项参数（option injection），因此单独拒绝。
    """
    if not sample_id or sample_id in (".", "..") or sample_id.startswith("-"):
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


def _validate_output_file(
    raw_path: str,
    *,
    label: str = "Output file",
) -> tuple[Path | None, str]:
    """Resolve and confine a tool output file path (mirrors ``_validate_input_file``)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, f"Provide '{label.lower()}'."
    if any(ord(ch) < 32 for ch in raw_path):
        return None, f"Invalid {label.lower()} path: control characters are not allowed"

    resolved = Path(raw_path).expanduser().resolve()
    if resolved == Path(resolved.anchor):
        return None, f"Access denied: refusing sensitive system path ({label.lower()})"
    if any(resolved == root or root in resolved.parents for root in _SENSITIVE_SYSTEM_ROOTS):
        return None, f"Access denied: refusing sensitive system path ({label.lower()})"
    if {p.lower() for p in resolved.parts} & _SENSITIVE_COMPONENTS:
        return (
            None,
            f"Access denied: refusing sensitive credential path ({label.lower()})",
        )

    allowed = _configured_allowed_roots()
    if allowed and not any(resolved == root or root in resolved.parents for root in allowed):
        return None, f"Access denied: {label.lower()} path is outside allowed roots"

    try:
        st = resolved.stat()
    except FileNotFoundError:
        return resolved, ""
    except OSError as exc:
        return None, f"Invalid {label.lower()} path ({type(exc).__name__}): {resolved}"
    if stat.S_ISDIR(st.st_mode):
        return None, f"Invalid {label.lower()} path (is a directory): {resolved}"
    if not stat.S_ISREG(st.st_mode):
        return None, f"Invalid {label.lower()} path (not a regular file): {resolved}"
    return resolved, ""
