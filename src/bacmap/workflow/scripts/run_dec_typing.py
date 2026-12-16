"""DEC 致病型判定（gspec `eco_dec`，ADR-20：bacmap 只编排 + 适配）。

调 `gspec screen --db eco_dec` + `gspec typing -f json`，把
``gspec.typing_result/1`` 原样写入 `--out`（供报告与运行记录溯源）。

**gspec 缺失不静默**：写 `status="skipped"` + reason；screen/typing 失败写
`status="failed"` + stage/error。判定失败不影响其余步骤（`pathotype` 归一为 N/A）。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


def _write_failure(out: Path, *, stage: str, db: str, error: str) -> int:
    out.write_text(
        json.dumps(
            {"status": "failed", "stage": stage, "db": db, "error": error},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


def _run_error(exc: BaseException, timeout: int) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        captured = exc.stderr or exc.stdout or ""
        if isinstance(captured, bytes):
            captured = captured.decode("utf-8", errors="replace")
        message = f"timeout after {timeout}s"
        tail = str(captured).strip()[-500:]
        return f"{message}: {tail}" if tail else message
    return f"{type(exc).__name__}: {exc}"[-500:]


def run(contigs: Path, out: Path, workdir: Path, *, db: str, timeout: int) -> int:
    gspec = shutil.which("gspec")
    if gspec is None:
        out.write_text(
            json.dumps(
                {"status": "skipped", "reason": "gspec not found in PATH", "db": db},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return 0

    workdir.mkdir(parents=True, exist_ok=True)
    screen = workdir / f"{db}_screen.tsv"
    try:
        screen_proc = subprocess.run(
            [gspec, "screen", str(contigs), "--db", db, "-o", str(screen)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _write_failure(out, stage="screen", db=db, error=_run_error(exc, timeout))
    if screen_proc.returncode != 0 or not screen.is_file():
        return _write_failure(
            out,
            stage="screen",
            db=db,
            error=(screen_proc.stderr or "")[-500:],
        )

    try:
        typing_proc = subprocess.run(
            [gspec, "typing", str(screen), "-f", "json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _write_failure(out, stage="typing", db=db, error=_run_error(exc, timeout))
    if typing_proc.returncode != 0:
        return _write_failure(
            out,
            stage="typing",
            db=db,
            error=(typing_proc.stderr or "")[-500:],
        )
    try:
        payload = json.loads(typing_proc.stdout)
    except ValueError:
        return _write_failure(out, stage="typing", db=db, error="non-JSON output")

    if isinstance(payload, dict):
        payload["status"] = "ran"
        payload["screen_tsv"] = str(screen)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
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
