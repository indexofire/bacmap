from __future__ import annotations

from collections.abc import Sequence

from .hits import Hit


def _half_open_interval(hit: Hit) -> tuple[int, int] | None:
    """Normalize a hit's subject coordinates to 0-based half-open ``[s, e)``.

    ``Hit.from_paf_line`` parses minimap2 PAF's 0-based half-open coordinates;
    BLAST tabular and manually constructed legacy hits use 1-based inclusive
    coordinates. A zero start on a non-PAF hit can only be an origin-based
    half-open coordinate (1-based coordinates start at 1), so keep it as-is.
    Returns ``None`` for zero-length / invalid intervals.
    """
    s, e = hit.subject_start, hit.subject_end
    if s > e:
        s, e = e, s
    if hit.backend == "minimap2":
        if s < 0 or e <= s:
            return None
        return s, e
    if s < 0 or e <= 0:
        return None
    if s == 0:
        return 0, e
    return s - 1, e


def merge_intervals(hits: Sequence[Hit], subject_length: int = 0) -> tuple[float, float]:
    """Merge subject intervals across multiple HSPs for one subject.

    Returns (merged_coverage_pct, length_weighted_identity).
    """
    if not hits:
        return 0.0, 0.0

    if subject_length <= 0:
        subject_length = max(max(h.subject_start, h.subject_end) for h in hits)
    if subject_length <= 0:
        return 0.0, 0.0

    interval_hits: list[tuple[tuple[int, int], Hit]] = []
    for h in hits:
        interval = _half_open_interval(h)
        if interval is None:
            continue
        interval_hits.append((interval, h))

    if not interval_hits:
        return 0.0, 0.0

    # Sort by coordinates so overlapping HSPs are clipped deterministically:
    # only bases not already covered by an earlier interval contribute to the
    # identity average (overlap must not be double-weighted). Because
    # `interval_hits` is sorted ascending by start and `merged` stays disjoint,
    # only `merged[-1]` can overlap `(s, e)` — O(1) per hit instead of O(N).
    interval_hits.sort(key=lambda item: (item[0][0], item[0][1]))
    merged: list[tuple[int, int]] = []
    total_aln = 0.0
    id_sum = 0.0
    for (s, e), h in interval_hits:
        span = e - s
        if span <= 0:
            continue
        aln = float(h.alignment_length)
        if aln <= 0:
            continue
        overlap = max(0, min(e, merged[-1][1]) - s) if merged else 0
        uncovered = max(0, span - overlap)
        fraction = uncovered / span
        weight = aln * fraction
        total_aln += weight
        id_sum += h.identity * weight
        if not merged or s > merged[-1][1]:
            merged.append((s, e))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))

    if not merged:
        return 0.0, 0.0

    covered = sum(e - s for s, e in merged)
    coverage = min((covered / subject_length) * 100.0, 100.0)
    avg_id = (id_sum / total_aln) if total_aln > 0 else 0.0
    return round(coverage, 2), round(avg_id, 2)


def confidence_tier(coverage: float, identity: float) -> str:
    """6-tier quality scoring: perfect/very_high/high/good/low/none."""
    if coverage >= 99.0 and identity >= 99.0:
        return "perfect"
    if coverage >= 99.0 and identity >= 95.0:
        return "very_high"
    if coverage >= 95.0 and identity >= 90.0:
        return "high"
    if coverage >= 90.0 and identity >= 85.0:
        return "good"
    if coverage >= 80.0 and identity >= 80.0:
        return "low"
    return "none"


def classify_allele(
    identity: float,
    coverage: float,
    min_identity: float = 95.0,
    min_coverage: float = 98.0,
) -> tuple[str, int]:
    """4-tier allele classification: (label, score).

    Returns ("exact", 90) / ("novel", 63) / ("partial", 18) / ("missing", 0).
    Exact calls must satisfy both the exact baseline thresholds and the
    caller's custom thresholds; out-of-range thresholds are rejected.
    """
    if not 0.0 <= min_identity <= 100.0:
        raise ValueError(f"min_identity must be within [0, 100], got {min_identity!r}")
    if not 0.0 <= min_coverage <= 100.0:
        raise ValueError(f"min_coverage must be within [0, 100], got {min_coverage!r}")
    exact_identity = max(99.99, min_identity)
    exact_coverage = max(99.9, min_coverage)
    if identity >= exact_identity and coverage >= exact_coverage:
        return "exact", 90
    if coverage >= min_coverage and identity >= min_identity:
        return "novel", 63
    if coverage >= 50.0 and identity >= min_identity:
        return "partial", 18
    return "missing", 0
