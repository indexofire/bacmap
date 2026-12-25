"""轻量独立 CheckM2 组装质控适配器（ADR-20：仅做薄适配，不写生信算法）。

执行策略：
1. 若本次分析同时开启了 ``taxonomy_validation`` 且 ``validation.json`` 已存在有效
   CheckM2 指标，直接复用结果并标明 ``source="taxonomy_validation"``（绝不重跑 CheckM2）；
2. 否则在独立 ``taxonomy`` 环境中调用 ``checkm2 predict``（只需 ``CHECKM2DB`` 与 ~8 GB
   内存，无需 64 GB 内存的 GTDB-Tk），解析 ``quality_report.tsv`` 写出 ``checkm2.json``；
3. 若本机尚未安装 ``checkm2`` 或未配置 ``CHECKM2DB``/``CHECKM2_DB``，优雅降级写出
   ``{"status": "skipped_tool", "reason": ...}`` 并以 0 退出，不阻断主分析流程。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess  # noqa: F401 - kept for test monkeypatching compatibility
import sys
import tempfile
from pathlib import Path
from typing import Any

from bacmap.core.analysis.snv_gate import extract_checkm2_metrics
from bacmap.core.analysis.taxonomy_env import taxonomy_env, taxonomy_env_bin
from bacmap.workflow.proc import run_process_group


def _checkm2_binary(env: dict[str, str]) -> str | None:
    override = str(env.get("BACMAP_CHECKM2_BIN") or "").strip()
    if override:
        cand = Path(override).expanduser()
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    tax_bin = taxonomy_env_bin(env)
    if tax_bin is not None:
        cand = tax_bin / "checkm2"
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    found = shutil.which("checkm2", path=env.get("PATH", ""))
    return found or None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _try_reuse_validation(validation_json: Path | None) -> dict[str, Any] | None:
    if validation_json is None or not validation_json.is_file():
        return None
    try:
        raw = json.loads(validation_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    metrics = extract_checkm2_metrics(raw, source="taxonomy_validation")
    if metrics is None:
        return None
    return {
        "status": "ok",
        "source": "taxonomy_validation",
        "completeness": metrics.completeness,
        "contamination": metrics.contamination,
        "coding_density": metrics.coding_density,
        "genome_size": metrics.genome_size,
        "contig_n50": metrics.contig_n50,
    }


def _parse_quality_report(tsv_path: Path) -> dict[str, Any] | None:
    if not tsv_path.is_file():
        return None
    with tsv_path.open("r", encoding="utf-8", errors="replace") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        for row in reader:
            metrics = extract_checkm2_metrics(row, source="checkm2_qc")
            if metrics is not None:
                return {
                    "status": "ok",
                    "source": "checkm2_qc",
                    "completeness": metrics.completeness,
                    "contamination": metrics.contamination,
                    "coding_density": metrics.coding_density,
                    "genome_size": metrics.genome_size,
                    "contig_n50": metrics.contig_n50,
                    "raw": dict(row),
                }
    return None


def _resolve_checkm2_db_path(raw: str) -> Path | None:
    if not raw.strip():
        return None
    cand = Path(raw).expanduser()
    if cand.is_file():
        return cand
    if cand.is_dir():
        dmnd = sorted(cand.glob("*.dmnd")) or sorted(cand.glob("*/*.dmnd"))
        if dmnd:
            return dmnd[0]
        return None
    return None


def run(
    contigs: Path,
    out: Path,
    *,
    validation_json: Path | None = None,
    threads: int = 4,
    timeout: int = 1800,
) -> int:
    contigs = Path(contigs)
    out = Path(out)
    if not contigs.is_file():
        _write_json(
            out,
            {"status": "skipped_gate", "reason": f"contigs not found: {contigs.name}"},
        )
        return 0

    reused = _try_reuse_validation(validation_json)
    if reused is not None:
        _write_json(out, reused)
        return 0

    env = taxonomy_env()
    checkm2 = _checkm2_binary(env)
    if checkm2 is None:
        _write_json(
            out,
            {
                "status": "skipped_tool",
                "reason": "checkm2 not found (install taxonomy env via `pixi install -e taxonomy`)",
            },
        )
        return 0

    db_raw = str(env.get("CHECKM2DB") or env.get("CHECKM2_DB") or "").strip()
    db_path = _resolve_checkm2_db_path(db_raw)
    if db_path is None:
        _write_json(
            out,
            {
                "status": "skipped_tool",
                "reason": "CHECKM2DB / CHECKM2_DB not set or database missing",
            },
        )
        return 0

    with tempfile.TemporaryDirectory(prefix="bacmap-checkm2-") as tmpdir:
        tmp_path = Path(tmpdir)
        in_dir = tmp_path / "in"
        out_dir = tmp_path / "out"
        in_dir.mkdir(parents=True, exist_ok=True)
        staged = in_dir / f"{contigs.stem}.fasta"
        os.symlink(contigs.resolve(), staged)

        cmd = [
            checkm2,
            "predict",
            "--input",
            str(in_dir),
            "--output-directory",
            str(out_dir),
            "--threads",
            str(max(1, int(threads))),
            "--extension",
            "fasta",
            "--force",
        ]
        if db_path.is_file():
            cmd.extend(["--database_path", str(db_path)])

        try:
            proc, timed_out = run_process_group(
                cmd,
                timeout=max(1, int(timeout)),
                env=env,
            )
        except OSError as exc:
            _write_json(
                out,
                {
                    "status": "failed",
                    "source": "checkm2_qc",
                    "reason": f"checkm2 execution failed: {type(exc).__name__}",
                },
            )
            return 0
        if timed_out:
            _write_json(
                out,
                {
                    "status": "failed",
                    "source": "checkm2_qc",
                    "reason": f"checkm2 timed out after {max(1, int(timeout))}s",
                },
            )
            return 0

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1][:300] if detail else f"exit {proc.returncode}"
            _write_json(
                out,
                {
                    "status": "failed",
                    "source": "checkm2_qc",
                    "reason": f"checkm2 exited {proc.returncode}: {tail}",
                },
            )
            return 0

        parsed = _parse_quality_report(out_dir / "quality_report.tsv")
        if parsed is None:
            _write_json(
                out,
                {
                    "status": "failed",
                    "source": "checkm2_qc",
                    "reason": "checkm2 produced no valid quality_report.tsv row",
                },
            )
            return 0

        _write_json(out, parsed)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run standalone CheckM2 QC for SNV gating")
    parser.add_argument("--contigs", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--validation-json", default="")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    validation = Path(args.validation_json) if args.validation_json else None
    return run(
        Path(args.contigs),
        Path(args.out),
        validation_json=validation,
        threads=max(1, int(args.threads)),
        timeout=max(1, int(args.timeout)),
    )


if __name__ == "__main__":
    sys.exit(main())
