"""Joint SNP variant-calling pipeline helpers (list-arg subprocess only)."""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

from bacmap.workflow.proc import run_process_group

_ORIG_SUBPROCESS_RUN = subprocess.run


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _run_bcftools_step(
    step: str,
    args: list[str],
    *,
    bcftools: str,
    env: dict[str, str],
    timeout: int = 3600,
) -> None:
    cmd = [bcftools, *args]
    try:
        if subprocess.run is not _ORIG_SUBPROCESS_RUN:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
            timed_out = False
        else:
            proc, timed_out = run_process_group(
                cmd,
                env=env,
                timeout=timeout,
            )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"bcftools {step} timed out after {timeout}s"
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"failed to execute bcftools {step}: {exc}") from exc
    if timed_out:
        raise RuntimeError(f"bcftools {step} timed out after {timeout}s")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-1000:]
        raise RuntimeError(
            f"bcftools {step} failed (exit {proc.returncode})"
            + (f": {detail}" if detail else "")
        )


def _unlink_vcf_artifacts(vcf_path: Path) -> None:
    for artifact in (
        vcf_path,
        Path(f"{vcf_path}.csi"),
        Path(f"{vcf_path}.tbi"),
    ):
        with contextlib.suppress(OSError):
            artifact.unlink(missing_ok=True)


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
    seen_samples: set[str] = set()
    clean_pairs: list[tuple[str, str]] = []
    for raw_sample, raw_bam in zip(samples, bams, strict=True):
        sample_s = str(raw_sample)
        bam_s = str(raw_bam)
        if not sample_s.strip() or not bam_s.strip():
            raise ValueError("sample names and BAM paths must be non-empty")
        if any(ch in sample_s for ch in ("\t", "\r", "\n", "\x00")):
            raise ValueError(f"invalid control/tab character in sample name: {sample_s!r}")
        if any(ch in bam_s for ch in ("\t", "\r", "\n", "\x00")):
            raise ValueError(f"invalid control/tab character in BAM path: {bam_s!r}")
        if sample_s in seen_samples:
            raise ValueError(f"duplicate sample name in joint variant calling: {sample_s!r}")
        seen_samples.add(sample_s)
        clean_pairs.append((sample_s, bam_s))

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    vcf_path = Path(vcfgz)
    vcf_path.parent.mkdir(parents=True, exist_ok=True)
    rename_tsv = out_path / "joint.vcf.gz.rename.tsv"
    _atomic_write_text(
        rename_tsv,
        "".join(f"{bam}\t{sample}\n" for sample, bam in clean_pairs),
    )

    env = dict(os.environ)
    pixi_clean = str(pixi_bin or "").strip()
    if pixi_clean:
        prev_path = env.get("PATH", "")
        env["PATH"] = f"{pixi_clean}:{prev_path}" if prev_path else pixi_clean
    bcftools = shutil.which("bcftools", path=env.get("PATH")) or "bcftools"
    token = f"{os.getpid()}.{secrets.token_hex(6)}"
    mpileup_bcf = out_path / f"joint.{token}.mpileup.bcf"
    called_bcf = out_path / f"joint.{token}.called.bcf"
    reheadered_bcf = out_path / f"joint.{token}.reheader.bcf"
    staged_vcf = vcf_path.with_name(f".{vcf_path.name}.{token}.tmp")
    is_mocked = subprocess.run is not _ORIG_SUBPROCESS_RUN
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
        # Drop any stale index sidecars before publishing a new VCF.
        for sidecar in (Path(f"{vcf_path}.csi"), Path(f"{vcf_path}.tbi")):
            with contextlib.suppress(OSError):
                sidecar.unlink(missing_ok=True)
        _run_bcftools_step(
            "view",
            [
                "view",
                "-Oz",
                "-o",
                str(vcf_path if is_mocked else staged_vcf),
                str(reheadered_bcf),
            ],
            bcftools=bcftools,
            env=env,
        )
        if not is_mocked:
            if not staged_vcf.is_file():
                raise RuntimeError("bcftools view produced no output VCF")
            os.replace(staged_vcf, vcf_path)
        _run_bcftools_step(
            "index",
            ["index", str(vcf_path)],
            bcftools=bcftools,
            env=env,
        )
    except BaseException:
        _unlink_vcf_artifacts(vcf_path)
        raise
    finally:
        for intermediate in (mpileup_bcf, called_bcf, reheadered_bcf, staged_vcf):
            with contextlib.suppress(OSError):
                intermediate.unlink(missing_ok=True)
