#!/usr/bin/env python3
"""Vendor EnteroBase cgMLST schemes locally via `gmlst scheme download`.

Build-time helper. NOT part of the Snakemake DAG — invoked manually by an
operator (or future CI step) to populate `data/reference/cgmlst/<scheme>/`
with a pinned copy of each scheme and a `.meta.json` recording provenance
(download timestamp, locus count, provider, content sha256).

Usage:
    python workflows/bacmap/scripts/vendor_cgmlst_schemes.py
    python workflows/bacmap/scripts/vendor_cgmlst_schemes.py --schemes senterica_2,ecoli_2
    python workflows/bacmap/scripts/vendor_cgmlst_schemes.py --output-dir /tmp/cgmlst

Network-dependent: shells out to `gmlst scheme download` (EnteroBase upstream).
The gmlst binary must be on PATH or resolvable via the pixi env at
`.pixi/envs/default/bin/gmlst`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from bacmap.workflow.proc import run_process_group

_ORIG_SUBPROCESS_RUN = subprocess.run
ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT_DIR = ROOT / "data" / "reference" / "cgmlst"
DEFAULT_GMLST_BIN = "gmlst"
PROVIDER = "EnteroBase"
_SCHEME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

ALL_SCHEMES = ("senterica_2", "ecoli_2", "vparahaemolyticus_3")


def _validate_scheme_name(scheme: str) -> str:
    cleaned = str(scheme or "").strip()
    if not _SCHEME_RE.fullmatch(cleaned) or cleaned in {".", ".."}:
        raise ValueError(f"invalid cgMLST scheme name: {scheme!r}")
    return cleaned


def _resolve_gmlst_bin(explicit: str | None) -> str:
    if explicit:
        return explicit
    default_cand = Path(DEFAULT_GMLST_BIN)
    if default_cand.is_file() and os.access(default_cand, os.X_OK):
        return str(default_cand)
    found = shutil.which("gmlst")
    if not found:
        raise FileNotFoundError(
            "gmlst binary not found: pass --gmlst-bin, install via `pixi install`, "
            f"or ensure gmlst is on PATH (default tried: {DEFAULT_GMLST_BIN})"
        )
    return found


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc, False
    return run_process_group(cmd, cwd=cwd, timeout=timeout)


def _gmlst_version(gmlst_bin: str) -> str:
    try:
        out, timed_out = _run_cmd([gmlst_bin, "--version"], timeout=30)
        if timed_out:
            return "unknown"
        combined = (out.stdout + out.stderr).strip()
        return combined.splitlines()[0] if combined else "unknown"
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"  ! could not determine gmlst version: {exc}", file=sys.stderr)
        return "unknown"


def _count_loci(scheme_dir: Path) -> int:
    """Count locus files in a downloaded scheme directory.

    gmlst scheme download lays down one FASTA per locus (typically *.tfa).
    Any file ending in .tfa/.fasta/.fa is counted; falls back to all files
    if no recognized extension is present.
    """
    if not scheme_dir.exists() or not scheme_dir.is_dir():
        return 0
    candidates = [
        p for p in scheme_dir.iterdir()
        if not p.is_symlink() and p.is_file() and p.suffix.lower() in {".tfa", ".fasta", ".fa", ".fna"}
    ]
    if candidates:
        return len(candidates)
    return sum(1 for p in scheme_dir.iterdir() if not p.is_symlink() and p.is_file())


def _content_sha256(scheme_dir: Path) -> str:
    """SHA-256 over the concatenation of all sorted locus file contents."""
    h = hashlib.sha256()
    if not scheme_dir.exists():
        return h.hexdigest()
    for locus in sorted(p for p in scheme_dir.iterdir() if not p.is_symlink() and p.is_file()):
        h.update(locus.name.encode("utf-8"))
        h.update(b"\0")
        with locus.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
    return h.hexdigest()


def _download_scheme(
    gmlst_bin: str,
    scheme: str,
    scheme_dir: Path,
    *,
    timeout: int = 3600,
) -> dict:
    """Download into a staging dir, validate, then atomically replace.

    The previously vendored scheme directory (and its ``.meta.json``) remains
    untouched until the new download exits 0, contains locus files and its
    metadata has been written; any failure cleans the staging dir only.
    """
    scheme = _validate_scheme_name(scheme)
    parent = scheme_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    stage_parent = Path(tempfile.mkdtemp(prefix=f".{scheme}.stage-", dir=parent))
    try:
        cmd = [
            gmlst_bin,
            "scheme",
            "download",
            "-s",
            scheme,
            "--cache-dir",
            str(stage_parent),
            "--force",
        ]
        print(f"  $ {' '.join(cmd)} -> {scheme_dir}")
        # 网络下载必须设上限：挂死的连接不会自行恢复。1 小时远超正常方案体积所需。
        try:
            result, timed_out = _run_cmd(
                cmd,
                cwd=stage_parent,
                timeout=max(1, int(timeout)),
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"gmlst scheme download timed out for {scheme} after {timeout}s "
                f"(network stall?); existing scheme at {scheme_dir} preserved"
            ) from exc
        except OSError as exc:
            raise RuntimeError(
                f"cannot launch gmlst scheme download for {scheme}: "
                f"{type(exc).__name__}: {exc}; existing scheme preserved"
            ) from exc
        if timed_out:
            raise RuntimeError(
                f"gmlst scheme download timed out for {scheme} after {timeout}s "
                f"(network stall?); existing scheme at {scheme_dir} preserved"
            )
        if result.returncode != 0:
            msg = (
                f"gmlst scheme download failed for {scheme} (exit {result.returncode})\n"
                f"stdout: {result.stdout.strip()}\n"
                f"stderr: {result.stderr.strip()}"
            )
            raise RuntimeError(msg)

        staged = next(
            (
                cand
                for cand in (
                    stage_parent / PROVIDER.lower() / scheme,
                    stage_parent / PROVIDER / scheme,
                    stage_parent / scheme,
                )
                if cand.is_dir()
            ),
            None,
        )
        if staged is None:
            for sub in sorted(stage_parent.iterdir()):
                if sub.is_dir() and (sub / scheme).is_dir():
                    staged = sub / scheme
                    break
        if staged is None or not staged.is_dir():
            siblings = [
                p.name for p in stage_parent.iterdir() if p.is_dir()
            ]
            raise RuntimeError(
                f"gmlst scheme download reported success for {scheme} but "
                f"expected dir under {stage_parent} is missing. Staged siblings: {siblings}"
            )
        locus_count = _count_loci(staged)
        if locus_count <= 0:
            raise RuntimeError(
                f"gmlst scheme download for {scheme} produced a scheme with "
                "no locus files; existing scheme preserved"
            )
        sha = _content_sha256(staged)
        meta = {
            "downloaded_at": _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds"),
            "locus_count": locus_count,
            "scheme": scheme,
            "provider": PROVIDER,
            "content_sha256": sha,
            "gmlst_version": _gmlst_version(gmlst_bin),
        }
        (staged / ".meta.json").write_text(
            json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

        backup: Path | None = None
        if scheme_dir.is_symlink() and not scheme_dir.exists():
            scheme_dir.unlink()
        elif scheme_dir.exists() or scheme_dir.is_symlink():
            backup = parent / f".{scheme}.old-{os.getpid()}-{_dt.datetime.now().timestamp()}"
            counter = 0
            while backup.exists() or backup.is_symlink():
                counter += 1
                backup = parent / f".{scheme}.old-{os.getpid()}-{counter}"
            os.replace(scheme_dir, backup)
        try:
            os.replace(staged, scheme_dir)
        except OSError:
            if backup is not None and (backup.exists() or backup.is_symlink()) and not scheme_dir.exists():
                os.replace(backup, scheme_dir)
                backup = None
            raise
        if backup is not None:
            if backup.is_symlink() or backup.is_file():
                backup.unlink(missing_ok=True)
            else:
                shutil.rmtree(backup, ignore_errors=True)
        return meta
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)


def vendor_scheme(
    scheme: str,
    output_dir: Path,
    gmlst_bin: str,
) -> dict:
    """Download one scheme atomically + write its `.meta.json`. Returns meta."""
    scheme = _validate_scheme_name(scheme)
    print(f"\n=== Vendoring scheme: {scheme} ===")
    scheme_dir = output_dir / scheme
    meta = _download_scheme(gmlst_bin, scheme, scheme_dir)
    meta_path = scheme_dir / ".meta.json"
    print(
        f"  ✓ {scheme}: {meta['locus_count']} loci, "
        f"sha256={str(meta['content_sha256'])[:12]}..."
    )
    print(f"  ✓ wrote {meta_path}")
    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Vendor EnteroBase cgMLST schemes via `gmlst scheme download`. "
            "Build-time helper; not part of the Snakemake DAG."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Default schemes (all 4 are vendored if --schemes is omitted): "
            + ", ".join(ALL_SCHEMES)
        ),
    )
    parser.add_argument(
        "--schemes",
        type=str,
        default=",".join(ALL_SCHEMES),
        help="Comma-separated list of scheme names to vendor (default: all 4)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Root directory to vendor into (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--gmlst-bin",
        type=str,
        default=None,
        help=f"Path to gmlst binary (default: {DEFAULT_GMLST_BIN}, or PATH lookup)",
    )
    args = parser.parse_args(argv)

    schemes = [s.strip() for s in args.schemes.split(",") if s.strip()]
    if not schemes:
        parser.error("--schemes must list at least one scheme")

    try:
        gmlst_bin = _resolve_gmlst_bin(args.gmlst_bin)
    except FileNotFoundError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    print(f"gmlst binary: {gmlst_bin}")
    print(f"output dir:   {args.output_dir}")
    print(f"schemes:      {', '.join(schemes)}")
    args.output_dir.mkdir(parents=True, exist_ok=True)

    failures: list[tuple[str, str]] = []
    for scheme in schemes:
        try:
            vendor_scheme(scheme, args.output_dir, gmlst_bin)
        except (RuntimeError, OSError, ValueError) as exc:
            failures.append((scheme, str(exc)))
            print(f"  ✗ failed to vendor {scheme}: {exc}", file=sys.stderr)

    print(f"\nDone. {len(schemes) - len(failures)}/{len(schemes)} schemes vendored.")
    if failures:
        for scheme, err in failures:
            print(f"  ✗ {scheme}: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
