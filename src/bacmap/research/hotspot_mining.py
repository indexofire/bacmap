"""研究热点命中集的描述性挖掘概览（v1.10.76，P4）。

输入是热点当前命中集与一个**背景集**（全库，或同物种且未命中）。输出：

- 命中/背景的物种、MLST ST、省份、样本来源分布；
- 按采集月份（缺失时用分析日期）的时间趋势；
- 命中基因频率，以及“命中集 vs 背景集”的 2×2 富集（OR/CI/Fisher p/BH q）；
- 命中集内共现的基因对（描述性，不做组合显著性）。

边界：全部为描述性筛选，不建立因果、不生成 Claim、不改变证据等级；q 值只用于
排序/预算控制，任何候选都应在独立数据上确认。
"""

from __future__ import annotations

import inspect
from collections import Counter
from pathlib import Path
from typing import Any

from bacmap.research.hotspots import (
    HotspotMatch,
    QuerySubject,
    load_subjects,
    period_key,
)
from bacmap.research.stats import associate_counts, benjamini_hochberg

MAX_BACKGROUND = 50000
UNKNOWN_PERIOD = "unknown"


def _pct(count: int, total: int) -> float:
    return round((count / total) * 100, 4) if total else 0.0


def _distribution(
    values: list[str], total: int, limit: int | None = 20
) -> list[dict[str, Any]]:
    counts = Counter(value for value in values if value)
    pairs = counts.most_common(limit) if limit is not None else list(counts.items())
    return [
        {"name": name, "count": count, "pct": _pct(count, total)}
        for name, count in pairs
    ]


def _period(subject: QuerySubject) -> str:
    """采集/分离日期的时间桶；缺失或不可解析时单独归入 unknown（不回退分析日期）。"""
    for key in ("collection_date", "isolation_date"):
        period = period_key(subject.metadata.get(key))
        if period:
            return period
    return UNKNOWN_PERIOD


def _lift(
    in_matches: int,
    match_total: int,
    in_background: int,
    background_total: int,
) -> float | None:
    """lift = P(gene|match) / P(gene|background)，用原始整数计数计算。"""
    if (
        in_matches <= 0
        or match_total <= 0
        or in_background <= 0
        or background_total <= 0
    ):
        return None
    return round(
        (in_matches / match_total) / (in_background / background_total), 4
    )


def _gene_counts(subjects: list[QuerySubject]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for subject in subjects:
        for gene in set(subject.amr_genes):
            if gene:
                counts[gene] += 1
    return counts


def _enrichment(
    match_subjects: list[QuerySubject],
    background_subjects: list[QuerySubject],
    *,
    min_matches: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    match_counts = _gene_counts(match_subjects)
    background_counts = _gene_counts(background_subjects)
    match_total = len(match_subjects)
    background_total = len(background_subjects)
    if background_total == 0:
        return [], ["background set is empty; enrichment statistics are unavailable"]
    if match_total == 0:
        return [], ["match set is empty; enrichment statistics are unavailable"]
    tested: list[dict[str, Any]] = []
    warnings: list[str] = []
    for gene, in_matches in match_counts.items():
        if in_matches < min_matches:
            continue
        in_background = background_counts.get(gene, 0)
        stat = associate_counts(
            in_matches,
            match_total - in_matches,
            in_background,
            background_total - in_background,
        )
        tested.append(
            {
                "gene": gene,
                "in_matches": in_matches,
                "match_total": match_total,
                "match_pct": _pct(in_matches, match_total),
                "in_background": in_background,
                "background_total": background_total,
                "background_pct": _pct(in_background, background_total),
                "odds_ratio": stat.odds_ratio,
                "ci_low": stat.ci_low,
                "ci_high": stat.ci_high,
                "p_value": stat.p_value,
                "q_value": None,
                "lift": _lift(
                    in_matches,
                    match_total,
                    in_background,
                    background_total,
                ),
            }
        )
    q_values = benjamini_hochberg([item["p_value"] for item in tested])
    for item, q_value in zip(tested, q_values, strict=True):
        item["q_value"] = q_value
    tested.sort(
        key=lambda item: (
            item["q_value"] is None,
            item["q_value"] if item["q_value"] is not None else 1.0,
            -(item["odds_ratio"] or 0.0),
            item["gene"],
        )
    )
    if len(tested) > 50:
        warnings.append("more than 50 genes tested; BH q-values are exploratory only")
    return tested[:20], warnings


def _lab_tests(subjects: list[QuerySubject]) -> list[dict[str, Any]]:
    from bacmap.research.stats import _lab_result_status

    counts: dict[str, dict[str, int]] = {}
    for subject in subjects:
        seen: set[str] = set()
        for lab in subject.labs:
            test_name = str(lab.get("test_name") or "").strip()
            if not test_name or test_name in seen:
                continue
            seen.add(test_name)
            entry = counts.setdefault(
                test_name,
                {"resistant": 0, "susceptible": 0, "intermediate": 0, "total": 0},
            )
            entry["total"] += 1
            raw_interp = lab.get("interpretation")
            status, diag = _lab_result_status(raw_interp, lab.get("result"))
            if status is True:
                entry["resistant"] += 1
            elif status is False:
                entry["susceptible"] += 1
            elif "intermediate" in diag:
                entry["intermediate"] += 1
    ordered = sorted(
        counts.items(), key=lambda item: (-item[1]["total"], item[0])
    )
    return [{"test_name": name, **values} for name, values in ordered[:20]]


def _gene_pairs(subjects: list[QuerySubject], *, min_count: int = 2) -> list[dict[str, Any]]:
    gene_freq = _gene_counts(subjects)
    frequent = {gene for gene, count in gene_freq.items() if count >= min_count}
    if len(frequent) < 2:
        return []
    counts: Counter[tuple[str, str]] = Counter()
    for subject in subjects:
        genes = sorted({gene for gene in subject.amr_genes if gene in frequent})
        for index, left in enumerate(genes):
            for right in genes[index + 1 :]:
                counts[(left, right)] += 1
    total = len(subjects)
    ordered = sorted(
        ((pair, count) for pair, count in counts.items() if count >= min_count),
        key=lambda item: (-item[1], item[0][0], item[0][1]),
    )[:20]
    return [
        {
            "genes": [left, right],
            "count": count,
            "pct": _pct(count, total),
        }
        for (left, right), count in ordered
    ]


def _load_background_subjects(home: Path | str) -> list[QuerySubject]:
    """Load background subjects without metadata when load_subjects supports it."""
    params = inspect.signature(load_subjects).parameters
    supports_kw = "include_metadata" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if supports_kw:
        return load_subjects(home, include_metadata=False)
    return load_subjects(home)


def summarize_hotspot(
    home: Path | str,
    hotspot_id: str,
    *,
    queryer_id: str | None = None,
    background: str = "all",
    min_matches: int = 2,
    match_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Return a descriptive mining summary for a hotspot's current matches."""
    from bacmap.research.hotspots import HotspotStore

    if background not in {"all", "same_species"}:
        raise ValueError("background must be 'all' or 'same_species'")
    if min_matches < 1:
        raise ValueError("min_matches must be >= 1")

    page_size = 500
    all_matches: list[HotspotMatch] = []
    declared_total: int | None = None
    with HotspotStore(home) as store:
        store.get_hotspot(hotspot_id)
        iter_fn = getattr(store, "iter_matches", None)
        if callable(iter_fn):
            list_fn = getattr(store, "list_matches", None)
            if callable(list_fn):
                _probe, declared_total = list_fn(
                    hotspot_id,
                    queryer_id=queryer_id,
                    include_dismissed=True,
                    limit=1,
                )
            all_matches = list(
                iter_fn(
                    hotspot_id,
                    queryer_id=queryer_id,
                    include_dismissed=True,
                )
            )
        else:
            offset = 0
            declared_total = 0
            while True:
                page, page_total = store.list_matches(
                    hotspot_id,
                    queryer_id=queryer_id,
                    include_dismissed=True,
                    limit=page_size,
                    offset=offset,
                )
                declared_total = page_total
                all_matches.extend(page)
                offset += len(page)
                if not page or offset >= page_total:
                    break
    collected = len(all_matches)
    all_hotspot_subject_ids = {match.subject_id for match in all_matches}
    dismissed_subject_ids = {
        match.subject_id for match in all_matches if match.dismissed_at
    }
    if match_ids is not None:
        wanted_ids = {str(item) for item in match_ids}
        all_matches = [
            match for match in all_matches if match.match_id in wanted_ids
        ]
    matches = [match for match in all_matches if not match.dismissed_at]
    warnings: list[str] = []
    if declared_total is not None and collected < declared_total:
        warnings.append(
            f"match list truncated to {collected} of {declared_total} matches;"
            " background exclusion may be incomplete"
        )
    subject_ids = sorted({match.subject_id for match in matches})
    current = {
        subject.strain_id: subject
        for subject in load_subjects(home, strain_ids=subject_ids)
    }
    match_subjects = [current[strain_id] for strain_id in subject_ids if strain_id in current]
    missing = len(subject_ids) - len(match_subjects)

    known_ids = all_hotspot_subject_ids | dismissed_subject_ids
    match_species = {subject.species for subject in match_subjects if subject.species}
    if background == "same_species" and not match_species:
        background_subjects: list[QuerySubject] = []
    else:
        # Background enrichment only uses strain_id, species, and amr_genes; skip
        # loading full strain/specimen metadata and lab_results for all strains.
        all_subjects = _load_background_subjects(home)
        background_subjects = [
            subject
            for subject in all_subjects
            if subject.strain_id not in known_ids
            and (background != "same_species" or subject.species in match_species)
        ]
    if len(background_subjects) > MAX_BACKGROUND:
        background_subjects = background_subjects[:MAX_BACKGROUND]
        warnings.append(
            f"background truncated to {MAX_BACKGROUND} subjects; results are approximate"
        )

    enrichment, enrich_warnings = _enrichment(
        match_subjects, background_subjects, min_matches=min_matches
    )
    warnings.extend(enrich_warnings)
    if missing:
        warnings.append(
            f"{missing} matched strains are no longer in the current index"
        )

    match_total = len(match_subjects)
    background_total = len(background_subjects)
    periods = [_period(subject) for subject in match_subjects]
    gene_values = [
        gene
        for subject in match_subjects
        for gene in dict.fromkeys(subject.amr_genes)
    ]
    return {
        "hotspot_id": hotspot_id,
        "queryer_id": queryer_id or "",
        "background": background,
        "n_matches": len(matches),
        "n_unique_strains": len(subject_ids),
        "n_indexed_matches": match_total,
        "n_background": background_total,
        "missing_subjects": missing,
        "genes": {
            "distribution": _distribution(gene_values, match_total),
            "enrichment": enrichment,
        },
        "gene_pairs": _gene_pairs(match_subjects),
        "lab_tests": _lab_tests(match_subjects),
        "species": _distribution(
            [subject.species for subject in match_subjects], match_total
        ),
        "mlst_st": _distribution(
            [subject.mlst_st for subject in match_subjects], match_total
        ),
        "province": _distribution(
            [str(subject.metadata.get("province") or "") for subject in match_subjects],
            match_total,
        ),
        "sample_source": _distribution(
            [str(subject.metadata.get("sample_source") or "") for subject in match_subjects],
            match_total,
        ),
        "temporal": sorted(
            _distribution(periods, match_total, limit=None),
            key=lambda item: (item["name"] == UNKNOWN_PERIOD, item["name"]),
        ),
        "temporal_unknown": sum(period == UNKNOWN_PERIOD for period in periods),
        "warnings": warnings,
        "guard": (
            "Descriptive screening only. Enrichment q-values control ranking; they do not "
            "establish causation, create Claims, or change evidence levels. Confirm any "
            "candidate on independent data."
        ),
    }
