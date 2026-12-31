"""DEC 致病型判定（gspec `eco_dec`，ADR-20：bacmap 只编排 + 适配）。

调 `gspec screen --db eco_dec` + `gspec typing -f json`，把
``gspec.typing_result/1`` 原样写入 `--out`（供报告与运行记录溯源）。

**gspec 缺失不静默**：写 `status="skipped"` + reason；screen/typing 执行失败写
`status="failed"` + stage/error/returncode 并以非零退出让 Snakemake 重试或失败。
数据库未安装写 `status="unavailable"`、无表型 scheme 写 `status="no_scheme"`
（均为能力未就绪，退出 0）；判定失败不再伪装成正常任务。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from bacmap.workflow.proc import run_process_group

_ORIG_SUBPROCESS_RUN = subprocess.run
_SAFE_DB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _validate_db_name(db: str) -> str | None:
    cleaned = str(db or "").strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_DB_RE.fullmatch(cleaned)
    ):
        return f"invalid gspec database name: {db!r}"
    return None


def _run_cmd(
    cmd: list[str],
    *,
    timeout: int,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc, False
    return run_process_group(cmd, timeout=timeout)


def _timeout_error(proc: subprocess.CompletedProcess[str], timeout: int) -> str:
    captured = proc.stderr or proc.stdout or ""
    tail = str(captured).strip()[-500:]
    message = f"timeout after {timeout}s"
    return f"{message}: {tail}" if tail else message


def _write_payload(out: Path, payload: dict[str, Any]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
        os.replace(tmp_name, out)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _write_failure(
    out: Path,
    *,
    stage: str,
    db: str,
    error: str,
    returncode: int | None = None,
) -> int:
    payload: dict[str, Any] = {
        "status": "failed",
        "stage": stage,
        "db": db,
        "error": error,
    }
    payload["returncode"] = returncode
    _write_payload(out, payload)
    return 1


def _run_error(exc: BaseException, timeout: int) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        captured = exc.stderr or exc.stdout or ""
        if isinstance(captured, bytes):
            captured = captured.decode("utf-8", errors="replace")
        message = f"timeout after {timeout}s"
        tail = str(captured).strip()[-500:]
        return f"{message}: {tail}" if tail else message
    return f"{type(exc).__name__}: {exc}"[-500:]


def _gspec_error(text: str | None) -> tuple[str, str] | None:
    if not text:
        return None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("schema") == "gspec.error/1":
            return str(payload.get("code", "")), str(payload.get("message", ""))
    return None


def _nonready_status(code: str) -> str | None:
    if code == "DATABASE_NOT_FOUND":
        return "unavailable"
    if code == "TYPING_NO_SCHEME":
        return "no_scheme"
    if code == "TYPING_NO_DATA":
        return "no_hits"
    return None


def run(contigs: Path, out: Path, workdir: Path, *, db: str, timeout: int) -> int:
    db_err = _validate_db_name(db)
    if db_err is not None:
        return _write_failure(out, stage="screen", db=str(db or ""), error=db_err)

    gspec = shutil.which("gspec")
    if gspec is None:
        _write_payload(
            out,
            {"status": "skipped", "reason": "gspec not found in PATH", "db": db},
        )
        return 0

    workdir.mkdir(parents=True, exist_ok=True)
    workdir_resolved = workdir.resolve()
    screen = workdir_resolved / f"{db}_screen.tsv"
    if screen.is_symlink() or screen.resolve().parent != workdir_resolved:
        return _write_failure(
            out,
            stage="screen",
            db=db,
            error=f"unsafe screen output path outside workdir for database {db!r}",
        )
    with contextlib.suppress(OSError):
        screen.unlink(missing_ok=True)
    try:
        screen_proc, screen_timed_out = _run_cmd(
            [gspec, "screen", str(contigs), "--db", db, "-o", str(screen)],
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        with contextlib.suppress(OSError):
            screen.unlink(missing_ok=True)
        return _write_failure(
            out, stage="screen", db=db, error=_run_error(exc, timeout)
        )
    if screen_timed_out:
        with contextlib.suppress(OSError):
            screen.unlink(missing_ok=True)
        return _write_failure(
            out, stage="screen", db=db, error=_timeout_error(screen_proc, timeout)
        )
    screen_err = _gspec_error(screen_proc.stdout) or _gspec_error(screen_proc.stderr)
    if screen_proc.returncode != 0 or screen_err is not None or not screen.is_file():
        with contextlib.suppress(OSError):
            screen.unlink(missing_ok=True)
        code, message = screen_err or ("", "")
        nonready = _nonready_status(code)
        if nonready is not None:
            _write_payload(
                out,
                {
                    "status": nonready,
                    "stage": "screen",
                    "db": db,
                    "error": message or code,
                    "returncode": screen_proc.returncode,
                },
            )
            return 0
        detail = (message or screen_proc.stderr or screen_proc.stdout or "").strip()
        if not detail:
            detail = f"gspec screen exited with {screen_proc.returncode}"
        return _write_failure(
            out,
            stage="screen",
            db=db,
            error=detail[-500:],
            returncode=screen_proc.returncode,
        )

    try:
        typing_proc, typing_timed_out = _run_cmd(
            [gspec, "typing", str(screen), "-f", "json"],
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _write_failure(
            out, stage="typing", db=db, error=_run_error(exc, timeout)
        )
    if typing_timed_out:
        return _write_failure(
            out, stage="typing", db=db, error=_timeout_error(typing_proc, timeout)
        )
    code, message = (
        _gspec_error(typing_proc.stdout)
        or _gspec_error(typing_proc.stderr)
        or ("", "")
    )
    nonready = _nonready_status(code)
    if nonready is not None:
        _write_payload(
            out,
            {
                "status": nonready,
                "stage": "typing",
                "db": db,
                "error": message or code,
                "returncode": typing_proc.returncode,
            },
        )
        return 0
    if code:
        return _write_failure(
            out,
            stage="typing",
            db=db,
            error=(message or code)[-500:],
            returncode=typing_proc.returncode,
        )
    if typing_proc.returncode != 0:
        detail = (typing_proc.stderr or "").strip()
        if not detail:
            detail = f"gspec typing exited with {typing_proc.returncode}"
        return _write_failure(
            out,
            stage="typing",
            db=db,
            error=detail[-500:],
            returncode=typing_proc.returncode,
        )
    try:
        payload = json.loads(typing_proc.stdout)
    except ValueError:
        return _write_failure(
            out,
            stage="typing",
            db=db,
            error="non-JSON output",
            returncode=typing_proc.returncode,
        )
    if not isinstance(payload, dict):
        return _write_failure(
            out,
            stage="typing",
            db=db,
            error="typing result is not a JSON object",
            returncode=typing_proc.returncode,
        )

    payload["status"] = "ran"
    payload["screen_tsv"] = str(screen)
    _write_payload(out, payload)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="DEC pathotype via gspec eco_dec")
    ap.add_argument("--contigs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--db", default="eco_dec")
    ap.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args()
    return run(
        Path(args.contigs),
        Path(args.out),
        Path(args.workdir),
        db=args.db,
        timeout=args.timeout,
    )


if __name__ == "__main__":
    sys.exit(main())
