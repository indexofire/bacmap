"""Python-only sequence tool handlers.

Covers bio_seq_stats, bio_seq_ops, bio_fastq_qc, bio_seq_convert. These use
Biopython and return an explicit error if Biopython is not installed.
All handlers return JSON strings. Errors are {"error": "..."}.
"""

from __future__ import annotations

import gzip
import json
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import IO, Any

from ._common import (
    _detect_format,
    _ensure_biopython,
    _validate_input_file,
    _validate_output_file,
    logger,
    tool_handler,
)

_BIOPYTHON_ERROR = (
    "Biopython is required but not installed in this environment (run `pixi install`)."
)


@contextmanager
def _open_seq_text(path: str) -> Iterator[IO[str]]:
    """Open plain or .gz sequence files in text mode."""
    if path.lower().endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            yield fh
    else:
        with open(path, encoding="utf-8", errors="replace") as fh:
            yield fh


@tool_handler
def seq_stats(args: dict[str, Any], **kwargs: Any) -> str:
    resolved, err = _validate_input_file(str(args.get("file", "") or ""), not_found_label="File")
    if resolved is None:
        return json.dumps({"error": err})
    path = str(resolved)
    fmt = args.get("format", "auto")
    fmt = _detect_format(path, fmt)
    bins = args.get("histogram_bins", 20)

    if not _ensure_biopython():
        return json.dumps({"error": _BIOPYTHON_ERROR})

    try:
        from Bio import SeqIO

        with _open_seq_text(path) as fh:
            records = list(SeqIO.parse(fh, fmt))
    except Exception as e:
        logger.exception("seq_stats failed to parse %s file", fmt)
        return json.dumps({"error": f"Failed to parse {fmt} file: {e}"})

    if not records:
        return json.dumps({"error": f"No records found in {fmt} file"})

    lengths = [len(r) for r in records]
    gc_total = 0
    total_bases = sum(lengths)
    for r in records:
        s = str(r.seq).upper()
        gc_total += s.count("G") + s.count("C")

    n50 = _calc_n50(lengths)

    result = {
        "file": path,
        "format": fmt,
        "record_count": len(records),
        "total_bases": total_bases,
        "length": {
            "min": min(lengths),
            "max": max(lengths),
            "mean": round(total_bases / len(lengths), 2),
            "median": _median(lengths),
            "n50": n50,
        },
        "gc_content": round(gc_total / total_bases * 100, 3) if total_bases else 0,
        "length_histogram": _histogram(lengths, bins),
    }

    # FASTQ-specific: quality
    if fmt == "fastq":
        try:
            phred_scores = []
            quals_per_pos: list[list[float]] = []
            for r in records[:5000]:  # sample for speed
                if r.letter_annotations.get("phred_quality"):
                    q = r.letter_annotations["phred_quality"]
                    phred_scores.extend(q)
                    for i, v in enumerate(q):
                        while len(quals_per_pos) <= i:
                            quals_per_pos.append([])
                        quals_per_pos[i].append(v)
            if phred_scores:
                result["quality"] = {
                    "mean_q": round(sum(phred_scores) / len(phred_scores), 2),
                    "q20_fraction": round(
                        sum(1 for q in phred_scores if q >= 20) / len(phred_scores), 4
                    ),
                    "q30_fraction": round(
                        sum(1 for q in phred_scores if q >= 30) / len(phred_scores), 4
                    ),
                    "per_position_mean_q": [round(sum(p) / len(p), 2) for p in quals_per_pos[:200]],
                }
        except Exception as e:
            result["quality_error"] = str(e)

    # Top 10 longest records
    by_len = sorted([(r.id, len(r)) for r in records], key=lambda x: -x[1])[:10]
    result["top_records_by_length"] = [{"id": rid, "length": rl} for rid, rl in by_len]

    return json.dumps(result, indent=2)


def _calc_n50(lengths: list[int]) -> int:
    sorted_lens = sorted(lengths, reverse=True)
    cumsum = 0
    half = sum(sorted_lens) / 2
    for length in sorted_lens:
        cumsum += length
        if cumsum >= half:
            return length
    return 0


def _median(values: Sequence[int | float]) -> float:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0
    if n % 2 == 0:
        return round((s[n // 2 - 1] + s[n // 2]) / 2, 2)
    return s[n // 2]


def _histogram(values: list[int], bins: int = 20) -> list[dict[str, Any]]:
    if not values:
        return []
    lo, hi = min(values), max(values)
    if lo == hi:
        return [{"bin": f"{lo}", "count": len(values)}]
    width = (hi - lo) / bins
    buckets = [0] * bins
    for v in values:
        idx = min(int((v - lo) / width), bins - 1)
        buckets[idx] += 1
    return [
        {"bin": f"{round(lo + i * width)}-{round(lo + (i + 1) * width)}", "count": b}
        for i, b in enumerate(buckets)
    ]


# ---------------------------------------------------------------------------
# bio_seq_ops
# ---------------------------------------------------------------------------

_COMPLEMENT = str.maketrans("ACGTUNacgtun", "TGCAANtgcaan")
_IUPAC = {
    "A": "A",
    "C": "C",
    "G": "G",
    "T": "T",
    "U": "U",
    "R": "[AG]",
    "Y": "[CT]",
    "S": "[GC]",
    "W": "[AT]",
    "K": "[GT]",
    "M": "[AC]",
    "B": "[CGT]",
    "D": "[AGT]",
    "H": "[ACT]",
    "V": "[ACG]",
    "N": "[ACGTN]",
}


def _get_sequence(args: dict[str, Any]) -> tuple[str, str]:
    """Get sequence from args, return (sequence, error_or_empty)."""
    seq = args.get("sequence")
    if seq:
        return seq.upper(), ""
    filepath = args.get("file")
    if not filepath:
        return "", "Provide 'sequence' or 'file'."
    resolved, err = _validate_input_file(str(filepath))
    if resolved is None:
        return "", err
    path = str(resolved)
    if not _ensure_biopython():
        return "", _BIOPYTHON_ERROR
    from Bio import SeqIO

    rid = args.get("record_id")
    with _open_seq_text(path) as fh:
        for rec in SeqIO.parse(fh, _detect_format(path)):
            if rid is None or rec.id == rid:
                return str(rec.seq).upper(), ""
    return "", f"Record '{rid}' not found in {path}."


def _seq_reverse_complement(args: dict[str, Any]) -> str:
    seq, err = _get_sequence(args)
    if err:
        return json.dumps({"error": err})
    rc = seq.translate(_COMPLEMENT)[::-1]
    return json.dumps({"input_length": len(seq), "reverse_complement": rc})


def _seq_translate(args: dict[str, Any]) -> str:
    seq, err = _get_sequence(args)
    if err:
        return json.dumps({"error": err})
    if not _ensure_biopython():
        return json.dumps({"error": _BIOPYTHON_ERROR})
    from Bio.Seq import Seq

    frame = args.get("frame", 0)
    protein = str(Seq(seq[frame:]).translate())
    return json.dumps(
        {
            "input_length": len(seq),
            "frame": frame,
            "protein": protein,
            "protein_length": len(protein),
        }
    )


def _seq_gc_content(args: dict[str, Any]) -> str:
    seq, err = _get_sequence(args)
    if err:
        return json.dumps({"error": err})
    gc = seq.count("G") + seq.count("C")
    return json.dumps(
        {
            "length": len(seq),
            "gc_count": gc,
            "gc_content": round(gc / len(seq) * 100, 3) if seq else 0,
        }
    )


def _seq_gc_skew(args: dict[str, Any]) -> str:
    seq, err = _get_sequence(args)
    if err:
        return json.dumps({"error": err})
    window = args.get("window", 1000)
    skew_vals = []
    for i in range(0, len(seq), window):
        chunk = seq[i : i + window]
        g = chunk.count("G")
        c = chunk.count("C")
        skew = (g - c) / (g + c) if (g + c) else 0
        skew_vals.append({"pos": i, "skew": round(skew, 4)})
    return json.dumps({"window_size": window, "skew_profile": skew_vals})


def _seq_motif_search(args: dict[str, Any]) -> str:
    seq, err = _get_sequence(args)
    if err:
        return json.dumps({"error": err})
    motif = str(args.get("motif", "")).strip().upper()
    if not motif:
        return json.dumps({"error": "Provide 'motif' (IUPAC pattern)."})
    # 只接受 IUPAC 字母：未知字符若透传进正则会被当作元字符（如 '+'/'('），
    # 导致误匹配/非法模式/回溯爆炸；此处 fail-closed 拒绝。
    invalid = sorted({c for c in motif if c not in _IUPAC})
    if invalid:
        return json.dumps(
            {
                "error": (
                    f"Invalid IUPAC motif character(s): {''.join(invalid)!r}; "
                    "allowed: A,C,G,T,U,R,Y,S,W,K,M,B,D,H,V,N"
                )
            }
        )
    regex = "".join(_IUPAC[c] for c in motif)
    matches = [(m.start(), m.end()) for m in re.finditer(regex, seq)]
    return json.dumps(
        {
            "motif": motif,
            "match_count": len(matches),
            "positions": matches[:200],
        }
    )


def _seq_find_orfs(args: dict[str, Any]) -> str:
    seq, err = _get_sequence(args)
    if err:
        return json.dumps({"error": err})
    min_len = args.get("min_orf_len", 30)
    orfs = _find_orfs(seq, min_len)
    return json.dumps(
        {
            "min_orf_length": min_len,
            "orf_count": len(orfs),
            "orfs": orfs[:100],
        }
    )


# 常用限制性内切酶（识别位点）
_RESTRICTION_ENZYMES = {
    "EcoRI": "GAATTC",
    "BamHI": "GGATCC",
    "HindIII": "AAGCTT",
    "XhoI": "CTCGAG",
    "NotI": "GCGGCCGC",
    "NheI": "GCTAGC",
    "SacI": "GAGCTC",
    "KpnI": "GGTACC",
    "PstI": "CTGCAG",
    "SmaI": "CCCGGG",
    "SalI": "GTCGAC",
}


def _seq_restriction_sites(args: dict[str, Any]) -> str:
    seq, err = _get_sequence(args)
    if err:
        return json.dumps({"error": err})
    sites = {}
    for name, site in _RESTRICTION_ENZYMES.items():
        pos = [m.start() for m in re.finditer(site, seq)]
        if pos:
            sites[name] = {"sequence": site, "positions": pos[:50], "count": len(pos)}
    return json.dumps({"restriction_sites": sites})


def _seq_kmer_count(args: dict[str, Any]) -> str:
    seq, err = _get_sequence(args)
    if err:
        return json.dumps({"error": err})
    k = int(args.get("k", 3))
    top = int(args.get("top", 20))
    if k < 1:
        return json.dumps({"error": "k must be >= 1"})
    total_kmers = max(0, len(seq) - k + 1)
    kmers = Counter(seq[i : i + k] for i in range(total_kmers))
    top_kmers = [
        {
            "kmer": km,
            "count": cnt,
            "frequency": round(cnt / total_kmers, 5) if total_kmers else 0.0,
        }
        for km, cnt in kmers.most_common(top)
    ]
    out_file = args.get("output_file")
    if out_file:
        out_path, out_err = _validate_output_file(str(out_file), label="output_file")
        if out_path is None:
            return json.dumps({"error": out_err})
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8") as f:
            for km, cnt in kmers.most_common():
                f.write(f"{km}\t{cnt}\n")
    return json.dumps({"k": k, "unique_kmers": len(kmers), "top": top_kmers})


# 操作分发表：新增操作在此注册，seq_ops 只做校验与分发。
_SEQ_OPERATIONS = {
    "reverse_complement": _seq_reverse_complement,
    "translate": _seq_translate,
    "gc_content": _seq_gc_content,
    "gc_skew": _seq_gc_skew,
    "motif_search": _seq_motif_search,
    "find_orfs": _seq_find_orfs,
    "restriction_sites": _seq_restriction_sites,
    "kmer_count": _seq_kmer_count,
}


@tool_handler
def seq_ops(args: dict[str, Any], **kwargs: Any) -> str:
    op = args.get("operation", "")
    if not op:
        return json.dumps({"error": "Specify 'operation'."})
    handler = _SEQ_OPERATIONS.get(op)
    if handler is None:
        return json.dumps({"error": f"Unknown operation: {op}"})
    return handler(args)


_CODON_TABLE: dict[str, str] = {
    "TTT": "F", "TTC": "F", "TTA": "L", "TTG": "L",
    "CTT": "L", "CTC": "L", "CTA": "L", "CTG": "L",
    "ATT": "I", "ATC": "I", "ATA": "I", "ATG": "M",
    "GTT": "V", "GTC": "V", "GTA": "V", "GTG": "V",
    "TCT": "S", "TCC": "S", "TCA": "S", "TCG": "S",
    "CCT": "P", "CCC": "P", "CCA": "P", "CCG": "P",
    "ACT": "T", "ACC": "T", "ACA": "T", "ACG": "T",
    "GCT": "A", "GCC": "A", "GCA": "A", "GCG": "A",
    "TAT": "Y", "TAC": "Y", "TAA": "*", "TAG": "*",
    "CAT": "H", "CAC": "H", "CAA": "Q", "CAG": "Q",
    "AAT": "N", "AAC": "N", "AAA": "K", "AAG": "K",
    "GAT": "D", "GAC": "D", "GAA": "E", "GAG": "E",
    "TGT": "C", "TGC": "C", "TGA": "*", "TGG": "W",
    "CGT": "R", "CGC": "R", "CGA": "R", "CGG": "R",
    "AGT": "S", "AGC": "S", "AGA": "R", "AGG": "R",
    "GGT": "G", "GGC": "G", "GGA": "G", "GGG": "G",
}
_STOP_CODONS = frozenset({"TAA", "TAG", "TGA"})


def _translate_dna(dna: str) -> str:
    dna_t = dna.upper().replace("U", "T")
    return "".join(
        _CODON_TABLE.get(dna_t[i : i + 3], "X")
        for i in range(0, len(dna_t) - 2, 3)
    )


def _find_orfs(seq: str, min_codons: int = 30) -> list[dict[str, Any]]:
    """Find codon-aligned ORFs (ATG ... stop) in all 6 reading frames."""
    seq_dna = seq.upper().replace("U", "T")
    comp = seq_dna.translate(_COMPLEMENT)[::-1]
    targets = [(seq_dna, "+", f) for f in range(3)] + [(comp, "-", f) for f in range(3)]
    orfs: list[dict[str, Any]] = []
    for target, strand, frame in targets:
        pos = frame
        limit = len(target) - 2
        while pos < limit:
            if target[pos : pos + 3] != "ATG":
                pos += 3
                continue
            end_pos = pos + 3
            found_stop = False
            while end_pos < limit:
                if target[end_pos : end_pos + 3] in _STOP_CODONS:
                    end_pos += 3
                    found_stop = True
                    break
                end_pos += 3
            if not found_stop:
                break
            orf_dna = target[pos:end_pos]
            n_codons = len(orf_dna) // 3
            if n_codons >= min_codons:
                protein_full = _translate_dna(orf_dna[:-3])
                orfs.append(
                    {
                        "start": pos,
                        "end": end_pos,
                        "strand": strand,
                        "frame": frame,
                        "length_codons": n_codons,
                        "length": len(orf_dna),
                        "dna": orf_dna[:120] + ("..." if len(orf_dna) > 120 else ""),
                        "protein": (
                            protein_full[:120]
                            + ("..." if len(protein_full) > 120 else "")
                        ),
                    }
                )
            pos = end_pos
    orfs.sort(key=lambda x: -x["length_codons"])
    return orfs


# ---------------------------------------------------------------------------
# bio_fastq_qc
# ---------------------------------------------------------------------------


def _analyze_single_fastq(
    path: str, sample_reads: int
) -> tuple[dict[str, Any], list[int], list[float]]:
    from Bio import SeqIO

    lengths: list[int] = []
    quals_per_pos: dict[int, list[float]] = {}
    seqs: list[str] = []
    n = 0
    with _open_seq_text(path) as fh:
        for rec in SeqIO.parse(fh, "fastq"):
            if sample_reads and n >= sample_reads:
                break
            lengths.append(len(rec))
            seqs.append(str(rec.seq).upper())
            for i, q in enumerate(rec.letter_annotations.get("phred_quality", [])):
                quals_per_pos.setdefault(i, []).append(q)
            n += 1

    file_report: dict[str, Any] = {
        "file": path,
        "reads_sampled": n,
        "length_min": min(lengths) if lengths else 0,
        "length_max": max(lengths) if lengths else 0,
        "length_mean": round(sum(lengths) / len(lengths), 2) if lengths else 0,
        "per_position_mean_q": [
            round(sum(v) / len(v), 2) for _, v in sorted(quals_per_pos.items())[:200]
        ],
    }
    if seqs:
        unique = len(set(seqs))
        file_report["duplication_rate"] = round(1 - unique / len(seqs), 4)
    quals = [q for v in quals_per_pos.values() for q in v]
    return file_report, lengths, quals


@tool_handler
def fastq_qc(args: dict[str, Any], **kwargs: Any) -> str:
    files = args.get("files", [])
    if not files:
        return json.dumps({"error": "Provide at least one FASTQ 'files' path."})
    if not _ensure_biopython():
        return json.dumps({"error": _BIOPYTHON_ERROR})

    sample_reads = args.get("sample_reads", 100000)
    report: dict[str, Any] = {"files": [], "summary": {}}
    all_lens: list[int] = []
    all_q: list[float] = []
    analyzed_paths: list[str] = []

    md_arg = args.get("report_file")
    md_path = None
    if md_arg:
        md_path, md_err = _validate_output_file(str(md_arg), label="report_file")
        if md_path is None:
            return json.dumps({"error": md_err})

    adapter_arg = args.get("adapter_file")
    adapter_path_obj = None
    if adapter_arg:
        adapter_path_obj, adapter_err = _validate_input_file(
            str(adapter_arg), not_found_label="Adapter file"
        )
        if adapter_path_obj is None and "Access denied" in adapter_err:
            return json.dumps({"error": adapter_err})

    for fp in files:
        resolved, fp_err = _validate_input_file(str(fp), not_found_label="FASTQ file")
        if resolved is None:
            err_msg = "not found" if fp_err.startswith("FASTQ file not found") else fp_err
            report["files"].append({"file": str(fp), "error": err_msg})
            continue
        path = str(resolved)
        try:
            file_report, lengths, quals = _analyze_single_fastq(path, sample_reads)
            all_lens.extend(lengths)
            all_q.extend(quals)
            report["files"].append(file_report)
            analyzed_paths.append(path)
        except Exception as e:
            report["files"].append({"file": path, "error": str(e)})

    # Adapter check (all resolved FASTQ paths, not just the first raw argument)
    if adapter_path_obj is not None and analyzed_paths and all_lens:
        try:
            report["adapter_contamination"] = _check_adapters(
                analyzed_paths, str(adapter_path_obj)
            )
        except Exception as e:
            report["adapter_error"] = str(e)

    if all_q:
        report["summary"]["overall_mean_q"] = round(sum(all_q) / len(all_q), 2)
        report["summary"]["q30_fraction"] = round(sum(1 for q in all_q if q >= 30) / len(all_q), 4)
        report["summary"]["q20_fraction"] = round(sum(1 for q in all_q if q >= 20) / len(all_q), 4)
    if all_lens:
        report["summary"]["total_reads_sampled"] = len(all_lens)
        report["summary"]["length_distribution"] = _histogram(all_lens, 20)

    if md_path is not None:
        md_path.parent.mkdir(parents=True, exist_ok=True)
        _write_fastq_md(str(md_path), report)

    return json.dumps(report, indent=2)


def _check_adapters(
    fastq_paths: str | Sequence[str], adapter_fasta: str
) -> dict[str, Any]:
    from Bio import SeqIO

    paths = [fastq_paths] if isinstance(fastq_paths, str) else list(fastq_paths)
    with _open_seq_text(adapter_fasta) as afh:
        adapters = [
            seq_str
            for r in SeqIO.parse(afh, "fasta")
            if (seq_str := str(r.seq).strip().upper())
        ]
    counts = {a[:20]: 0 for a in adapters}
    total = 0
    for fastq_path in paths:
        with _open_seq_text(fastq_path) as fh:
            for rec in SeqIO.parse(fh, "fastq"):
                if total >= 50000:
                    break
                seq = str(rec.seq).upper()
                for a in adapters:
                    if a[:20] in seq:
                        counts[a[:20]] += 1
                total += 1
        if total >= 50000:
            break
    return {
        "total_checked": total,
        "adapters": counts,
        "contamination_rate": {k: round(v / total, 4) for k, v in counts.items()} if total else {},
    }


def _write_fastq_md(path: str, report: dict[str, Any]) -> None:
    with open(path, "w") as f:
        f.write("# FASTQ Quality Control Report\n\n")
        s = report.get("summary", {})
        f.write(f"**Reads sampled:** {s.get('total_reads_sampled', 'N/A')}\n\n")
        if "overall_mean_q" in s:
            f.write(f"**Mean quality:** Q{s['overall_mean_q']}\n\n")
            f.write(f"**Q30 fraction:** {s.get('q30_fraction', 'N/A')}\n\n")
        for fr in report.get("files", []):
            f.write(f"## {fr.get('file', '?')}\n\n")
            if "error" in fr:
                f.write(f"Error: {fr['error']}\n\n")
                continue
            f.write(f"- Reads sampled: {fr.get('reads_sampled')}\n")
            f.write(
                f"- Length: {fr.get('length_min')}-{fr.get('length_max')} "
                f"(mean {fr.get('length_mean')})\n"
            )
            if "duplication_rate" in fr:
                f.write(f"- Duplication rate: {fr['duplication_rate']:.1%}\n")
            f.write("\n")


# ---------------------------------------------------------------------------
# bio_seq_convert
# ---------------------------------------------------------------------------

# Mapping our format names to Biopython SeqIO format keys
_BIO_FORMAT_MAP = {
    "fasta": "fasta",
    "fastq": "fastq",
    "genbank": "genbank",
    "embl": "embl",
    "nexus": "nexus",
    "phylip": "phylip",
    "stockholm": "stockholm",
    "clustal": "clustal",
}


@tool_handler
def seq_convert(args: dict[str, Any], **kwargs: Any) -> str:
    inp_path, inp_err = _validate_input_file(
        str(args.get("input_file", "")), not_found_label="Input"
    )
    out_arg = args.get("output_file", "")
    out_fmt = args.get("output_format", "fasta")

    if inp_path is None:
        return json.dumps({"error": inp_err})
    if not out_arg:
        return json.dumps({"error": "Provide 'output_file'."})
    out_path, out_err = _validate_output_file(str(out_arg), label="output_file")
    if out_path is None:
        return json.dumps({"error": out_err})
    inp = str(inp_path)
    outp = str(out_path)
    if not _ensure_biopython():
        return json.dumps({"error": _BIOPYTHON_ERROR})

    in_fmt = _detect_format(inp)
    bio_out = _BIO_FORMAT_MAP.get(out_fmt, out_fmt)

    try:
        from Bio import SeqIO

        with _open_seq_text(inp) as fh:
            records = list(SeqIO.parse(fh, in_fmt))
        if not records:
            return json.dumps({"error": f"No records in {inp} ({in_fmt})"})
        # GenBank/EMBL require molecule_type annotation — add a default if missing
        if bio_out in ("genbank", "embl"):
            for rec in records:
                if "molecule_type" not in rec.annotations:
                    rec.annotations["molecule_type"] = "DNA"
        count = SeqIO.write(records, outp, bio_out)
        return json.dumps(
            {
                "input_file": inp,
                "input_format": in_fmt,
                "output_file": outp,
                "output_format": bio_out,
                "records_converted": count,
            }
        )
    except Exception as e:
        logger.exception("seq_convert failed")
        return json.dumps({"error": f"Conversion failed: {e}"})
