"""P1 确定性统计：AMR 基因存在 × 表型耐药的 2×2 关联。

只读取已有证据（gom.sqlite 的 strain_amr_genes、data/bacmap.sqlite 的 lab_results、
runs.sqlite 的 run 记录），不发起新测序、不调用 LLM。
"""

from __future__ import annotations

import math
import sqlite3
import sys
from pathlib import Path
from statistics import NormalDist
from typing import Any

from bacmap.research.models import ResearchError, StatResult
from bacmap.store import runs

_Z95 = NormalDist().inv_cdf(1 - 0.05 / 2)


def _open_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    conn = sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0
    )
    conn.row_factory = sqlite3.Row
    return conn


def red_qc_strain_ids(
    home: Path | str, strain_ids: list[str] | None = None
) -> set[str]:
    """Return strain/isolate IDs flagged ``qc_status = 'red'`` (case-insensitive) in gom.sqlite."""
    conn = _open_ro(Path(home) / "gom.sqlite")
    if conn is None:
        return set()
    try:
        cols = _table_columns(conn, "strain_genotype_index")
        if "qc_status" not in cols:
            return set()
        has_iso = "isolate_id" in cols
        select_sql = (
            "SELECT strain_id, isolate_id FROM strain_genotype_index"
            if has_iso
            else "SELECT strain_id FROM strain_genotype_index"
        )
        rows = conn.execute(
            select_sql + " WHERE LOWER(TRIM(COALESCE(qc_status, ''))) = 'red'"
        ).fetchall()
    except sqlite3.Error:
        return set()
    finally:
        conn.close()
    wanted = (
        {str(item).strip() for item in strain_ids if str(item).strip()}
        if strain_ids is not None
        else set()
    )
    out: set[str] = set()
    for row in rows:
        sid = str(row["strain_id"] or "").strip()
        iso = str(row["isolate_id"] or "").strip() if has_iso else ""
        if not wanted:
            if sid:
                out.add(sid)
            if iso:
                out.add(iso)
        else:
            if sid and sid in wanted:
                out.add(sid)
            if iso and iso in wanted:
                out.add(iso)
    return out


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _run_strains(home: Path, run_id: str) -> list[str]:
    run = runs.read_run(run_id, home / "runs.sqlite")
    if run is None:
        raise ResearchError("not_found", f"no such run: {run_id}")
    return list(run.strain_ids)


def _gene_present(
    home: Path, strain_ids: list[str], gene: str, diagnostics: list[str]
) -> dict[str, bool]:
    conn = _open_ro(home / "gom.sqlite")
    if conn is None:
        diagnostics.append("gom.sqlite missing; gene presence treated as unknown")
        return {}
    try:
        cols = _table_columns(conn, "strain_amr_genes")
        if not cols:
            diagnostics.append("strain_amr_genes table missing; gene presence treated as unknown")
            return {}
        rows = conn.execute(
            "SELECT DISTINCT strain_id FROM strain_amr_genes WHERE lower(gene_name) = lower(?)",
            (gene,),
        ).fetchall()
        present = {str(r["strain_id"]) for r in rows}
        return {sid: sid in present for sid in strain_ids}
    finally:
        conn.close()


def _lab_result_status(interpretation: object, result: object) -> tuple[bool | None, str]:
    interp = str(interpretation or "").strip().lower()
    if interp in {"r", "resistant", "耐药"}:
        return True, ""
    if interp in {"s", "susceptible", "敏感"}:
        return False, ""
    if interp in {"i", "intermediate", "中介"}:
        return None, "intermediate phenotype skipped"
    return None, f"no usable interpretation (result={result!r})"


def load_lab_phenotypes(
    home: Path,
    test_name: str,
    identifier_groups: list[list[str]],
) -> tuple[list[bool | None], list[str]]:
    """Shared lab-result loader for stats.py and generic.py.

    Precedence rule: rows are ordered deterministically newest-first
    (``created_at DESC, rowid DESC``).  The first row matching any identifier
    of a subject group resolves that group; if its interpretation is
    intermediate/unknown the group resolves to ``None`` (unknown) and never
    falls back to an older row.  A missing database/table resolves every group
    to unknown with a diagnostic.
    """
    conn = _open_ro(home / "data" / "bacmap.sqlite")
    if conn is None:
        return (
            [None for _ in identifier_groups],
            ["data/bacmap.sqlite missing; phenotype treated as unknown"],
        )
    try:
        cols = _table_columns(conn, "lab_results")
        if not cols:
            return (
                [None for _ in identifier_groups],
                ["lab_results table missing; phenotype treated as unknown"],
            )
        subject_expr = "subject_id" if "subject_id" in cols else "'' AS subject_id"
        rows = conn.execute(
            f"SELECT strain_id, {subject_expr}, interpretation, result"  # noqa: S608
            " FROM lab_results WHERE lower(test_name) = lower(?)"
            " ORDER BY created_at DESC, rowid DESC",
            (test_name,),
        ).fetchall()
    finally:
        conn.close()
    id_to_groups: dict[str, list[int]] = {}
    for index, identifiers in enumerate(identifier_groups):
        for ident in identifiers:
            if ident:
                id_to_groups.setdefault(ident, []).append(index)
    statuses: list[bool | None] = [None for _ in identifier_groups]
    resolved = [False for _ in identifier_groups]
    diagnostics: list[str] = []
    for row in rows:
        hits: set[int] = set()
        for key in ("strain_id", "subject_id"):
            ident = str(row[key] or "")
            if ident:
                hits.update(id_to_groups.get(ident, ()))
        if not hits:
            continue
        status, reason = _lab_result_status(row["interpretation"], row["result"])
        for index in hits:
            if resolved[index]:
                continue
            resolved[index] = True
            statuses[index] = status
            if status is None and reason:
                label = next(
                    (ident for ident in identifier_groups[index] if ident),
                    str(row["strain_id"] or ""),
                )
                diagnostics.append(f"{label}: {reason}")
    return statuses, diagnostics


def _phenotypes(
    home: Path, strain_ids: list[str], test_name: str, diagnostics: list[str]
) -> dict[str, bool]:
    statuses, messages = load_lab_phenotypes(
        home, test_name, [[strain_id] for strain_id in strain_ids]
    )
    diagnostics.extend(messages)
    return {
        strain_id: status
        for strain_id, status in zip(strain_ids, statuses, strict=True)
        if status is not None
    }


def _is_degenerate_margin(a: int, b: int, c: int, d: int) -> bool:
    """True when an exposure row or outcome column is empty (OR unidentifiable)."""
    return a + b == 0 or c + d == 0 or a + c == 0 or b + d == 0


def _validate_non_negative_counts(
    a: int, b: int, c: int, d: int, *, label: str = "2x2 counts"
) -> None:
    for value in (a, b, c, d):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{label} must be non-negative integers")


def _stirling_rem(z: float) -> float:
    """Asymptotic Stirling remainder r(z) = lgamma(z+1) - (z*log(z) - z + 0.5*log(2*pi*z))."""
    inv = 1.0 / z
    inv2 = inv * inv
    return inv * (
        1.0 / 12.0
        - inv2
        * (
            1.0 / 360.0
            - inv2 * (1.0 / 1260.0 - inv2 * (1.0 / 1680.0 - inv2 / 1188.0))
        )
    )


def _log_comb(n: int, k: int) -> float:
    if k < 0 or k > n:
        return -math.inf
    k = min(k, n - k)
    if k == 0:
        return 0.0
    # Exact integer binomial for modest sizes; Stirling's cancellation-free form
    # avoids O(n log n * eps) cancellation in lgamma(n+1) - lgamma(n-k+1) and
    # removes the old k=50/51 discontinuity.
    if k <= 20 or n <= 1000:
        return math.log(math.comb(n, k))
    m = n - k
    return (
        k * math.log(n / k)
        - m * math.log1p(-k / n)
        - 0.5 * math.log(2.0 * math.pi * k * (m / n))
        + _stirling_rem(float(n))
        - _stirling_rem(float(k))
        - _stirling_rem(float(m))
    )


def _hypergeom_logpmf(x: int, row1: int, col1: int, n: int) -> float:
    return (
        _log_comb(row1, x)
        + _log_comb(n - row1, col1 - x)
        - _log_comb(n, col1)
    )


def _hypergeom_mode_info(
    row1: int, col1: int, n: int, lo: int, hi: int
) -> tuple[int, bool]:
    """Return ``(upper_mode, tied_lower)`` via the exact integer hypergeometric identity.

    ``P(x) >= P(x-1)`` iff ``(row1 + 1) * (col1 + 1) >= x * (n + 2)``, with exact
    equality iff ``(n + 2)`` divides ``(row1 + 1) * (col1 + 1)``.
    """
    num = (row1 + 1) * (col1 + 1)
    den = n + 2
    q, rem = divmod(num, den)
    mode = min(max(q, lo), hi)
    tied_lower = rem == 0 and q == mode and mode > lo
    return mode, tied_lower


def _hypergeom_mode(row1: int, col1: int, n: int, lo: int, hi: int) -> int:
    mode, _ = _hypergeom_mode_info(row1, col1, n, lo, hi)
    return mode


def _fisher_le_observed(
    x: int,
    a: int,
    row1: int,
    col1: int,
    n: int,
    log_obs: float,
    tol: float,
) -> bool:
    diff = _hypergeom_logpmf(x, row1, col1, n) - log_obs
    if diff < -tol:
        return True
    if diff > tol:
        return False
    if min(row1, col1, n - row1, n - col1) <= 10_000:
        return math.comb(row1, x) * math.comb(n - row1, col1 - x) <= math.comb(
            row1, a
        ) * math.comb(n - row1, col1 - a)
    return diff <= tol


def _fisher_left_end(
    row1: int, col1: int, n: int, lo: int, mode: int, a: int, log_obs: float, tol: float
) -> int:
    if not _fisher_le_observed(lo, a, row1, col1, n, log_obs, tol):
        return lo - 1
    left, right = lo, mode
    while left < right:
        mid = (left + right) // 2
        if not _fisher_le_observed(mid, a, row1, col1, n, log_obs, tol):
            right = mid
        else:
            left = mid + 1
    return left - 1


def _fisher_right_start(
    row1: int, col1: int, n: int, hi: int, mode: int, a: int, log_obs: float, tol: float
) -> int:
    if not _fisher_le_observed(hi, a, row1, col1, n, log_obs, tol):
        return hi + 1
    left, right = mode, hi
    while left < right:
        mid = (left + right) // 2
        if _fisher_le_observed(mid, a, row1, col1, n, log_obs, tol):
            right = mid
        else:
            left = mid + 1
    return left


def _fisher_left_relative(
    row1: int, col1: int, n: int, lo: int, left_end: int, log_obs: float
) -> float:
    if left_end < lo:
        return 0.0
    log_weight = _hypergeom_logpmf(left_end, row1, col1, n) - log_obs
    total = 0.0
    for x in range(left_end, lo, -1):
        # Hypergeometric PMF decreases strictly away from the mode; once
        # log_weight underflows below double precision, all remaining terms do too.
        if log_weight <= -745.0:
            return total
        total += math.exp(log_weight)
        # P(x-1) / P(x)
        log_weight += (
            math.log(x)
            + math.log(n - row1 - col1 + x)
            - math.log(row1 - x + 1)
            - math.log(col1 - x + 1)
        )
    if log_weight > -745.0:
        total += math.exp(log_weight)
    return total


def _fisher_right_relative(
    row1: int, col1: int, n: int, hi: int, right_start: int, log_obs: float
) -> float:
    if right_start > hi:
        return 0.0
    log_weight = _hypergeom_logpmf(right_start, row1, col1, n) - log_obs
    total = 0.0
    for x in range(right_start, hi):
        # Hypergeometric PMF decreases strictly away from the mode; once
        # log_weight underflows below double precision, all remaining terms do too.
        if log_weight <= -745.0:
            return total
        total += math.exp(log_weight)
        # P(x+1) / P(x)
        log_weight += (
            math.log(row1 - x)
            + math.log(col1 - x)
            - math.log(x + 1)
            - math.log(n - row1 - col1 + x + 1)
        )
    if log_weight > -745.0:
        total += math.exp(log_weight)
    return total


def _fisher_two_sided(a: int, b: int, c: int, d: int) -> float | None:
    """Two-sided Fisher exact p-value in log space (no large-n switch).

    The definition is the standard "sum of all tables no more likely than the
    observed table" (probability <= observed probability).  Evaluating the
    hypergeometric pmf with log-gamma/log-comb and summing relative tail weights
    keeps both extreme and large tables accurate without the old normal
    approximation discontinuity at n=2000.
    """
    n = a + b + c + d
    if n == 0:
        return None
    row1 = a + b
    col1 = a + c
    if row1 == 0 or row1 == n or col1 == 0 or col1 == n:
        return 1.0
    lo = max(0, col1 - (n - row1))
    hi = min(row1, col1)
    mode, tied_lower = _hypergeom_mode_info(row1, col1, n, lo, hi)
    if a == mode or (tied_lower and a == mode - 1):
        # The observed table is (tied for) the exact mode: every possible
        # table qualifies, so the two-sided p-value is exactly 1.
        return 1.0
    log_obs = _hypergeom_logpmf(a, row1, col1, n)
    # Relative tolerance scaled to log_obs ULP magnitude for opposite-tail boundary.
    tol = max(1e-12, 32.0 * sys.float_info.epsilon * max(1.0, abs(log_obs)))
    if a < mode:
        left_end = a
        right_start = _fisher_right_start(row1, col1, n, hi, mode, a, log_obs, tol)
    else:
        left_end = _fisher_left_end(row1, col1, n, lo, mode, a, log_obs, tol)
        right_start = a
    relative_total = _fisher_left_relative(row1, col1, n, lo, left_end, log_obs)
    relative_total += _fisher_right_relative(row1, col1, n, hi, right_start, log_obs)
    if relative_total <= 0.0:
        # All qualifying terms underflowed relative to the observed probability.
        if log_obs < -745.0:
            return 0.0
        return math.exp(log_obs)
    log_total = log_obs + math.log(relative_total)
    if log_total >= 0.0:
        return 1.0
    if log_total < -745.0:
        return 0.0
    return min(1.0, math.exp(log_total))


def two_by_two_estimate(
    a: int, b: int, c: int, d: int, *, z: float = _Z95
) -> dict[str, Any]:
    """Unified 2x2 odds ratio + Woolf CI with conditional Haldane-Anscombe.

    Degenerate margins (empty row/column) return ``None`` estimates; the 0.5
    correction is applied only when a non-degenerate table has a zero cell, and
    only to OR/CI estimation (the caller's hypothesis test stays on raw counts).
    """
    _validate_non_negative_counts(a, b, c, d, label="2x2 counts")
    if (
        isinstance(z, bool)
        or not isinstance(z, (int, float))
        or not math.isfinite(z)
        or z <= 0
    ):
        raise ValueError(f"z must be finite and positive, got {z!r}")
    if _is_degenerate_margin(a, b, c, d):
        return {
            "odds_ratio": None,
            "ci_low": None,
            "ci_high": None,
            "ln_or_variance": None,
            "correction_applied": False,
            "degenerate": True,
        }
    correction = 0 in (a, b, c, d)
    if correction:
        aa, bb, cc, dd = a + 0.5, b + 0.5, c + 0.5, d + 0.5
    else:
        aa, bb, cc, dd = float(a), float(b), float(c), float(d)
    odds_ratio = (aa * dd) / (bb * cc) if bb * cc else None
    ci_low = ci_high = None
    variance = 1 / aa + 1 / bb + 1 / cc + 1 / dd
    if odds_ratio is not None and odds_ratio > 0 and variance > 0:
        se = math.sqrt(variance)
        log_or = math.log(odds_ratio)
        ci_low = math.exp(log_or - z * se)
        ci_high = math.exp(log_or + z * se)
    return {
        "odds_ratio": odds_ratio,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "ln_or_variance": variance,
        "correction_applied": correction,
        "degenerate": False,
    }


def analyze_amr_association(
    home: Path | str, run_id: str, gene: str, test_name: str
) -> StatResult:
    home = Path(home)
    diagnostics: list[str] = []
    strain_ids = _run_strains(home, run_id)
    red_ids = red_qc_strain_ids(home, strain_ids)
    if red_ids:
        excluded_red = sorted({s for s in strain_ids if s in red_ids})
        if excluded_red:
            strain_ids = [s for s in strain_ids if s not in red_ids]
            diagnostics.append(
                f"excluded {len(excluded_red)} CheckM2 red-QC strain(s): "
                + ", ".join(excluded_red)
            )
    genes = _gene_present(home, strain_ids, gene, diagnostics)
    phenos = _phenotypes(home, strain_ids, test_name, diagnostics)

    usable = [s for s in strain_ids if s in genes and s in phenos]
    a = sum(1 for s in usable if genes[s] and phenos[s])
    b = sum(1 for s in usable if genes[s] and not phenos[s])
    c = sum(1 for s in usable if not genes[s] and phenos[s])
    d = sum(1 for s in usable if not genes[s] and not phenos[s])
    if not usable:
        diagnostics.append("no strain has both gene presence and usable phenotype")
    return associate_counts(a, b, c, d, diagnostics=diagnostics)


def benjamini_hochberg(p_values: list[float | None]) -> list[float | None]:
    """Benjamini–Hochberg FDR adjustment, preserving order and missing values.

    ``None`` entries (e.g. an untestable stratum) are left as ``None`` and do not
    count towards the number of hypotheses. Values outside ``[0, 1]`` are rejected.
    """
    for value in p_values:
        if value is None:
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0.0 <= value <= 1.0
        ):
            raise ValueError(f"p-value out of range: {value}")
    indexed = [(i, p) for i, p in enumerate(p_values) if p is not None]
    m = len(indexed)
    if m == 0:
        return [None for _ in p_values]
    indexed.sort(key=lambda item: item[1])
    adjusted: list[float | None] = [None for _ in p_values]
    running = 1.0
    for rank in range(m, 0, -1):
        i, p_value = indexed[rank - 1]
        if p_value is None:  # filtered above; keeps the type checker honest
            continue
        running = min(running, p_value * m / rank)
        adjusted[i] = min(1.0, running)
    return adjusted


def mantel_haenszel(strata: list[tuple[int, int, int, int]]) -> dict:
    """Pooled Mantel–Haenszel odds ratio with Greenland–Robins 95% CI.

    Each stratum is ``(a, b, c, d)`` = gene+/resistant, gene+/susceptible,
    gene-/resistant, gene-/susceptible. Degenerate strata (empty row or column)
    carry no information and are skipped with a diagnostic. Non-degenerate
    strata with a zero cell receive the Haldane–Anscombe 0.5 correction for the
    OR/CI estimate only; the MH chi-square test and hypergeometric variance use
    the original observed counts.
    """
    diagnostics: list[str] = []
    corrected_strata: list[tuple[float, float, float, float]] = []
    raw_strata: list[tuple[int, int, int, int]] = []
    observed_n = 0
    for a, b, c, d in strata:
        _validate_non_negative_counts(a, b, c, d, label="stratum counts")
        n = a + b + c + d
        if n == 0:
            diagnostics.append("empty stratum skipped")
            continue
        if _is_degenerate_margin(a, b, c, d):
            diagnostics.append("degenerate stratum (empty row/column) skipped")
            continue
        observed_n += n
        raw_strata.append((a, b, c, d))
        if 0 in (a, b, c, d):
            diagnostics.append("zero cell in stratum: 0.5 correction applied to OR/CI")
            corrected_strata.append((a + 0.5, b + 0.5, c + 0.5, d + 0.5))
        else:
            corrected_strata.append((float(a), float(b), float(c), float(d)))
    if not corrected_strata:
        return {
            "odds_ratio": None,
            "ci_low": None,
            "ci_high": None,
            "p_value": None,
            "n_strata": 0,
            "n": 0,
            "diagnostics": [*diagnostics, "no usable strata"],
        }

    rs: list[float] = []
    ss: list[float] = []
    for aa, bb, cc, dd in corrected_strata:
        n_stratum = aa + bb + cc + dd
        rs.append(aa * dd / n_stratum)
        ss.append(bb * cc / n_stratum)
    sum_r = sum(rs)
    sum_s = sum(ss)
    odds_ratio = sum_r / sum_s if sum_s else None
    ci_low = ci_high = None
    if odds_ratio is not None and odds_ratio > 0 and sum_r > 0 and sum_s > 0:
        # Greenland–Robins variance of ln(OR_MH):
        #   A/(2 R^2) + B/(2 R S) + C/(2 S^2), with B summed unhalved.
        term_a = term_b = term_c = 0.0
        for aa, bb, cc, dd in corrected_strata:
            n_stratum = aa + bb + cc + dd
            n2 = n_stratum * n_stratum
            term_a += (aa + dd) * aa * dd / n2
            term_b += ((aa + dd) * bb * cc + (bb + cc) * aa * dd) / n2
            term_c += (bb + cc) * bb * cc / n2
        var = (
            term_a / (2 * sum_r * sum_r)
            + term_b / (2 * sum_r * sum_s)
            + term_c / (2 * sum_s * sum_s)
        )
        if var > 0:
            se = math.sqrt(var)
            log_or = math.log(odds_ratio)
            ci_low = math.exp(log_or - _Z95 * se)
            ci_high = math.exp(log_or + _Z95 * se)

    # MH chi-square test statistic on the original (uncorrected) counts.
    observed = 0.0
    expected = 0.0
    hypergeometric_var = 0.0
    for a, b, c, d in raw_strata:
        n = a + b + c + d
        observed += a
        expected += (a + b) * (a + c) / n
        if n > 1:
            hypergeometric_var += (
                (a + b) * (c + d) * (a + c) * (b + d) / (n * n * (n - 1))
            )
    p_value = None
    if hypergeometric_var > 0:
        chi2 = (observed - expected) ** 2 / hypergeometric_var
        p_value = math.erfc(math.sqrt(chi2 / 2))
    return {
        "odds_ratio": odds_ratio,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "p_value": p_value,
        "n_strata": len(corrected_strata),
        "n": int(observed_n),
        "diagnostics": diagnostics,
    }


def e_value_odds_ratio(odds_ratio: float | None) -> float | None:
    """VanderWeele–Ding E-value for an odds ratio (rare-outcome RR approximation).

    ``RR ≈ sqrt(OR)``; for OR < 1 the E-value uses ``1/OR``. The result is the
    minimum strength of association an unmeasured confounder would need with both
    exposure and outcome to explain away the observed association.
    """
    if (
        odds_ratio is None
        or isinstance(odds_ratio, bool)
        or not isinstance(odds_ratio, (int, float))
        or not math.isfinite(odds_ratio)
        or odds_ratio <= 0
    ):
        return None
    rr = math.sqrt(odds_ratio) if odds_ratio >= 1 else math.sqrt(1 / odds_ratio)
    if rr < 1:
        return None
    return rr + math.sqrt(rr * (rr - 1))


def sensitivity_summary(
    table: tuple[int, int, int, int],
    strata: list[tuple[str, int, int, int, int]] | None = None,
) -> dict:
    """Crude vs stratified sensitivity for a 2×2 association.

    ``strata`` entries are ``(label, a, b, c, d)``. Returns the crude estimate,
    Mantel–Haenszel pooled estimate (if strata exist), leave-one-stratum-out
    range, and the E-value for the crude OR.
    """
    crude = associate_counts(*table)
    out: dict = {
        "crude": {
            "odds_ratio": crude.odds_ratio,
            "ci_low": crude.ci_low,
            "ci_high": crude.ci_high,
            "p_value": crude.p_value,
            "n": crude.n,
        },
        "e_value_crude": e_value_odds_ratio(crude.odds_ratio),
    }
    labels = [s[0] for s in (strata or [])]
    counts = [(s[1], s[2], s[3], s[4]) for s in (strata or [])]
    if not counts:
        out["adjusted"] = None
        out["leave_one_out"] = None
        return out
    mh = mantel_haenszel(counts)
    out["adjusted"] = {
        "method": "Mantel-Haenszel",
        "odds_ratio": mh["odds_ratio"],
        "ci_low": mh["ci_low"],
        "ci_high": mh["ci_high"],
        "p_value": mh["p_value"],
        "n_strata": mh["n_strata"],
        "n": mh["n"],
        "diagnostics": mh["diagnostics"],
        "e_value": e_value_odds_ratio(mh["odds_ratio"]),
    }
    if len(counts) >= 2:
        lo = hi = None
        lo_label = hi_label = ""
        for i, label in enumerate(labels):
            reduced = counts[:i] + counts[i + 1 :]
            value = mantel_haenszel(reduced)["odds_ratio"]
            if value is None:
                continue
            if lo is None or value < lo:
                lo, lo_label = value, label
            if hi is None or value > hi:
                hi, hi_label = value, label
        out["leave_one_out"] = {
            "min_odds_ratio": lo,
            "min_dropped": lo_label,
            "max_odds_ratio": hi,
            "max_dropped": hi_label,
        }
    else:
        out["leave_one_out"] = None
    return out


def associate_counts(
    a: int, b: int, c: int, d: int, diagnostics: list[str] | None = None
) -> StatResult:
    """纯 2×2 → OR/95% CI/Fisher p（供服务和科学基准复用）。"""
    _validate_non_negative_counts(a, b, c, d, label="2x2 counts")
    diagnostics = list(diagnostics or [])
    table = {
        "gene_pos_resistant": a,
        "gene_pos_susceptible": b,
        "gene_neg_resistant": c,
        "gene_neg_susceptible": d,
    }
    n = a + b + c + d
    if n == 0:
        return StatResult(session_id="", table=table, n=0, diagnostics=diagnostics)
    if _is_degenerate_margin(a, b, c, d):
        diagnostics.append(
            "degenerate 2x2 table (empty exposure or outcome margin): "
            "odds ratio/CI not estimable; Fisher p=1"
        )
        p_degenerate = _fisher_two_sided(a, b, c, d)
        return StatResult(
            session_id="",
            table=table,
            odds_ratio=None,
            ci_low=None,
            ci_high=None,
            p_value=p_degenerate,
            n=n,
            diagnostics=diagnostics,
        )
    estimate = two_by_two_estimate(a, b, c, d)
    if estimate["correction_applied"]:
        diagnostics.append("zero cell(s): Haldane-Anscombe 0.5 correction applied to OR/CI")
    p_value = _fisher_two_sided(a, b, c, d)
    if p_value is None:
        diagnostics.append("Fisher exact test unavailable")
    return StatResult(
        session_id="",
        table=table,
        odds_ratio=estimate["odds_ratio"],
        ci_low=estimate["ci_low"],
        ci_high=estimate["ci_high"],
        p_value=p_value,
        n=n,
        diagnostics=diagnostics,
    )
