"""CheckM2 + gside 双门控 SKA2 构图适配器（ADR-20 薄适配层）。

强制纪律：
- **只有同时通过 gside 物种鉴定门与 CheckM2 组装质控门（默认完整度 ≥ 90%、污染度 ≤ 10%）
  的 ``contigs.fasta`` 才允许运行 ``ska build``**；
- 任一门未通过时，绝不调用 ``ska``，也不留下残留 ``.skf``，仅写 ``ska_status.json``
  （``status="skipped_gate"`` 与精确原因），不阻断主分析流程；
- 双门通过但本机尚未安装 ``ska2``（``ska`` 二进制）时，优雅降级为
  ``status="skipped_tool"`` 并标明 ``gate_passed=True``，等待工具安装后即可回填。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from bacmap.core.analysis.snv_gate import SnvGateConfig, evaluate_snv_gate
from bacmap.workflow.proc import run_process_group
from bacmap.workflow.snv_surveillance import find_ska_binary

_VER_RE = re.compile(r"(\d+\.\d+(?:\.\d+)*)")
_ORIG_SUBPROCESS_RUN = subprocess.run


def _run_cmd(
    cmd: list[str],
    *,
    timeout: int,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    bounded = max(1, int(timeout))
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=bounded,
        )
        return proc, False
    return run_process_group(cmd, timeout=bounded)


def _ska_version(ska_bin: str) -> str:
    try:
        proc, timed_out = _run_cmd([ska_bin, "--version"], timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if timed_out:
        return "unknown"
    text = (proc.stdout or proc.stderr or "").strip()
    match = _VER_RE.search(text)
    return match.group(1) if match else (text[:32] or "unknown")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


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


def _is_red_checkm2_payload(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    if str(payload.get("qc_status") or "").strip().lower() == "red":
        return True
    if payload.get("blocks_downstream") is True:
        return True
    nested = payload.get("genome_qc")
    if isinstance(nested, dict):
        if str(nested.get("status") or "").strip().lower() == "red":
            return True
        if nested.get("blocks_downstream") is True:
            return True
    return False


def _remove_stale_skf(skf_path: Path) -> None:
    with contextlib.suppress(OSError):
        skf_path.unlink(missing_ok=True)


def run(
    *,
    sample: str,
    contigs: Path,
    species_json: Path,
    checkm2_json: Path,
    out_status: Path,
    out_skf: Path,
    cfg: SnvGateConfig | None = None,
    threads: int = 4,
    timeout: int = 600,
) -> int:
    conf = cfg or SnvGateConfig()
    contigs = Path(contigs)
    out_status = Path(out_status)
    out_skf = Path(out_skf)

    species_payload = _read_json(Path(species_json))
    checkm2_payload = _read_json(Path(checkm2_json))
    verdict = evaluate_snv_gate(species_payload, checkm2_payload, conf)

    base_payload: dict[str, Any] = {
        "sample_id": sample,
        "engine": "ska2",
        "kmer_size": conf.kmer_size,
        "gate_passed": verdict.passed,
        "species_code": verdict.species_code,
        "species_name": verdict.species_name,
        "checkm2": verdict.checkm2.model_dump() if verdict.checkm2 is not None else None,
        "thresholds": {
            "checkm2_min_completeness": conf.checkm2_min_completeness,
            "checkm2_max_contamination": conf.checkm2_max_contamination,
        },
        "reasons": list(verdict.reasons),
        "skf_path": "",
        "skf_sha256": "",
        "profile_key": "",
    }

    if not verdict.passed:
        _remove_stale_skf(out_skf)
        _write_json(out_status, {**base_payload, "status": verdict.status})
        return 0

    if _is_red_checkm2_payload(checkm2_payload):
        _remove_stale_skf(out_skf)
        _write_json(
            out_status,
            {
                **base_payload,
                "gate_passed": False,
                "status": "skipped_gate",
                "reasons": [
                    *base_payload["reasons"],
                    "genome_qc_red: CheckM2 基因组质控未通过（红色），禁止构图",
                ],
            },
        )
        return 0

    if not contigs.is_file():
        _remove_stale_skf(out_skf)
        _write_json(
            out_status,
            {
                **base_payload,
                "gate_passed": False,
                "status": "skipped_gate",
                "reasons": [f"contigs_missing: {contigs.name}"],
            },
        )
        return 0

    ska_bin = find_ska_binary()
    if ska_bin is None:
        _remove_stale_skf(out_skf)
        _write_json(
            out_status,
            {
                **base_payload,
                "status": "skipped_tool",
                "reasons": [
                    "ska2 binary (`ska`) not found; install ska2 to enable SNV sketching"
                ],
            },
        )
        return 0

    out_skf.parent.mkdir(parents=True, exist_ok=True)
    _remove_stale_skf(out_skf)
    token = f"{os.getpid()}.{secrets.token_hex(6)}"
    stage_prefix = out_skf.parent / f".{out_skf.stem}.{token}"
    produced = Path(f"{stage_prefix}.skf")
    manifest = out_skf.parent / f".{sample}.{token}.ska_input.tsv"
    manifest.write_text(f"{sample}\t{contigs.resolve()}\n", encoding="utf-8")
    cmd = [
        ska_bin,
        "build",
        "-k",
        str(conf.kmer_size),
        "--threads",
        str(max(1, int(threads))),
        "-o",
        str(stage_prefix),
        "-f",
        str(manifest),
    ]
    try:
        try:
            proc, timed_out = _run_cmd(cmd, timeout=max(1, int(timeout)))
        except (OSError, subprocess.TimeoutExpired) as exc:
            _remove_stale_skf(out_skf)
            _write_json(
                out_status,
                {
                    **base_payload,
                    "status": "failed",
                    "reasons": [f"ska build failed: {type(exc).__name__}"],
                },
            )
            return 0

        if timed_out:
            _remove_stale_skf(out_skf)
            _write_json(
                out_status,
                {
                    **base_payload,
                    "status": "failed",
                    "reasons": [f"ska build timed out after {max(1, int(timeout))}s"],
                },
            )
            return 0

        if proc.returncode != 0 or not produced.is_file():
            _remove_stale_skf(out_skf)
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1][:300] if detail else f"exit {proc.returncode}"
            _write_json(
                out_status,
                {
                    **base_payload,
                    "status": "failed",
                    "reasons": [f"ska build exited {proc.returncode}: {tail}"],
                },
            )
            return 0

        os.replace(produced, out_skf)
    finally:
        with contextlib.suppress(OSError):
            manifest.unlink(missing_ok=True)
        _remove_stale_skf(produced)
        _remove_stale_skf(stage_prefix)
    version = _ska_version(ska_bin)
    profile_key = f"ska2:{version}:k{conf.kmer_size}:fasta"
    _write_json(
        out_status,
        {
            **base_payload,
            "status": "ok",
            "ska_version": version,
            "profile_key": profile_key,
            "skf_path": str(out_skf.resolve()),
            "skf_sha256": _sha256(out_skf),
        },
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run CheckM2 + gside gated SKA2 sketch build on contigs.fasta"
    )
    parser.add_argument("--sample", required=True)
    parser.add_argument("--contigs", required=True)
    parser.add_argument("--species-json", required=True)
    parser.add_argument("--checkm2-json", required=True)
    parser.add_argument("--out-status", required=True)
    parser.add_argument("--out-skf", required=True)
    parser.add_argument("--enabled", default="true")
    parser.add_argument("--kmer-size", type=int, default=31)
    parser.add_argument("--min-completeness", type=float, default=90.0)
    parser.add_argument("--max-contamination", type=float, default=10.0)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    enabled = str(args.enabled).strip().lower() in {"1", "true", "yes", "on"}
    cfg = SnvGateConfig(
        enabled=enabled,
        kmer_size=args.kmer_size,
        threads=args.threads,
        checkm2_min_completeness=args.min_completeness,
        checkm2_max_contamination=args.max_contamination,
    )
    return run(
        sample=args.sample,
        contigs=Path(args.contigs),
        species_json=Path(args.species_json),
        checkm2_json=Path(args.checkm2_json),
        out_status=Path(args.out_status),
        out_skf=Path(args.out_skf),
        cfg=cfg,
        threads=args.threads,
        timeout=args.timeout,
    )


if __name__ == "__main__":
    sys.exit(main())
