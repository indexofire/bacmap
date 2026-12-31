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
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

_SCHEMA_VERSION = "gmlst-typing-v1"
_SAFE_SCHEME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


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
    timeout: int | None = None,
) -> tuple[int, str, str, str]:
    """Return (returncode, stdout, stderr, exec_error)."""
    from bacmap.workflow.proc import run_process_group

    try:
        proc, timed_out = run_process_group(cmd, env=env, timeout=timeout)
    except OSError as exc:
        return 127, "", "", f"{type(exc).__name__}: {exc}"
    if timed_out:
        return (
            124,
            proc.stdout or "",
            proc.stderr or "",
            f"gmlst timed out after {timeout}s",
        )
    return proc.returncode, proc.stdout or "", proc.stderr or "", ""


def _invoke_run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> tuple[int, str, str, str]:
    """Call `_run` while remaining compatible with 1/2-arg test monkeypatches."""
    import inspect

    sig = inspect.signature(_run)
    kwargs: dict[str, Any] = {}
    if env is not None and ("env" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())):
        kwargs["env"] = env
    if timeout is not None and ("timeout" in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())):
        kwargs["timeout"] = timeout
    return _run(cmd, **kwargs)


def _staged_output_path(output: Path) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".tmp", dir=str(output.parent))
    os.close(fd)
    return Path(tmp_name)


def _error_message(stderr: str, stdout: str, fallback: str) -> str:
    text = (stderr or "").strip() or (stdout or "").strip() or fallback
    return text[-2000:]


def _validate_output(
    output: Path,
    *,
    expected_samples: list[str] | None = None,
    require_exact_samples: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Validate gmlst JSON output schema and (for batches) sample coverage.

    Returns ``(payload, "")`` on success or ``(None, error)`` on corruption /
    truncation / missing or failed sample rows.
    """
    if not output.is_file():
        return None, f"output file missing: {output}"
    try:
        text = output.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"cannot read output {output}: {exc}"
    if not text.strip():
        return None, f"output file is empty: {output}"
    try:
        payload = json.loads(text)
    except ValueError as exc:
        return None, f"invalid JSON output {output}: {exc}"
    if not isinstance(payload, dict):
        return None, f"output JSON is not an object: {output}"
    if payload.get("schema_version") != _SCHEMA_VERSION:
        return None, (
            f"unexpected schema_version {payload.get('schema_version')!r}; "
            f"expected {_SCHEMA_VERSION!r}"
        )
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return None, "output JSON has no data rows"
    rows = [row for row in data if isinstance(row, dict)]
    if len(rows) != len(data):
        return None, "output JSON data contains non-object rows"
    for row in rows:
        status = str(row.get("status") or "").upper()
        if status in {"FAILED", "ERROR"} or str(row.get("error") or "").strip():
            sample = str(row.get("sample_id") or "?")
            detail = str(row.get("error") or status)
            return None, f"sample {sample} failed: {detail}"
    if expected_samples is not None:
        seen: list[str] = []
        seen_set: set[str] = set()
        for row in rows:
            sid = str(row.get("sample_id") or "").strip()
            if not sid:
                return None, "output row is missing sample_id"
            if sid in seen_set:
                return None, f"duplicate output row for sample {sid}"
            seen.append(sid)
            seen_set.add(sid)
        expected = [str(sample) for sample in expected_samples]
        expected_set = set(expected)
        missing = [sample for sample in expected if sample not in seen_set]
        extra = [sample for sample in seen if sample not in expected_set]
        if missing or extra or require_exact_samples:
            if missing:
                return None, f"missing result rows for samples: {', '.join(missing)}"
            if extra:
                return None, f"unexpected result rows for samples: {', '.join(extra)}"
            if require_exact_samples and len(seen) != len(expected):
                return None, (
                    f"expected {len(expected)} result rows, got {len(seen)}"
                )
    return payload, ""


def _write_validation_failure(
    output: Path,
    *,
    samples: list[str],
    scheme: str,
    sample_id: str,
    error: str,
) -> int:
    if len(samples) > 1 or (samples and not sample_id):
        _write_json(
            output,
            _batch_envelope(
                samples,
                scheme,
                "FAILED",
                stage="typing",
                error=error,
                returncode=0,
            ),
        )
        label = f"scheme {scheme}"
    else:
        _write_json(
            output,
            _single_envelope(
                sample_id or (samples[0] if samples else ""),
                scheme,
                "FAILED",
                stage="typing",
                error=error,
                returncode=0,
            ),
        )
        label = f"sample {sample_id or (samples[0] if samples else '')}"
    print(f"gmlst typing validation failed for {label}: {error}", file=sys.stderr)
    return 1


def run_mlst(
    contigs: list[str],
    output: Path,
    *,
    sample_id: str,
    scheme: str,
    timeout: int = 1800,
) -> int:
    if not scheme:
        _write_json(output, _single_envelope(sample_id, "", "NO_SCHEME"))
        return 0
    staged = _staged_output_path(output)
    cmd = [
        _gmlst_executable(),
        "typing",
        "mlst",
        "-s",
        scheme,
        "--format",
        "json",
        "-o",
        str(staged),
        *contigs,
    ]
    try:
        rc, stdout, stderr, exec_error = _invoke_run(cmd, timeout=timeout)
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
        _payload, validation_error = _validate_output(staged)
        if validation_error:
            return _write_validation_failure(
                output,
                samples=[sample_id],
                scheme=scheme,
                sample_id=sample_id,
                error=validation_error,
            )
        os.replace(staged, output)
        return 0
    finally:
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)


def run_tgmlst(
    contigs: list[str],
    output: Path,
    *,
    sample_id: str,
    enabled: bool,
    threads: int,
    timeout: int = 1800,
) -> int:
    if not enabled:
        _write_json(output, _single_envelope(sample_id, "tgmlst", "NO_SCHEME"))
        return 0
    staged = _staged_output_path(output)
    cmd = [
        _gmlst_executable(),
        "typing",
        "tgmlst",
        "--format",
        "json",
        "-t",
        str(threads),
        "-o",
        str(staged),
        *contigs,
    ]
    try:
        rc, stdout, stderr, exec_error = _invoke_run(cmd, timeout=timeout)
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
        _payload, validation_error = _validate_output(staged)
        if validation_error:
            return _write_validation_failure(
                output,
                samples=[sample_id],
                scheme="tgmlst",
                sample_id=sample_id,
                error=validation_error,
            )
        os.replace(staged, output)
        return 0
    finally:
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)


def _validate_scheme_name(scheme: str) -> str | None:
    cleaned = str(scheme or "").strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_SCHEME_RE.fullmatch(cleaned)
    ):
        return f"invalid cgmlst scheme name: {scheme!r}"
    return None


def run_cgmlst_batch(
    contigs: list[str],
    output: Path,
    *,
    scheme: str,
    samples: list[str],
    threads: int,
    max_workers: int,
    candidate_cap: int,
    timeout: int = 3600,
) -> int:
    scheme_err = _validate_scheme_name(scheme)
    if scheme_err is not None:
        _write_json(
            output,
            _batch_envelope(
                samples, str(scheme or ""), "FAILED", stage="typing", error=scheme_err
            ),
        )
        print(f"gmlst typing cgmlst failed: {scheme_err}", file=sys.stderr)
        return 1
    if not samples or not contigs:
        message = "cgmlst batch requires at least one sample and contig file"
        _write_json(
            output,
            _batch_envelope(
                samples, scheme, "FAILED", stage="typing", error=message
            ),
        )
        print(f"gmlst typing cgmlst failed for scheme {scheme}: {message}", file=sys.stderr)
        return 1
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
    staged = _staged_output_path(output)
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
        str(max(1, int(max_workers or threads or 1))),
        "-o",
        str(staged),
        *contigs,
    ]
    try:
        rc, stdout, stderr, exec_error = _invoke_run(cmd, env=env, timeout=timeout)
        ok = not exec_error and rc == 0 and staged.is_file()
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
        _payload, validation_error = _validate_output(
            staged,
            expected_samples=list(samples),
            require_exact_samples=True,
        )
        if validation_error:
            # Replace the corrupted/truncated product with an explicit failure
            # envelope so downstream split/ingest cannot treat it as success.
            message = f"invalid cgmlst batch output: {validation_error}"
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
        os.replace(staged, output)
        return 0
    finally:
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)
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
    parser.add_argument("--timeout", type=int, default=None)
    parser.add_argument("--samples", default="", help="space-separated sample ids")
    parser.add_argument("--contigs", nargs="*", default=[])
    args = parser.parse_args()

    if args.mode == "mlst":
        return run_mlst(
            list(args.contigs),
            args.output,
            sample_id=args.sample,
            scheme=args.scheme,
            timeout=1800 if args.timeout is None else args.timeout,
        )
    if args.mode == "tgmlst":
        return run_tgmlst(
            list(args.contigs),
            args.output,
            sample_id=args.sample,
            enabled=bool(args.enabled),
            threads=args.threads,
            timeout=1800 if args.timeout is None else args.timeout,
        )
    return run_cgmlst_batch(
        list(args.contigs),
        args.output,
        scheme=args.scheme,
        samples=args.samples.split(),
        threads=args.threads,
        max_workers=args.max_workers,
        candidate_cap=args.candidate_cap,
        timeout=3600 if args.timeout is None else args.timeout,
    )


if __name__ == "__main__":
    sys.exit(main())
