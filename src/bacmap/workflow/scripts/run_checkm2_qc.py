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
import contextlib
import csv
import json
import os
import subprocess  # noqa: F401 - kept for test monkeypatching compatibility
import sys
import tempfile
from pathlib import Path
from typing import Any

from bacmap.core.analysis.genome_qc import (
    GenomeQcConfig,
    evaluate_genome_qc,
    find_checkm2_binary,
    resolve_checkm2_db_path,
)
from bacmap.core.analysis.snv_gate import extract_checkm2_metrics
from bacmap.core.analysis.taxonomy_env import taxonomy_env
from bacmap.workflow.proc import run_process_group


def _checkm2_binary(env: dict[str, str]) -> str | None:
    return find_checkm2_binary(env)


def _with_verdict(
    payload: dict[str, Any], qc_cfg: GenomeQcConfig | None = None
) -> dict[str, Any]:
    """附带三档红/黄/绿 CheckM2 质控结论（供引擎预门控与前端直读）。"""
    verdict = evaluate_genome_qc(payload, qc_cfg)
    out = dict(payload)
    out["qc_status"] = verdict.status
    out["qc_label"] = verdict.label
    out["blocks_downstream"] = verdict.blocks_downstream
    out["qc_reasons"] = list(verdict.reasons)
    out["genome_qc"] = verdict.model_dump(mode="json")
    return out


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _try_reuse_validation(validation_json: Path | None) -> dict[str, Any] | None:
    if validation_json is None or not validation_json.is_file():
        return None
    try:
        raw = json.loads(validation_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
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
                    "raw": {str(k): v for k, v in row.items() if k is not None},
                }
    return None


def _resolve_checkm2_db_path(raw: str) -> Path | None:
    return resolve_checkm2_db_path(raw)


def run(
    contigs: Path,
    out: Path,
    *,
    validation_json: Path | None = None,
    threads: int = 4,
    timeout: int = 1800,
    qc_cfg: GenomeQcConfig | None = None,
) -> int:
    contigs = Path(contigs)
    out = Path(out)
    if not contigs.is_file():
        _write_json(
            out,
            _with_verdict(
                {"status": "skipped_gate", "reason": f"contigs not found: {contigs.name}"},
                qc_cfg,
            ),
        )
        return 0

    reused = _try_reuse_validation(validation_json)
    if reused is not None:
        _write_json(out, _with_verdict(reused, qc_cfg))
        return 0

    env = taxonomy_env()
    checkm2 = _checkm2_binary(env)
    if checkm2 is None:
        _write_json(
            out,
            _with_verdict(
                {
                    "status": "skipped_tool",
                    "reason": (
                        "checkm2 not found "
                        "(install taxonomy env via `pixi install -e taxonomy`)"
                    ),
                },
                qc_cfg,
            ),
        )
        return 0

    db_raw = str(env.get("CHECKM2DB") or env.get("CHECKM2_DB") or "").strip()
    db_path = _resolve_checkm2_db_path(db_raw)
    if db_path is None:
        _write_json(
            out,
            _with_verdict(
                {
                    "status": "skipped_tool",
                    "reason": "CHECKM2DB / CHECKM2_DB not set or database missing",
                },
                qc_cfg,
            ),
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
                _with_verdict(
                    {
                        "status": "failed",
                        "source": "checkm2_qc",
                        "reason": f"checkm2 execution failed: {type(exc).__name__}",
                    },
                    qc_cfg,
                ),
            )
            return 0
        if timed_out:
            _write_json(
                out,
                _with_verdict(
                    {
                        "status": "failed",
                        "source": "checkm2_qc",
                        "reason": f"checkm2 timed out after {max(1, int(timeout))}s",
                    },
                    qc_cfg,
                ),
            )
            return 0

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1][:300] if detail else f"exit {proc.returncode}"
            _write_json(
                out,
                _with_verdict(
                    {
                        "status": "failed",
                        "source": "checkm2_qc",
                        "reason": f"checkm2 exited {proc.returncode}: {tail}",
                    },
                    qc_cfg,
                ),
            )
            return 0

        parsed = _parse_quality_report(out_dir / "quality_report.tsv")
        if parsed is None:
            _write_json(
                out,
                _with_verdict(
                    {
                        "status": "failed",
                        "source": "checkm2_qc",
                        "reason": "checkm2 produced no valid quality_report.tsv row",
                    },
                    qc_cfg,
                ),
            )
            return 0

        _write_json(out, _with_verdict(parsed, qc_cfg))
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run standalone CheckM2 QC for genome/SNV gating")
    parser.add_argument("--contigs", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--validation-json", default="")
    parser.add_argument("--green-min-completeness", type=float, default=95.0)
    parser.add_argument("--green-max-contamination", type=float, default=10.0)
    parser.add_argument("--yellow-min-completeness", type=float, default=90.0)
    parser.add_argument("--yellow-max-contamination", type=float, default=20.0)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    validation = Path(args.validation_json) if args.validation_json else None
    qc_cfg = GenomeQcConfig(
        green_min_completeness=args.green_min_completeness,
        green_max_contamination=args.green_max_contamination,
        yellow_min_completeness=args.yellow_min_completeness,
        yellow_max_contamination=args.yellow_max_contamination,
    )
    return run(
        Path(args.contigs),
        Path(args.out),
        validation_json=validation,
        threads=max(1, int(args.threads)),
        timeout=max(1, int(args.timeout)),
        qc_cfg=qc_cfg,
    )


if __name__ == "__main__":
    sys.exit(main())
