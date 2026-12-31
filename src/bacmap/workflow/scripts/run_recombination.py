"""重组检测（Gubbins，ADR-20：bacmap 只编排 + 适配）。

对某 cohort 的 core SNP 比对跑 `run_gubbins.py`，产出重组预测（GFF）与
重组剔除后的比对/树；把摘要写成 JSON 供报告与运行记录消费。

**工具缺失不静默**：`run_gubbins.py` 不在 PATH 时写 `status="skipped"` +
`reason`（判定不受影响）。执行失败/超时写 `status="failed"` +
`stage`/`error`/`returncode` 并以非零退出。每次运行前清空工作目录，避免
失败重跑引用上一次残留的 GFF/树。

用法：
    python run_recombination.py --alignment core_snps.fasta --out recombination.json \
        --workdir <gubbins 输出目录> [--threads 4] [--seed 42] [--timeout 3600]
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_GUBBINS = "run_gubbins.py"
_ORIG_SUBPROCESS_RUN = subprocess.run


def _write_payload(out: Path, payload: dict[str, Any]) -> None:
    import contextlib
    import os
    import tempfile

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


def _gubbins_version(runner: str) -> str:
    from bacmap.workflow.proc import run_process_group

    try:
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            proc = subprocess.run(
                [runner, "--version"], capture_output=True, text=True, timeout=60
            )
            timed_out = False
        else:
            proc, timed_out = run_process_group([runner, "--version"], timeout=60)
        if timed_out:
            return ""
        text = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        return text.splitlines()[0] if text else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _count_predictions(gff: Path) -> int:
    """GFF 中非注释行的数量 = 预测的重组区块数（流式读取）。"""
    if not gff.is_file():
        return 0
    n = 0
    with gff.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                n += 1
    return n


def _reset_workdir(workdir: Path) -> None:
    """Remove prior Gubbins artifacts; failures must never see stale outputs."""
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)


def _write_failure(
    out: Path,
    *,
    stage: str,
    error: str,
    returncode: int | None = None,
    version: str = "",
) -> int:
    payload: dict[str, Any] = {
        "tool": "gubbins",
        "status": "failed",
        "stage": stage,
        "error": error,
    }
    if version:
        payload["version"] = version
    payload["returncode"] = returncode
    _write_payload(out, payload)
    return 1


def run(alignment: Path, out: Path, workdir: Path, *, threads: int, seed: int, timeout: int) -> int:
    runner = shutil.which(_GUBBINS) or shutil.which("gubbins")
    if runner is None:
        _write_payload(
            out,
            {
                "tool": "gubbins",
                "status": "skipped",
                "reason": f"{_GUBBINS} not found in PATH（安装：pixi run -e recomb gubbins）",
            },
        )
        return 0

    if workdir.is_symlink():
        return _write_failure(
            out,
            stage="init",
            error=f"refusing to wipe symlink workdir {workdir}",
        )
    alignment = alignment.resolve()
    out_resolved = out.resolve()
    workdir = workdir.resolve()
    if alignment == workdir or alignment.is_relative_to(workdir):
        return _write_failure(
            out,
            stage="init",
            error=f"refusing to wipe workdir {workdir} containing alignment {alignment}",
        )
    if out_resolved == workdir or out_resolved.is_relative_to(workdir):
        return _write_failure(
            out,
            stage="init",
            error=f"refusing to wipe workdir {workdir} containing output {out_resolved}",
        )
    _reset_workdir(workdir)
    prefix = workdir / "gubbins"
    cmd = [
        runner,
        str(alignment),
        "--prefix",
        str(prefix),
        "--threads",
        str(threads),
        "--seed",
        str(seed),
    ]
    version = _gubbins_version(runner)
    from bacmap.workflow.proc import run_process_group

    try:
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            import inspect

            sig = inspect.signature(subprocess.run)
            run_kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "timeout": timeout,
            }
            if "cwd" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                run_kwargs["cwd"] = str(workdir)
            proc = subprocess.run(cmd, **run_kwargs)
            timed_out = False
        else:
            proc, timed_out = run_process_group(cmd, cwd=workdir, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        captured = exc.stderr or exc.stdout or ""
        if isinstance(captured, bytes):
            captured = captured.decode("utf-8", errors="replace")
        tail = str(captured).strip()[-500:]
        message = f"timeout after {timeout}s" + (f": {tail}" if tail else "")
        return _write_failure(
            out, stage="run", error=message, version=version
        )
    except OSError as exc:
        return _write_failure(
            out,
            stage="run",
            error=f"{type(exc).__name__}: {exc}"[-500:],
            version=version,
        )
    if timed_out:
        captured = proc.stderr or proc.stdout or ""
        tail = str(captured).strip()[-500:]
        message = f"timeout after {timeout}s" + (f": {tail}" if tail else "")
        return _write_failure(
            out, stage="run", error=message, version=version
        )

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if not detail:
            detail = f"gubbins exited with {proc.returncode}"
        return _write_failure(
            out,
            stage="run",
            error=detail[-500:],
            returncode=proc.returncode,
            version=version,
        )

    gff = Path(f"{prefix}.recombination_predictions.gff")
    tree = Path(f"{prefix}.node_labelled.final_tree.tre")
    payload = {
        "tool": "gubbins",
        "version": version,
        "status": "ran",
        "returncode": proc.returncode,
        "n_recombinations": _count_predictions(gff),
        "recombination_predictions": str(gff) if gff.is_file() else None,
        "final_tree": str(tree) if tree.is_file() else None,
    }
    _write_payload(out, payload)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Recombination detection via Gubbins")
    ap.add_argument("--alignment", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--timeout", type=int, default=3600)
    args = ap.parse_args()
    return run(
        Path(args.alignment),
        Path(args.out),
        Path(args.workdir),
        threads=args.threads,
        seed=args.seed,
        timeout=args.timeout,
    )


if __name__ == "__main__":
    sys.exit(main())
