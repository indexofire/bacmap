from __future__ import annotations

import contextlib
import gzip
import os
import shlex
import signal
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Any

from ._env import which

_LONG_READ_MIN_LEN = 1000


def _ensure_bwa_index(ref: str) -> None:
    if not Path(ref + ".bwt").exists():
        bwa = which("bwa")
        if not bwa:
            raise RuntimeError("bwa not found")
        subprocess.run([bwa, "index", ref], check=True, capture_output=True, timeout=120)


def _sniff_read_type(reads: list[str]) -> str:
    """Inspect the first FASTQ records; any read >= _LONG_READ_MIN_LEN bp ⇒ 'long'.

    Falls back to 'short' when the file cannot be opened (missing, not FASTQ).
    """
    if not reads:
        return "short"
    path = reads[0]
    opener = gzip.open if path.lower().endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 400:  # first ~100 FASTQ records
                    break
                if i % 4 == 1 and len(line.strip()) >= _LONG_READ_MIN_LEN:
                    return "long"
    except (OSError, EOFError, zlib.error, UnicodeError):
        pass
    return "short"


def _signal_process_tree(ap: Any, sig: int) -> None:
    """Signal the aligner's process group (when isolated) and the Popen handle."""
    pid = getattr(ap, "pid", None)
    if (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
        and hasattr(os, "killpg")
    ):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, sig)
    with contextlib.suppress(ProcessLookupError):
        if sig == signal.SIGKILL:
            if hasattr(ap, "kill"):
                ap.kill()
        elif hasattr(ap, "terminate"):
            ap.terminate()


def _run_align_and_sort(
    aligner_cmd: list[str],
    out_bam: str,
    threads: int,
    aligner_name: str,
) -> None:
    """Run the aligner, stream its SAM stdout into samtools sort, then index.

    Uses a pipe instead of buffering the whole SAM in memory (multi-GB for
    deep-coverage samples). Aligner stderr goes to a temp file to avoid
    pipe-buffer deadlock, and is surfaced on failure.
    """
    samtools = which("samtools")
    if not samtools:
        raise RuntimeError("samtools not found")

    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as err:
        with subprocess.Popen(
            aligner_cmd,
            stdout=subprocess.PIPE,
            stderr=err,
            start_new_session=True,
        ) as ap:
            try:
                proc = subprocess.run(
                    [samtools, "sort", "-@", str(threads), "-o", out_bam, "-"],
                    stdin=ap.stdout,
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            except subprocess.TimeoutExpired:
                _signal_process_tree(ap, signal.SIGKILL)  # 不留遗留对齐进程组
                raise RuntimeError("samtools sort timed out (600s)") from None
            except BaseException:
                _signal_process_tree(ap, signal.SIGKILL)
                raise
            finally:
                if ap.stdout is not None:
                    ap.stdout.close()
            if proc.returncode != 0 and hasattr(ap, "poll") and ap.poll() is None:
                _signal_process_tree(ap, signal.SIGTERM)
            try:
                rc = ap.wait(timeout=600 if proc.returncode == 0 else 10)
            except subprocess.TimeoutExpired:
                _signal_process_tree(ap, signal.SIGKILL)
                if proc.returncode != 0:
                    ap.wait()
                    rc = -signal.SIGKILL
                else:
                    raise RuntimeError(f"{aligner_name} timed out (600s)") from None
        err.seek(0)
        aligner_err = err.read(500)
        if proc.returncode != 0 and (
            rc in (0, -signal.SIGPIPE, -signal.SIGTERM, -signal.SIGKILL)
            or (not aligner_err.strip() and bool((proc.stderr or "").strip()))
        ):
            raise RuntimeError(f"samtools sort failed: {proc.stderr[:500]}")
        if rc != 0:
            raise RuntimeError(f"{aligner_name} failed (exit {rc}): {aligner_err}")

    if proc.returncode != 0:
        raise RuntimeError(f"samtools sort failed: {proc.stderr[:500]}")

    subprocess.run([samtools, "index", out_bam], check=True, capture_output=True, timeout=120)


_DISALLOWED_MAPPER_FLAGS = frozenset(
    {
        "-o",
        "--output",
        "--output-file",
        "-d",
        "-H",
        "-R",
        "-T",
        "-S",
        "-f",
        "-j",
        "--split-prefix",
        "--junc-bed",
        "--alt",
        "--",
    }
)
_DISALLOWED_MAPPER_SHORT_LETTERS = frozenset("odHRTSfj")


def _safe_extra_args(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    tokens = shlex.split(raw)
    for tok in tokens:
        head = tok.split("=", 1)[0]
        if head in _DISALLOWED_MAPPER_FLAGS:
            raise ValueError(f"disallowed extra_args flag: {tok!r}")
        if (
            tok.startswith("-")
            and not tok.startswith("--")
            and len(tok) > 1
            and any(ch in _DISALLOWED_MAPPER_SHORT_LETTERS for ch in tok[1:])
        ):
            raise ValueError(f"disallowed extra_args flag: {tok!r}")
    return tokens


class BwaReadMapper:
    def map(
        self,
        reads: list[str],
        reference: str,
        out_bam: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        threads = kwargs.get("threads", os.cpu_count() or 4)
        extra = kwargs.get("extra_args", "")
        extra_tokens = _safe_extra_args(str(extra)) if extra else []

        _ensure_bwa_index(reference)

        bwa = which("bwa")
        if not bwa:
            raise RuntimeError("bwa not found")

        cmd = [bwa, "mem", "-t", str(threads)]
        if extra_tokens:
            cmd += extra_tokens
        cmd += [reference, *reads]

        _run_align_and_sort(cmd, out_bam, threads, "bwa mem")

        return {
            "aligner": "bwa-mem",
            "reference": reference,
            "reads": reads,
            "output_bam": out_bam,
            "paired_end": len(reads) == 2,
            "indexed": Path(out_bam + ".bai").exists(),
        }


class Minimap2ReadMapper:
    def map(
        self,
        reads: list[str],
        reference: str,
        out_bam: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        threads = kwargs.get("threads", os.cpu_count() or 4)
        preset = kwargs.get("preset", "map-ont")
        extra = kwargs.get("extra_args", "")
        extra_tokens = _safe_extra_args(str(extra)) if extra else []

        mm2 = which("minimap2")
        if not mm2:
            raise RuntimeError("minimap2 not found")

        cmd = [mm2, "-ax", preset, "--secondary=no", "-Y", "-t", str(threads)]
        if extra_tokens:
            cmd += extra_tokens
        cmd += [reference, *reads]

        _run_align_and_sort(cmd, out_bam, threads, "minimap2")

        return {
            "aligner": "minimap2",
            "preset": preset,
            "reference": reference,
            "reads": reads,
            "output_bam": out_bam,
            "indexed": Path(out_bam + ".bai").exists(),
        }


def _get_mapper(name: str) -> BwaReadMapper | Minimap2ReadMapper:
    key = name.strip().lower()
    if key in ("bwa", "bwa-mem"):
        return BwaReadMapper()
    if key == "minimap2":
        return Minimap2ReadMapper()
    raise KeyError(f"Unknown read mapper: {name}")


class ReadMapper:
    """Map sequencing reads to a reference genome, producing sorted BAM."""

    @classmethod
    def map(
        cls,
        reads: list[str],
        reference: str,
        out_bam: str,
        mode: str = "auto",
        read_type: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        if read_type is not None and read_type not in ("short", "long"):
            raise ValueError(f"read_type must be 'short' or 'long', got {read_type!r}")
        if mode == "auto":
            mode = cls._select(reads, read_type)
        mapper = _get_mapper(mode)
        return mapper.map(reads, reference, out_bam, **kwargs)

    @staticmethod
    def _select(reads: list[str], read_type: str | None = None) -> str:
        for r in reads:
            if r.lower().endswith(
                (".fasta", ".fa", ".fna", ".fasta.gz", ".fa.gz", ".fna.gz")
            ):
                return "minimap2"
        if read_type is None:
            read_type = _sniff_read_type(reads)
        return "minimap2" if read_type == "long" else "bwa"
