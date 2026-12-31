#!/usr/bin/env python3
"""Generate cohort-level SNP summary JSON from tree + alignment artifacts.

Reads:
  - core.treefile (Newick)
  - core_snps.fasta (alignment)

Writes:
  - snp_summary.json (tree + pairwise distances + stats)
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

_DNA_BASES = frozenset({"A", "C", "G", "T"})
_VALID_TABLE = bytes(ord("1") if chr(i) in "ACGTacgt" else ord("0") for i in range(256))
_B0_TABLE = bytes(ord("1") if chr(i) in "CTct" else ord("0") for i in range(256))
_B1_TABLE = bytes(ord("1") if chr(i) in "GTgt" else ord("0") for i in range(256))


def read_fasta(path: str) -> dict[str, str]:
    seqs: dict[str, str] = {}
    name = None
    chunks: list[str] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith(">"):
                if name is not None:
                    seqs[name] = "".join(chunks).upper()
                name = line[1:]
                chunks = []
            else:
                chunks.append(line)
    if name is not None:
        seqs[name] = "".join(chunks).upper()
    return seqs


def _encode_dna_masks(seq: str) -> tuple[int, int, int, int]:
    raw = seq.encode("ascii", errors="replace")
    if not raw:
        return 0, 0, 0, 0
    return (
        int(raw.translate(_VALID_TABLE), 2),
        int(raw.translate(_B0_TABLE), 2),
        int(raw.translate(_B1_TABLE), 2),
        len(raw),
    )


def pairwise_distances(seqs: dict[str, str]) -> dict[str, int]:
    names = list(seqs.keys())
    encoded = [_encode_dna_masks(seqs[name]) for name in names]
    distances: dict[str, int] = {}
    for i in range(len(names)):
        vi, b0i, b1i, li = encoded[i]
        ni = names[i]
        for j in range(i + 1, len(names)):
            vj, b0j, b1j, lj = encoded[j]
            if li == lj:
                diff = vi & vj & ((b0i ^ b0j) | (b1i ^ b1j))
            elif li > lj:
                shift = li - lj
                diff = (vi >> shift) & vj & (((b0i >> shift) ^ b0j) | ((b1i >> shift) ^ b1j))
            else:
                shift = lj - li
                diff = vi & (vj >> shift) & ((b0i ^ (b0j >> shift)) | (b1i ^ (b1j >> shift)))
            distances[f"{ni}|{names[j]}"] = diff.bit_count()
    return distances


def count_missing(seqs: dict[str, str]) -> float:
    if not seqs:
        return 0.0
    total = 0
    valid = 0
    for s in seqs.values():
        raw = s.encode("ascii", errors="replace")
        total += len(raw)
        if raw:
            valid += int(raw.translate(_VALID_TABLE), 2).bit_count()
    return (total - valid) / total if total > 0 else 0.0


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate SNP summary JSON")
    parser.add_argument("treefile", help="Path to Newick treefile")
    parser.add_argument("fasta", help="Path to alignment FASTA")
    parser.add_argument("output", help="Output JSON path")
    parser.add_argument("--group", default=None, help="SNP group name (e.g. salmonella)")
    parser.add_argument("--organism", default=None, help="Organism label")
    args = parser.parse_args()

    tree_path = Path(args.treefile)
    fasta_path = Path(args.fasta)

    if not tree_path.exists():
        print(f"ERROR: treefile not found: {tree_path}", file=sys.stderr)
        return 1
    if not fasta_path.exists():
        print(f"ERROR: FASTA not found: {fasta_path}", file=sys.stderr)
        return 1

    newick = tree_path.read_text(encoding="utf-8").strip()
    seqs = read_fasta(str(fasta_path))

    n_sites = len(next(iter(seqs.values()))) if seqs else 0
    distances = pairwise_distances(seqs)
    missing_rate = count_missing(seqs)

    summary = {
        "tree_newick": newick,
        "n_snp_sites": n_sites,
        "n_samples": len(seqs),
        "samples": list(seqs.keys()),
        "pairwise_distances": distances,
        "missing_rate": round(missing_rate, 4),
    }
    if args.group:
        summary["group"] = args.group
    if args.organism:
        summary["organism"] = args.organism

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.name}.", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, indent=2))
        os.replace(tmp_name, out_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise

    print(f"SNP summary: {len(seqs)} taxa, {n_sites} sites, {len(distances)} pairs", file=sys.stderr)
    print(f"Written: {args.output}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
