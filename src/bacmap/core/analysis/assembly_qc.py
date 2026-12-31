"""描述性组装统计（v1.10.28）。

数据来源是外部工具 **seqkit**（``fx2tab -n -l -g``）的逐 contig 长度/GC；
bacmap 只做聚合与呈现（Nx 曲线、长度/GC 直方图），不产生生物学判定
（ADR-20）。旧运行没有 ``contig_stats.tsv`` 时，读取已存在的 FASTA 仅做
只读回退（长度/GC 计数），不改变任何分析结果。
"""

from __future__ import annotations

import heapq
import math
from bisect import bisect_right
from pathlib import Path
from typing import Any

# 逐 contig 长度分布（左闭右开；最后一箱无上界）
LENGTH_BINS: list[tuple[int, int | None, str]] = [
    (0, 1_000, "<1 kb"),
    (1_000, 5_000, "1–5 kb"),
    (5_000, 10_000, "5–10 kb"),
    (10_000, 25_000, "10–25 kb"),
    (25_000, 50_000, "25–50 kb"),
    (50_000, 100_000, "50–100 kb"),
    (100_000, 250_000, "100–250 kb"),
    (250_000, 500_000, "250–500 kb"),
    (500_000, 1_000_000, "500 kb–1 Mb"),
    (1_000_000, None, "≥ 1 Mb"),
]

GC_BINS: list[tuple[float, float, str]] = [
    (0, 30, "<30%"),
    (30, 35, "30–35%"),
    (35, 40, "35–40%"),
    (40, 45, "40–45%"),
    (45, 50, "45–50%"),
    (50, 55, "50–55%"),
    (55, 60, "55–60%"),
    (60, 101, "≥60%"),
]


_LENGTH_BOUNDS: tuple[int, ...] = tuple(
    high for _low, high, _label in LENGTH_BINS if high is not None
)
_GC_BOUNDS: tuple[float, ...] = tuple(high for _low, high, _label in GC_BINS[:-1])


def _valid_gc(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    gc = float(value)
    return gc if math.isfinite(gc) and 0.0 <= gc <= 100.0 else None


def summarize(
    contigs: list[tuple[str, int, float | None]],
    source: str = "seqkit fx2tab",
) -> dict[str, Any]:
    """[(name, length, gc_pct)] → Nx 曲线、长度/GC 直方图与汇总指标。

    ``source`` records provenance (seqkit TSV vs. legacy FASTA fallback).
    """
    rows: list[tuple[str, int, float | None]] = []
    for name, length, gc in contigs:
        if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
            continue
        rows.append((name, length, _valid_gc(gc)))
    if not rows:
        return {}

    lengths = sorted((length for _name, length, _gc in rows), reverse=True)
    total = sum(lengths)

    # Single two-pointer sweep over sorted descending lengths for all 21 Nx points.
    nx_curve: list[dict[str, int]] = []
    nx_l: dict[int, tuple[int, int]] = {}
    idx = 0
    acc = 0
    n_lengths = len(lengths)
    for x in range(0, 101, 5):
        target = total * x / 100
        while idx < n_lengths and (idx == 0 or acc < target):
            acc += lengths[idx]
            idx += 1
        length_at_x = lengths[idx - 1]
        nx_curve.append({"x": x, "length": length_at_x})
        if x in (50, 75, 90):
            nx_l[x] = (length_at_x, idx)
    n50, l50 = nx_l[50]
    n75, l75 = nx_l[75]
    n90, l90 = nx_l[90]

    # Single O(N) pass for length histogram, GC histogram, and length-weighted GC mean.
    len_counts = [0] * len(LENGTH_BINS)
    len_bps = [0] * len(LENGTH_BINS)
    gc_counts = [0] * len(GC_BINS)
    gc_bps = [0] * len(GC_BINS)
    gc_bases = 0
    gc_weighted = 0.0
    for _name, length, gc in rows:
        lb = bisect_right(_LENGTH_BOUNDS, length)
        len_counts[lb] += 1
        len_bps[lb] += length
        if gc is not None:
            gb = bisect_right(_GC_BOUNDS, gc)
            gc_counts[gb] += 1
            gc_bps[gb] += length
            gc_bases += length
            gc_weighted += gc * length

    length_bins: list[dict[str, Any]] = [
        {"label": label, "count": len_counts[i], "bp": len_bps[i]}
        for i, (_low, _high, label) in enumerate(LENGTH_BINS)
    ]
    gc_bins: list[dict[str, Any]] = [
        {"label": gc_label, "count": gc_counts[i], "bp": gc_bps[i]}
        for i, (_gc_low, _gc_high, gc_label) in enumerate(GC_BINS)
    ]
    gc_mean = round(gc_weighted / gc_bases, 2) if gc_bases else None

    top_indexed = heapq.nlargest(
        8, enumerate(rows), key=lambda pair: (pair[1][1], -pair[0])
    )
    return {
        "source": source,
        "count": len(rows),
        "total_length": total,
        "largest": lengths[0],
        "n50": n50,
        "l50": l50,
        "n75": n75,
        "l75": l75,
        "n90": n90,
        "l90": l90,
        "gc_mean": gc_mean,
        "length_bins": length_bins,
        "gc_bins": gc_bins,
        "nx": nx_curve,
        "top_contigs": [
            {
                "name": (name.split()[0] if name else ""),
                "length": length,
                "gc": round(gc, 2) if gc is not None else None,
            }
            for _i, (name, length, gc) in top_indexed
        ],
    }


def from_seqkit_tsv(path: Path | str) -> dict[str, Any]:
    """``seqkit fx2tab -n -l -g -H``（#name/length/GC）→ 统计块。"""
    contigs: list[tuple[str, int, float | None]] = []
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            saw_header = False
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                if not saw_header:
                    saw_header = True
                    continue
                cells = line.split("\t")
                if len(cells) < 3:
                    continue
                try:
                    len_val = float(cells[1].replace(",", ""))
                except ValueError:
                    continue
                if not math.isfinite(len_val):
                    continue
                length = int(len_val)
                if length <= 0:
                    continue
                try:
                    # seqkit -g 已是百分数（如 45.38）；NaN 或越界时置空。
                    gc_val = float(cells[2])
                    gc = (
                        gc_val
                        if math.isfinite(gc_val) and 0.0 <= gc_val <= 100.0
                        else None
                    )
                except ValueError:
                    gc = None
                contigs.append((cells[0], length, gc))
    except (OSError, UnicodeDecodeError):
        return {}
    return summarize(contigs)


def from_fasta(path: Path | str) -> dict[str, Any]:
    """旧运行回退：从 FASTA 统计逐 contig 长度与 GC（只读、描述性）。"""
    path = Path(path)
    contigs: list[tuple[str, int, float | None]] = []
    name = ""
    in_record = False
    length = 0
    gc_bases = 0
    atgc = 0
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return {}
    with handle:
        for line in handle:
            if line.startswith(">"):
                if in_record and length:
                    gc_pct = 100.0 * gc_bases / atgc if atgc else None
                    contigs.append((name or f"contig_{len(contigs) + 1}", length, gc_pct))
                name = line[1:].strip()
                in_record = True
                length = gc_bases = atgc = 0
                continue
            seq = line.strip().upper()
            if not seq:
                continue
            length += len(seq)
            gc_bases += seq.count("G") + seq.count("C")
            atgc += seq.count("G") + seq.count("C") + seq.count("A") + seq.count("T")
    if in_record and length:
        gc_pct = 100.0 * gc_bases / atgc if atgc else None
        contigs.append((name or f"contig_{len(contigs) + 1}", length, gc_pct))
    return summarize(contigs, source="fasta fallback")


def quast_metrics(text: str) -> dict[str, str]:
    """QUAST 报告文本 → {指标: 值}。

    同时接受两种布局：``report.tsv``（纵向，一行一指标）与
    ``transposed_report.tsv``（横向，首行指标名 + 单行值），分别对应
    collect_summary 嵌入的历史文本与测试夹具。
    """
    lines = [line for line in text.strip("\r\n").splitlines() if line.strip()]
    first = [cell.strip() for cell in lines[0].split("\t")] if lines else []
    # 转置布局：首行 "Assembly" + ≥2 个指标名，数据行列数不超过表头
    # （末列为空时 strip("\r\n") 保留尾随制表符，短行亦补空串）；
    # 纵向 report.tsv 首行是 "Assembly\t<样本名>"（恒 2 列），逐行解析。
    if len(lines) >= 2 and first[0] == "Assembly" and len(first) >= 3:
        raw_values = lines[1].split("\t")
        if len(raw_values) <= len(first):
            values = [cell.strip() for cell in raw_values[1:]]
            if len(values) < len(first) - 1:
                values += [""] * (len(first) - 1 - len(values))
            return dict(zip(first[1:], values, strict=False))
    out: dict[str, str] = {}
    for line in lines:
        cells = line.split("\t")
        if len(cells) == 2 and cells[0].strip() != "Assembly":
            out[cells[0].strip()] = cells[1].strip()
    return out


def _number(value: object, cast: type[int] | type[float]) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        val = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return cast(val)


def _nonneg_int(value: object) -> int | None:
    val = _number(value, int)
    return val if isinstance(val, int) and val >= 0 else None


def _gc_pct(value: object) -> float | None:
    val = _number(value, float)
    return val if isinstance(val, float) and 0.0 <= val <= 100.0 else None


def summary_metrics(steps: dict[str, Any]) -> dict[str, Any]:
    """summary.steps → 列表展示用的基因组大小 / contigs / GC。

    优先级：逐 contig 统计（seqkit 聚合）> QUAST 汇总 > seqkit stats。
    只做描述性提取，不产生判定（ADR-20）；缺数据给 None，由界面显示 —。
    """
    stats = steps.get("assembly_contig_stats")
    if isinstance(stats, dict) and is_usable(stats):
        genome_size = _nonneg_int(stats.get("total_length"))
        contigs = _nonneg_int(stats.get("count"))
        gc_pct = _gc_pct(stats.get("gc_mean"))
        if genome_size is not None or contigs is not None or gc_pct is not None:
            return {
                "genome_size": genome_size,
                "contigs": contigs,
                "gc_pct": gc_pct,
            }
    quast = quast_metrics(str(steps.get("assembly_quast") or ""))
    genome_size = _nonneg_int(quast.get("Total length"))
    contigs = _nonneg_int(quast.get("# contigs"))
    gc_pct = _gc_pct(quast.get("GC (%)"))
    if genome_size is not None or contigs is not None or gc_pct is not None:
        return {"genome_size": genome_size, "contigs": contigs, "gc_pct": gc_pct}
    # 旧运行只有 seqkit stats（无 GC）：num_seqs / sum_len。
    lines = str(steps.get("assembly") or "").strip().splitlines()
    if len(lines) >= 2:
        cells = lines[1].split("\t")
        if len(cells) >= 5:
            return {
                "genome_size": _nonneg_int(cells[4]),
                "contigs": _nonneg_int(cells[3]),
                "gc_pct": None,
            }
    return {"genome_size": None, "contigs": None, "gc_pct": None}


def is_usable(stats: Any) -> bool:
    """summary 里的统计块是否可信（v1.10.29 修复前的 GC 被错误乘 100）。

    ``gc_mean`` 应在 0–100（且非 bool/非有限值）；越界视为错误数据，让调用方回退重算。
    """
    if not isinstance(stats, dict) or not stats:
        return False
    gc = stats.get("gc_mean")
    if gc is None:
        return True
    if isinstance(gc, bool):
        return False
    try:
        val = float(gc)
    except (TypeError, ValueError):
        return False
    return math.isfinite(val) and 0.0 <= val <= 100.0


def load(sample_dir: Path) -> dict[str, Any]:
    """优先 seqkit TSV，旧运行回退 assembly 目录内的 FASTA。"""
    assembly = sample_dir / "assembly"
    stats = from_seqkit_tsv(assembly / "contig_stats.tsv")
    if stats:
        return stats
    candidates = sorted(assembly.glob("*.fasta")) + sorted(assembly.glob("*.fa"))
    for path in candidates:
        stats = from_fasta(path)
        if stats:
            return stats
    return {}
