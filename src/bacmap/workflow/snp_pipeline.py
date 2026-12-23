"""Joint SNP variant-calling pipeline helpers (list-arg subprocess only)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def _run_bcftools_step(
    step: str,
    args: list[str],
    *,
    bcftools: str,
    env: dict[str, str],
    timeout: int = 3600,
) -> None:
    try:
        proc = subprocess.run(
            [bcftools, *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"bcftools {step} timed out after {timeout}s"
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"failed to execute bcftools {step}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-1000:]
        raise RuntimeError(
            f"bcftools {step} failed (exit {proc.returncode})"
            + (f": {detail}" if detail else "")
        )


def run_joint_variant_calling(
    *,
    ref: str,
    samples: list[str],
    bams: list[str],
    out_dir: str | Path,
    vcfgz: str | Path,
    pixi_bin: str,
) -> None:
    """Run mpileup → call → reheader → view → index without a shell."""
    if not samples or not bams:
        raise ValueError(
            "joint variant calling requires at least one reads sample with a BAM"
        )
    if len(samples) != len(bams):
        raise ValueError(
            f"sample/BAM count mismatch: {len(samples)} samples vs {len(bams)} BAMs"
        )

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    vcf_path = Path(vcfgz)
    vcf_path.parent.mkdir(parents=True, exist_ok=True)
    rename_tsv = out_path / "joint.vcf.gz.rename.tsv"
    rename_tsv.write_text(
        "".join(
            f"{bam}\t{sample}\n"
            for sample, bam in zip(samples, bams, strict=True)
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PATH"] = f"{pixi_bin}:{env.get('PATH', '')}"
    bcftools = shutil.which("bcftools", path=env["PATH"]) or "bcftools"
    mpileup_bcf = out_path / "joint.mpileup.bcf"
    called_bcf = out_path / "joint.called.bcf"
    reheadered_bcf = out_path / "joint.reheader.bcf"
    try:
        _run_bcftools_step(
            "mpileup",
            [
                "mpileup",
                "-f",
                str(ref),
                "-q",
                "20",
                "-Q",
                "20",
                "--max-depth",
                "200",
                "-Ou",
                "-o",
                str(mpileup_bcf),
                *[str(bam) for bam in bams],
            ],
            bcftools=bcftools,
            env=env,
        )
        _run_bcftools_step(
            "call",
            [
                "call",
                "-mv",
                "--ploidy",
                "1",
                "-Ou",
                "-o",
                str(called_bcf),
                str(mpileup_bcf),
            ],
            bcftools=bcftools,
            env=env,
        )
        _run_bcftools_step(
            "reheader",
            [
                "reheader",
                "-s",
                str(rename_tsv),
                "-o",
                str(reheadered_bcf),
                str(called_bcf),
            ],
            bcftools=bcftools,
            env=env,
        )
        _run_bcftools_step(
            "view",
            [
                "view",
                "-Oz",
                "-o",
                str(vcf_path),
                str(reheadered_bcf),
            ],
            bcftools=bcftools,
            env=env,
        )
        _run_bcftools_step(
            "index",
            ["index", str(vcf_path)],
            bcftools=bcftools,
            env=env,
        )
    finally:
        for intermediate in (mpileup_bcf, called_bcf, reheadered_bcf):
            intermediate.unlink(missing_ok=True)
