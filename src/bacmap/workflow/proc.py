"""Subprocess execution with process-group timeout cleanup.

Snakemake jobs (and external tool downloads) spawn their own children.  A
plain ``subprocess.run(timeout=...)`` only kills the direct child on timeout,
leaving grandchildren running and writing into the same run directory.  Every
workflow subprocess group therefore starts in a new session and is terminated
with ``SIGTERM`` → grace → ``SIGKILL`` against the whole process group.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


def _signal_group(proc: subprocess.Popen[str], sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        return
    except OSError:
        with contextlib.suppress(OSError):
            proc.send_signal(sig)


def _kill_group(proc: subprocess.Popen[str], grace: float) -> None:
    _signal_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            # Children may still be shutting down; keep the group on SIGKILL
            # only if we cannot confirm it is gone below.
            break
        time.sleep(0.05)
    # Always make sure the entire group is gone; a child that ignored SIGTERM
    # (or was reparented) is still in the same process group.
    _signal_group(proc, signal.SIGKILL)
    try:
        proc.wait(timeout=max(1.0, grace))
    except subprocess.TimeoutExpired:
        _signal_group(proc, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)


def run_process_group(
    cmd: Sequence[str] | str,
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    grace: float = 2.0,
    text: bool = True,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    """Run ``cmd`` in its own process group.

    Returns ``(completed, timed_out)``.  On timeout the whole process group is
    terminated and any partial stdout/stderr is preserved in the returned
    ``CompletedProcess``.  The return code is the process's actual signal
    status (non-zero) with a timeout diagnostic added by callers.
    """
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        text=text,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = False
    killed = False
    is_main = threading.current_thread() is threading.main_thread()
    prev_sigterm: Any = None
    if is_main:

        def _on_sigterm(_signum: int, _frame: Any) -> None:
            nonlocal killed
            if not killed:
                killed = True
                _kill_group(proc, min(grace, 1.0))
            raise SystemExit(128 + signal.SIGTERM)

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        first_out = exc.output or exc.stdout or ""
        first_err = exc.stderr or ""
        if isinstance(first_out, bytes):
            first_out = first_out.decode("utf-8", errors="replace")
        if isinstance(first_err, bytes):
            first_err = first_err.decode("utf-8", errors="replace")
        if not killed:
            killed = True
            _kill_group(proc, grace)
        try:
            rest_out, rest_err = proc.communicate(timeout=1.0)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            rest_out, rest_err = "", ""
        stdout = str(rest_out or first_out or "")
        stderr = str(rest_err or first_err or "")
    except BaseException:
        if not killed:
            killed = True
            _kill_group(proc, grace)
        raise
    finally:
        if is_main and prev_sigterm is not None:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, prev_sigterm)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    return (
        subprocess.CompletedProcess(
            cmd, proc.returncode if proc.returncode is not None else -signal.SIGKILL,
            stdout or "", stderr or "",
        ),
        timed_out,
    )
