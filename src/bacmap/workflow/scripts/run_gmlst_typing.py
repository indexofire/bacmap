#!/usr/bin/env python3
"""Run gmlst typing rules with structured failure diagnostics.

The Snakemake rules used to wrap ``gmlst typing`` in ``|| echo ... FAILED``
(single sample) or discard stderr and exit 0 (cgMLST batch), which hid missing
binaries / database errors / transient crashes from Snakemake and left a
diagnostic-free FAILED stub.  This adapter captures stderr, records
``stage``/``error``/``returncode`` in the JSON envelope and exits non-zero on
tool failure so Snakemake can retry or fail the job.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_SCHEMA_VERSION = "gmlst-typing-v1"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def _single_envelope(
    sample_id: str,
    scheme: str,
    status: str,
    *,
    stage: str = "",
    error: str = "",
    returncode: int | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "sample_id": sample_id,
        "scheme": scheme,
        "st": None,
        "status": status,
    }
    if stage:
        row["stage"] = stage
    if error:
        row["error"] = error
    if returncode is not None:
        row["returncode"] = returncode
    return {"schema_version": _SCHEMA_VERSION, "data": [row]}


def _batch_envelope(
    samples: list[str],
    scheme: str,
    status: str,
    *,
    stage: str = "",
    error: str = "",
    returncode: int | None = None,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for sample_id in samples:
        row: dict[str, Any] = {
            "sample_id": sample_id,
            "scheme": scheme,
            "st": None,
            "status": status,
        }
        if stage:
            row["stage"] = stage
        if error:
            row["error"] = error
        if returncode is not None:
            row["returncode"] = returncode
        rows.append(row)
    return {"schema_version": _SCHEMA_VERSION, "data": rows}


def _gmlst_executable() -> str:
    configured = os.environ.get("GMLST_BIN", "").strip()
    if configured:
        return configured
    return shutil.which("gmlst") or "gmlst"


def _run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str, str]:
    """Return (returncode, stdout, stderr, exec_error)."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except OSError as exc:
        return 127, "", "", f"{type(exc).__name__}: {exc}"
    return proc.returncode, proc.stdout or "", proc.stderr or "", ""


def _error_message(stderr: str, stdout: str, fallback: str) -> str:
    text = (stderr or "").strip() or (stdout or "").strip() or fallback
    return text[-2000:]


def run_mlst(
    contigs: list[str],
    output: Path,
    *,
    sample_id: str,
    scheme: str,
) -> int:
    if not scheme:
        _write_json(output, _single_envelope(sample_id, "", "NO_SCHEME"))
        return 0
    cmd = [
        _gmlst_executable(),
        "typing",
        "mlst",
        "-s",
        scheme,
        "--format",
        "json",
        "-o",
        str(output),
        *contigs,
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    rc, stdout, stderr, exec_error = _run(cmd)
    if exec_error or rc != 0:
        message = _error_message(
            stderr, stdout, exec_error or f"gmlst typing mlst exited with {rc}"
        )
        _write_json(
            output,
            _single_envelope(
                sample_id,
                scheme,
                "FAILED",
                stage="typing",
                error=message,
                returncode=rc,
            ),
        )
        print(f"gmlst typing mlst failed for {sample_id}: {message}", file=sys.stderr)
        return 1
    return 0


def run_tgmlst(
    contigs: list[str],
    output: Path,
    *,
    sample_id: str,
    enabled: bool,
    threads: int,
) -> int:
    if not enabled:
        _write_json(output, _single_envelope(sample_id, "tgmlst", "NO_SCHEME"))
        return 0
    cmd = [
        _gmlst_executable(),
        "typing",
        "tgmlst",
        "--format",
        "json",
        "-t",
        str(threads),
        "-o",
        str(output),
        *contigs,
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    rc, stdout, stderr, exec_error = _run(cmd)
    if exec_error or rc != 0:
        message = _error_message(
            stderr, stdout, exec_error or f"gmlst typing tgmlst exited with {rc}"
        )
        _write_json(
            output,
            _single_envelope(
                sample_id,
                "tgmlst",
                "FAILED",
                stage="typing",
                error=message,
                returncode=rc,
            ),
        )
        print(f"gmlst typing tgmlst failed for {sample_id}: {message}", file=sys.stderr)
        return 1
    return 0


def run_cgmlst_batch(
    contigs: list[str],
    output: Path,
    *,
    scheme: str,
    samples: list[str],
    threads: int,
    max_workers: int,
    candidate_cap: int,
) -> int:
    if len(samples) != len(contigs):
        message = f"sample list ({len(samples)}) and contig list ({len(contigs)}) differ"
        _write_json(
            output,
            _batch_envelope(
                samples, scheme, "FAILED", stage="typing", error=message
            ),
        )
        print(f"gmlst typing cgmlst failed for scheme {scheme}: {message}", file=sys.stderr)
        return 1

    output.parent.mkdir(parents=True, exist_ok=True)
    # Per-job temp dir: two scheme jobs may run concurrently and must never
    # share/delete each other's GMLST_TMPDIR candidates.
    tmp_parent = output.parent / ".tmp"
    tmp_parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"{scheme}-", dir=tmp_parent))
    env = dict(os.environ)
    env["GMLST_TMPDIR"] = str(tmp_dir)
    if candidate_cap > 0:
        env["GMLST_CGMLST_CANDIDATE_MAX_ALLELES"] = str(candidate_cap)
    cmd = [
        _gmlst_executable(),
        "typing",
        "cgmlst",
        "-s",
        scheme,
        "--format",
        "json",
        "-t",
        "1",
        "--max-workers",
        str(max_workers or threads),
        "-o",
        str(output),
        *contigs,
    ]
    try:
        rc, stdout, stderr, exec_error = _run(cmd, env=env)
        ok = not exec_error and rc == 0 and output.is_file()
        if not ok:
            fallback = (
                exec_error
                or (
                    f"gmlst typing cgmlst exited with {rc}"
                    if rc != 0
                    else "gmlst typing cgmlst produced no output"
                )
            )
            message = _error_message(stderr, stdout, fallback)
            _write_json(
                output,
                _batch_envelope(
                    samples,
                    scheme,
                    "FAILED",
                    stage="typing",
                    error=message,
                    returncode=rc,
                ),
            )
            print(
                f"gmlst typing cgmlst failed for scheme {scheme}: {message}",
                file=sys.stderr,
            )
            return 1
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        with contextlib.suppress(OSError):
            tmp_parent.rmdir()


def main() -> int:
    parser = argparse.ArgumentParser(description="gmlst typing adapter")
    parser.add_argument("--mode", required=True, choices=("mlst", "tgmlst", "cgmlst_batch"))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--scheme", default="")
    parser.add_argument("--sample", default="")
    parser.add_argument("--enabled", type=int, default=1)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--max-workers", type=int, default=1)
    parser.add_argument("--candidate-cap", type=int, default=0)
    parser.add_argument("--samples", default="", help="space-separated sample ids")
    parser.add_argument("--contigs", nargs="*", default=[])
    args = parser.parse_args()

    if args.mode == "mlst":
        return run_mlst(
            list(args.contigs),
            args.output,
            sample_id=args.sample,
            scheme=args.scheme,
        )
    if args.mode == "tgmlst":
        return run_tgmlst(
            list(args.contigs),
            args.output,
            sample_id=args.sample,
            enabled=bool(args.enabled),
            threads=args.threads,
        )
    return run_cgmlst_batch(
        list(args.contigs),
        args.output,
        scheme=args.scheme,
        samples=args.samples.split(),
        threads=args.threads,
        max_workers=args.max_workers,
        candidate_cap=args.candidate_cap,
    )


if __name__ == "__main__":
    sys.exit(main())
