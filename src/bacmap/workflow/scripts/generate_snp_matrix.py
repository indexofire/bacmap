#!/usr/bin/env python3
"""Generate whole-genome SNP matrix in FASTA format from a multi-sample VCF.

Strategy: whole-genome mode (snippy-core style)
  - Includes ALL variant sites (not just strict core)
  - Missing genotypes (./.:) filled with N
  - Low QUAL sites filtered out
  - Only biallelic SNPs (len(ref)==1, len(alt)==1)

Usage:
    python generate_snp_matrix.py <input.vcf.gz> <output.fasta> [--min-qual 30]
"""
from __future__ import annotations

import argparse
import contextlib
import gzip
import math
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

_DNA_BASES = frozenset({"A", "C", "G", "T"})
_N_ORD = ord("N")
_VALID_TABLE = bytes(ord("1") if chr(i) in "ACGTacgt" else ord("0") for i in range(256))
_B0_TABLE = bytes(ord("1") if chr(i) in "CTct" else ord("0") for i in range(256))
_B1_TABLE = bytes(ord("1") if chr(i) in "GTgt" else ord("0") for i in range(256))


def _validate_min_qual(min_qual: float) -> float:
    if isinstance(min_qual, bool) or not math.isfinite(min_qual):
        raise ValueError(f"min_qual must be a finite number, got {min_qual!r}")
    return float(min_qual)


def _is_single_base_snp(ref: str, alt: str) -> bool:
    """True only when REF and every comma-separated ALT are single DNA bases (A/C/G/T)."""
    if len(ref) != 1 or ref.upper() not in _DNA_BASES or not alt:
        return False
    alts = alt.split(",")
    return bool(alts) and all(len(allele) == 1 and allele.upper() in _DNA_BASES for allele in alts)


def read_vcf(vcf_path: str, min_qual: float = 30.0) -> tuple[list[str], list[list[str]]]:
    min_qual = _validate_min_qual(min_qual)
    opener = gzip.open if vcf_path.endswith(".gz") else open

    samples: list[str] = []
    variants: list[list[str]] = []

    with opener(vcf_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\r\n")
            if line.startswith("##"):
                continue
            if line.startswith("#CHROM"):
                samples = line.split("\t")[9:]
                continue
            if not line or line.startswith("#") or not samples:
                continue

            fields = line.split("\t")
            if len(fields) < 9 + len(samples):
                continue
            ref = fields[3]
            alt = fields[4]
            qual_str = fields[5]

            if not _is_single_base_snp(ref, alt):
                continue

            try:
                qual = float(qual_str) if qual_str != "." else 0.0
            except ValueError:
                qual = 0.0
            if not math.isfinite(qual) or qual < min_qual:
                continue

            variants.append(fields)

    return samples, variants


def genotype_to_allele(gt: str, ref: str, alts: list[str]) -> str:
    """Convert a GT field to an allele code.

    Bacterial genomes are effectively haploid, so heterozygous calls
    (0/1) are treated as ALT. Missing or partial-missing calls (./., 0/., ./1)
    and out-of-range/malformed allele indices in any position become N.
    """
    if not gt:
        return "N"

    parts = gt.replace("|", "/").split("/")
    if not parts:
        return "N"

    max_allele = len(alts)
    first_nonzero: int | None = None
    for part in parts:
        if not part or not part.isascii() or not part.isdigit():
            return "N"
        idx = int(part)
        if idx > max_allele:
            return "N"
        if idx > 0 and first_nonzero is None:
            first_nonzero = idx

    if first_nonzero is None:
        return ref.upper()
    return alts[first_nonzero - 1].upper()


def _genotype_to_byte(gt: str, ref_ord: int, alt_ords: list[int]) -> int:
    if not gt:
        return _N_ORD
    if gt == "0/0" or gt == "0|0" or gt == "0":
        return ref_ord
    if (gt == "1/1" or gt == "1|1" or gt == "1" or gt == "0/1" or gt == "1/0") and alt_ords:
        return alt_ords[0]
    parts = gt.replace("|", "/").split("/")
    if not parts:
        return _N_ORD
    max_allele = len(alt_ords)
    first_nonzero: int | None = None
    for part in parts:
        if not part or not part.isascii() or not part.isdigit():
            return _N_ORD
        idx = int(part)
        if idx > max_allele:
            return _N_ORD
        if idx > 0 and first_nonzero is None:
            first_nonzero = idx
    if first_nonzero is None:
        return ref_ord
    return alt_ords[first_nonzero - 1]


def build_snp_matrix(
    samples: list[str], variants: list[list[str]]
) -> tuple[list[list[str]], list[list[str]]]:
    snp_sites: list[list[str]] = []

    for fields in variants:
        if len(fields) < 9 + len(samples):
            continue
        ref = fields[3].upper()
        alt = fields[4].upper()
        if not _is_single_base_snp(ref, alt):
            continue
        alts = alt.split(",")
        fmt_keys = fields[8].split(":")
        if "GT" not in fmt_keys:
            continue
        gt_idx = fmt_keys.index("GT")

        sample_alleles: list[str] = []
        for i in range(len(samples)):
            sample_data = fields[9 + i].split(":")
            gt = sample_data[gt_idx] if gt_idx < len(sample_data) else "./."
            sample_alleles.append(genotype_to_allele(gt, ref, alts))

        if any(a != ref and a != "N" for a in sample_alleles):
            snp_sites.append(sample_alleles)

    # Transpose: snp_sites[site][sample] -> matrix[sample][site]
    matrix = [[site[i] for site in snp_sites] for i in range(len(samples))]

    return snp_sites, matrix


def stream_vcf_matrix(
    vcf_path: str, min_qual: float = 30.0
) -> tuple[list[str], list[bytearray], int, int]:
    """Stream VCF directly into per-sample bytearrays (1 byte per SNP cell)."""
    min_qual = _validate_min_qual(min_qual)
    opener = gzip.open if vcf_path.endswith(".gz") else open

    samples: list[str] = []
    seqs: list[bytearray] = []
    n_samples = 0
    n_qual_variants = 0
    n_sites = 0
    row_buf = bytearray()

    with opener(vcf_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\r\n")
            if line.startswith("##"):
                continue
            if line.startswith("#CHROM"):
                samples = line.split("\t")[9:]
                n_samples = len(samples)
                seqs = [bytearray() for _ in range(n_samples)]
                row_buf = bytearray(n_samples)
                continue
            if not line or line.startswith("#") or not n_samples:
                continue

            fields = line.split("\t")
            if len(fields) < 9 + n_samples:
                continue
            ref = fields[3]
            alt = fields[4]
            if not _is_single_base_snp(ref, alt):
                continue

            qual_str = fields[5]
            try:
                qual = float(qual_str) if qual_str != "." else 0.0
            except ValueError:
                qual = 0.0
            if not math.isfinite(qual) or qual < min_qual:
                continue

            n_qual_variants += 1
            fmt = fields[8]
            if fmt == "GT" or fmt.startswith("GT:"):
                gt_idx = 0
            else:
                fmt_keys = fmt.split(":")
                if "GT" not in fmt_keys:
                    continue
                gt_idx = fmt_keys.index("GT")

            ref_ord = ord(ref.upper())
            alt_ords = [ord(a) for a in alt.upper().split(",")]
            has_alt = False
            if gt_idx == 0:
                for i in range(n_samples):
                    raw_cell = fields[9 + i]
                    colon = raw_cell.find(":")
                    gt = raw_cell if colon < 0 else raw_cell[:colon]
                    allele = _genotype_to_byte(gt, ref_ord, alt_ords)
                    row_buf[i] = allele
                    if allele != ref_ord and allele != _N_ORD:
                        has_alt = True
            else:
                for i in range(n_samples):
                    sample_data = fields[9 + i].split(":")
                    gt = sample_data[gt_idx] if gt_idx < len(sample_data) else "./."
                    allele = _genotype_to_byte(gt, ref_ord, alt_ords)
                    row_buf[i] = allele
                    if allele != ref_ord and allele != _N_ORD:
                        has_alt = True

            if has_alt:
                for i in range(n_samples):
                    seqs[i].append(row_buf[i])
                n_sites += 1

    return samples, seqs, n_qual_variants, n_sites


def write_fasta(
    output_path: str,
    samples: list[str],
    matrix: Sequence[Sequence[str] | bytearray | bytes],
) -> None:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for i, sample in enumerate(samples):
                row = matrix[i]
                seq = (
                    row.decode("ascii")
                    if isinstance(row, (bytes, bytearray))
                    else "".join(row)
                )
                f.write(f">{sample}\n{seq}\n")
        os.replace(tmp_name, out)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate whole-genome SNP matrix in FASTA format"
    )
    parser.add_argument("input_vcf", help="Multi-sample VCF (.vcf or .vcf.gz)")
    parser.add_argument("output_fasta", help="Output FASTA alignment path")
    parser.add_argument(
        "--min-qual",
        type=float,
        default=30.0,
        help="Minimum QUAL score (default: 30)",
    )
    args = parser.parse_args()

    try:
        min_qual = _validate_min_qual(args.min_qual)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if not Path(args.input_vcf).exists():
        print(f"ERROR: input VCF not found: {args.input_vcf}", file=sys.stderr)
        return 1

    print(f"Reading VCF: {args.input_vcf}", file=sys.stderr)
    samples, seqs, n_variants, n_sites = stream_vcf_matrix(args.input_vcf, min_qual)
    print(f"  Samples: {len(samples)}", file=sys.stderr)
    print(f"  Variants (QUAL>={min_qual}, biallelic SNP): {n_variants}", file=sys.stderr)

    print("Building SNP matrix (whole-genome mode, N for missing)...", file=sys.stderr)
    print(f"  SNP sites (>=1 sample differs from REF): {n_sites}", file=sys.stderr)

    total_cells = len(samples) * n_sites
    missing_cells = sum(seq.count(b"N") for seq in seqs)
    if total_cells > 0:
        pct = 100.0 * missing_cells / total_cells
        print(f"  Missing cells: {missing_cells}/{total_cells} ({pct:.1f}%)", file=sys.stderr)

    if len(samples) >= 2 and n_sites > 0:
        print("\nPairwise SNP distances:", file=sys.stderr)
        encoded: list[tuple[int, int, int]] = []
        for row in seqs:
            raw = bytes(row)
            encoded.append(
                (
                    int(raw.translate(_VALID_TABLE), 2),
                    int(raw.translate(_B0_TABLE), 2),
                    int(raw.translate(_B1_TABLE), 2),
                )
            )
        for i in range(len(samples)):
            vi, b0i, b1i = encoded[i]
            for j in range(i + 1, len(samples)):
                vj, b0j, b1j = encoded[j]
                both_valid = vi & vj
                compared = both_valid.bit_count()
                d = (both_valid & ((b0i ^ b0j) | (b1i ^ b1j))).bit_count()
                print(
                    f"  {samples[i]} vs {samples[j]}: {d} SNPs ({compared} compared)",
                    file=sys.stderr,
                )

    write_fasta(args.output_fasta, samples, seqs)
    print(
        f"\nFASTA written: {args.output_fasta} ({len(samples)} taxa x {n_sites} sites)",
        file=sys.stderr,
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
