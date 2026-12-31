"""FASTQ 测序平台探测（确定性，纯标准库）。

从 reads 的**读长分布**推断平台：ONT/PacBio 长读（中位读长 ≥1 kb、分布宽）与
Illumina 短读（<400 bp、集中）。只读每对文件的前 N 条 read（默认 2,000），
输出平台判断 + 读长统计 + 置信说明；**推断不自动改写分析路径**——检测结果作为
登记时的提示与记录，平台最终由用户/计划参数裁定（PLAN.md #4）。

判断规则（保守，宁缺勿错）：
- ``illumina``：中位 ≤400 bp 且 P90 ≤600 bp；
- ``nanopore``：中位 ≥1,000 bp；
- ``pacbio_hifi``：中位 ≥5,000 bp 且 P10 ≥1,000 bp（HiFi 读长均匀偏长）；
- ``unclear``：介于之间或样本太少（<50 条 read）——如实报告，不猜。
"""

from __future__ import annotations

import gzip
import re
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TextIO

Platform = Literal["illumina", "nanopore", "pacbio_hifi", "unclear"]
HeaderHint = Literal["nanopore", "pacbio_hifi", ""]

_SAMPLE_READS = 2000
_MIN_READS = 50
_MAX_LINE_CHARS = 16 * 1024 * 1024
_ONT_UUID_RE = re.compile(
    r"^@[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:\s|$)",
    re.IGNORECASE,
)
_ONT_TAG_RE = re.compile(
    r"\b(?:runid=|ch=\d+|start_time=|basecall_model_version_id=|sampleid=)"
)
_PACBIO_HEADER_RE = re.compile(
    r"^@m\d{4,}_[^/\s]+/\d+/ccs\b|/ccs(?:\s|$)|\brq=0\.9\d",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FastqProbe:
    """一个 FASTQ 文件的读长与头特征探测结果。"""

    file: str
    n_reads: int
    median_len: int
    p10_len: int
    p90_len: int
    max_len: int
    header_hint: HeaderHint = ""


def _validate_sample_reads(sample_reads: int) -> int:
    if isinstance(sample_reads, bool) or not isinstance(sample_reads, int) or sample_reads <= 0:
        raise ValueError(f"sample_reads must be a positive integer, got {sample_reads!r}")
    return sample_reads


def _read_bounded_line(handle: TextIO) -> str:
    line = handle.readline(_MAX_LINE_CHARS)
    if len(line) >= _MAX_LINE_CHARS and not line.endswith(("\n", "\r")):
        raise ValueError(f"FASTQ line exceeds {_MAX_LINE_CHARS} characters")
    return line


def _sample_reads(path: Path, limit: int) -> tuple[list[int], HeaderHint]:
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    lengths: list[int] = []
    ont_hits = 0
    pacbio_hits = 0
    with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
        while len(lengths) < limit:
            header_raw = _read_bounded_line(handle)
            if not header_raw:
                break
            header = header_raw.rstrip("\r\n")
            if not header.startswith("@"):
                raise ValueError(
                    f"malformed FASTQ record in {path}: expected '@' header"
                )
            seq_raw = _read_bounded_line(handle)
            plus_raw = _read_bounded_line(handle)
            qual_raw = _read_bounded_line(handle)
            if not seq_raw or not plus_raw or not qual_raw:
                raise ValueError(f"truncated FASTQ record in {path}")
            plus = plus_raw.rstrip("\r\n")
            if not plus.startswith("+"):
                raise ValueError(
                    f"malformed FASTQ record in {path}: expected '+' separator"
                )
            seq = seq_raw.rstrip("\r\n")
            qual = qual_raw.rstrip("\r\n")
            if len(qual) != len(seq):
                raise ValueError(
                    f"malformed FASTQ record in {path}: sequence/quality length mismatch"
                )
            lengths.append(len(seq))
            if _ONT_UUID_RE.match(header) or _ONT_TAG_RE.search(header):
                ont_hits += 1
            elif _PACBIO_HEADER_RE.search(header):
                pacbio_hits += 1
    hint: HeaderHint = ""
    if lengths:
        if ont_hits * 2 >= len(lengths):
            hint = "nanopore"
        elif pacbio_hits * 2 >= len(lengths):
            hint = "pacbio_hifi"
    return lengths, hint


def probe_file(path: str | Path, *, sample_reads: int = _SAMPLE_READS) -> FastqProbe:
    limit = _validate_sample_reads(sample_reads)
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"fastq not found: {source}")
    raw_lengths, header_hint = _sample_reads(source, limit)
    lengths = sorted(raw_lengths)
    if not lengths:
        raise ValueError(f"no reads sampled from {source}")

    def pct(fraction: float) -> int:
        return lengths[min(len(lengths) - 1, int(len(lengths) * fraction))]

    return FastqProbe(
        file=str(source),
        n_reads=len(lengths),
        median_len=pct(0.5),
        p10_len=pct(0.1),
        p90_len=pct(0.9),
        max_len=lengths[-1],
        header_hint=header_hint,
    )


def classify(probe: FastqProbe) -> Platform:
    if probe.n_reads < _MIN_READS:
        return "unclear"
    if probe.median_len <= 400 and probe.p90_len <= 600:
        return "illumina"
    if probe.median_len >= 1000:
        # 优先使用 FASTQ 头特征（避免预过滤 <1kb 的 Nanopore 读长分布被误判为 PacBio HiFi）
        if probe.header_hint == "nanopore":
            return "nanopore"
        if probe.header_hint == "pacbio_hifi":
            return "pacbio_hifi"
        # 无头特征时以读长均匀度区分：HiFi 分布集中（P90/P10 <= 4），ONT 跨度更宽
        if (
            probe.median_len >= 5000
            and probe.p10_len >= 1000
            and probe.p90_len <= probe.p10_len * 4
        ):
            return "pacbio_hifi"
        return "nanopore"
    return "unclear"


_PLATFORM_NOTES = {
    "illumina": "short, uniform reads — short-read assembly/QC path",
    "nanopore": "long, broad reads — flye --nano-hq assembly path",
    "pacbio_hifi": "long, uniform reads — flye --pacbio-hifi assembly path",
    "unclear": "length distribution does not match a known platform cleanly",
}


def detect_directory(
    directory: str | Path, *, sample_reads: int = _SAMPLE_READS
) -> dict:
    """探测目录下所有 FASTQ(.gz) 的平台（每文件独立统计，汇总取多数）。"""
    limit = _validate_sample_reads(sample_reads)
    root = Path(directory)
    if not root.is_dir():
        raise FileNotFoundError(f"directory not found: {root}")
    files = sorted(
        p for p in root.iterdir()
        if p.is_file()
        and (
            p.suffix.lstrip(".").lower() in {"fastq", "fq"}
            or p.name.lower().endswith((".fastq.gz", ".fq.gz"))
        )
    )
    if not files:
        raise ValueError(f"no FASTQ files in {root}")
    probes = []
    for path in files:
        try:
            probes.append(probe_file(path, sample_reads=limit))
        except (OSError, ValueError, EOFError, zlib.error):
            continue  # 单文件损坏不阻断目录探测
    if not probes:
        raise ValueError(f"no readable FASTQ files in {root}")
    votes = [classify(p) for p in probes]
    # 多数票（unclear 不参与投票；平票或全部 unclear 则如实 unclear，保守不猜）
    decisive = [v for v in votes if v != "unclear"]
    platform: Platform = "unclear"
    if decisive:
        counts = Counter(decisive)
        top = counts.most_common(2)
        if len(top) == 1 or top[0][1] > top[1][1]:
            platform = top[0][0]
    return {
        "schema": "bacmap.fastq_platform/1",
        "directory": str(root),
        "n_files": len(probes),
        "platform": platform,
        "files": [
            {
                "file": Path(p.file).name,
                "n_reads": p.n_reads,
                "median_len": p.median_len,
                "p10_len": p.p10_len,
                "p90_len": p.p90_len,
                "max_len": p.max_len,
                "vote": v,
            }
            for p, v in zip(probes, votes, strict=True)
        ],
        "note": _PLATFORM_NOTES[platform],
    }
