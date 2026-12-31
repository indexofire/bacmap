"""Deterministic regression helpers for research evidence.

The first slice is multivariable logistic regression (IRLS, no scipy dependency).
Mixed-effects, IPTW, matching and survival models remain future work; they must not be
faked by an LLM.
"""

from __future__ import annotations

import csv
import math
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field


class LogisticResult(BaseModel):
    """Multivariable logistic regression with Wald 95% CIs and p-values."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    n: int
    events: int
    feature_names: list[str]
    coefficients: list[float]
    std_errors: list[float]
    odds_ratios: list[float]
    ci_low: list[float]
    ci_high: list[float]
    p_values: list[float]
    converged: bool
    iterations: int
    warnings: list[str] = Field(default_factory=list)


def _sigmoid(value: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(value, -35.0, 35.0)))


def _normal_two_sided_p(z: float) -> float:
    return math.erfc(abs(z) / math.sqrt(2.0))


def _validate_feature_names(feature_names: list[str], n_columns: int) -> None:
    if len(feature_names) != n_columns:
        raise ValueError("feature_names must match the number of columns")
    if len(set(feature_names)) != len(feature_names):
        raise ValueError("duplicate feature_names: predictor names must be unique")
    if "intercept" in feature_names:
        raise ValueError("feature_names must not include reserved name 'intercept'")


def _validate_logistic_inputs(
    rows: list[list[float]],
    outcomes: list[int],
    feature_names: list[str],
) -> tuple[np.ndarray, np.ndarray, list[str]]:
    if len(rows) != len(outcomes):
        raise ValueError("rows and outcomes must have the same length")
    if not rows:
        raise ValueError("at least one row is required")
    _validate_feature_names(feature_names, len(rows[0]))
    if any(len(row) != len(feature_names) for row in rows):
        raise ValueError("all rows must have the same number of columns as feature_names")
    try:
        y = np.asarray(outcomes, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("outcomes must be 0/1") from exc
    if not np.isin(y, [0.0, 1.0]).all():
        raise ValueError("outcomes must be 0/1")
    n_events = int(np.sum(y))
    if n_events <= 0 or n_events >= len(y):
        raise ValueError("outcomes must contain both 0 and 1")
    try:
        features = np.asarray(rows, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("rows must contain only finite numbers") from exc
    if not np.isfinite(features).all():
        raise ValueError("rows must contain only finite numbers")
    X = np.column_stack([np.ones(len(rows)), features])
    if X.shape[0] <= X.shape[1]:
        raise ValueError("not enough rows for the number of parameters")
    # Evaluate rank after standardizing non-intercept columns so valid
    # multi-scale predictors (e.g. genome size ~5e6 bp alongside mutation rate
    # ~1e-8) are not falsely flagged as rank deficient due to scale disparity.
    if X.shape[1] > 1:
        col_means = np.mean(X[:, 1:], axis=0)
        col_scales = np.std(X[:, 1:], axis=0)
        if np.any(col_scales <= 0.0):
            raise ValueError(
                "design matrix is rank deficient (constant, duplicate, or collinear "
                "predictors); coefficients are not identifiable"
            )
        X_check = X.copy()
        X_check[:, 1:] = (X[:, 1:] - col_means) / col_scales
    else:
        X_check = X
    singular_vals = np.linalg.svd(X_check, compute_uv=False)
    # On standardized columns (norm sqrt(n)), singular-value ratio measures pure
    # collinearity independent of predictor units; 1e-10 catches both exact and
    # float-rounded affine collinearity while allowing strongly correlated predictors.
    rank_tol = float(
        max(1e-10, max(X_check.shape) * np.finfo(float).eps) * singular_vals[0]
    )
    if (
        len(singular_vals) < X_check.shape[1]
        or singular_vals[0] <= 0.0
        or int(np.sum(singular_vals > rank_tol)) < X_check.shape[1]
    ):
        raise ValueError(
            "design matrix is rank deficient (constant, duplicate, or collinear "
            "predictors); coefficients are not identifiable"
        )
    return y, X, ["intercept", *feature_names]


def fit_logistic(
    rows: list[list[float]],
    outcomes: list[int],
    feature_names: list[str],
    *,
    max_iter: int = 50,
    tolerance: float = 1e-8,
) -> LogisticResult:
    """Fit ``logit(y) = b0 + b1*x1 + ...`` with IRLS.

    ``rows`` must not include the intercept; it is prepended automatically.
    A rank-deficient design (constant, duplicate or collinear predictors) or a
    singular information matrix is rejected instead of reporting pseudo-inverse
    Wald estimates as if they were identifiable.
    """
    if isinstance(max_iter, bool) or max_iter < 1:
        raise ValueError("max_iter must be >= 1")
    if isinstance(tolerance, bool) or not math.isfinite(tolerance) or tolerance <= 0:
        raise ValueError("tolerance must be finite and positive")
    y, X, names = _validate_logistic_inputs(rows, outcomes, feature_names)
    p = X.shape[1]
    # Standardize non-intercept columns internally so large-scale predictors
    # (e.g. genome size ~5e6 bp) stay well-conditioned in IRLS and QR/SVD.
    means = np.zeros(p, dtype=float)
    scales = np.ones(p, dtype=float)
    X_z = X.copy()
    if p > 1:
        means[1:] = np.mean(X[:, 1:], axis=0)
        scales[1:] = np.std(X[:, 1:], axis=0)
        if np.any(scales[1:] <= 0.0):
            raise ValueError(
                "design matrix has a constant predictor; coefficients are not identifiable"
            )
        X_z[:, 1:] = (X[:, 1:] - means[1:]) / scales[1:]

    beta_z = np.zeros(p, dtype=float)
    converged = False
    iterations = 0
    for iteration in range(1, max_iter + 1):
        iterations = iteration
        eta = X_z @ beta_z
        mu = np.clip(_sigmoid(eta), 1e-9, 1 - 1e-9)
        weights = np.clip(mu * (1.0 - mu), 1e-10, None)
        z = eta + (y - mu) / weights
        root_w = np.sqrt(weights)
        design = X_z * root_w[:, None]
        target = z * root_w
        candidate, *_ = np.linalg.lstsq(design, target, rcond=None)
        delta = candidate - beta_z
        beta_z = candidate
        if float(np.max(np.abs(delta))) < tolerance:
            converged = True
            break

    eta = X_z @ beta_z
    mu = np.clip(_sigmoid(eta), 1e-9, 1 - 1e-9)
    weights = np.clip(mu * (1.0 - mu), 1e-10, None)
    weighted_x = X_z * np.sqrt(weights)[:, None]
    _u, singular_values, vt = np.linalg.svd(weighted_x, full_matrices=False)
    rank_tol = float(max(weighted_x.shape) * np.finfo(float).eps * singular_values[0])
    if (
        len(singular_values) < p
        or singular_values[0] <= 0.0
        or int(np.sum(singular_values > rank_tol)) < p
    ):
        raise ValueError(
            "information matrix is rank deficient; coefficients are not identifiable"
        )
    cov_z = (vt.T * (1.0 / (singular_values**2))) @ vt

    # Transform back from standardized coordinates to original scale:
    # beta_orig = J @ beta_z, cov_orig = J @ cov_z @ J.T
    jac = np.zeros((p, p), dtype=float)
    jac[0, 0] = 1.0
    for j in range(1, p):
        jac[0, j] = -means[j] / scales[j]
        jac[j, j] = 1.0 / scales[j]
    beta = jac @ beta_z
    covariance = jac @ cov_z @ jac.T
    variances = np.diag(covariance)
    if (
        not np.all(np.isfinite(beta))
        or not np.all(np.isfinite(variances))
        or np.any(variances <= 0.0)
    ):
        raise ValueError(
            "information matrix produced non-positive variance; coefficients are not identifiable"
        )
    std_errors = np.sqrt(variances)
    z_values = np.divide(beta, std_errors, out=np.zeros_like(beta), where=std_errors > 0)
    odds_ratios = np.exp(np.clip(beta, -50.0, 50.0))
    ci_low = np.exp(np.clip(beta - 1.96 * std_errors, -50.0, 50.0))
    ci_high = np.exp(np.clip(beta + 1.96 * std_errors, -50.0, 50.0))
    p_values = np.asarray([_normal_two_sided_p(float(value)) for value in z_values])
    warnings: list[str] = []
    if not converged:
        warnings.append("IRLS did not converge; estimates are unstable")
    events_count = int(np.sum(y))
    if min(events_count, len(rows) - events_count) < 10:
        warnings.append(
            "fewer than 10 events or non-events; logistic estimates may be biased"
        )
    if float(np.max(np.abs(beta))) > 20 or float(np.max(std_errors)) > 10:
        warnings.append("possible separation or sparse data; interpret with caution")
    return LogisticResult(
        n=len(rows),
        events=int(np.sum(y)),
        feature_names=names,
        coefficients=[float(value) for value in beta],
        std_errors=[float(value) for value in std_errors],
        odds_ratios=[float(value) for value in odds_ratios],
        ci_low=[float(value) for value in ci_low],
        ci_high=[float(value) for value in ci_high],
        p_values=[float(value) for value in p_values],
        converged=converged,
        iterations=iterations,
        warnings=warnings,
    )


def load_table(
    path: str | Path, outcome: str, predictors: list[str]
) -> tuple[list[list[float]], list[int], int]:
    """Read a CSV/TSV table, returning rows, 0/1 outcomes and the number of dropped rows."""
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"table not found: {source}")
    delimiter = "\t" if source.suffix.lower() in {".tsv", ".tab"} else ","
    with source.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=delimiter)
        if reader.fieldnames is None:
            raise ValueError("table has no header")
        fieldnames = list(reader.fieldnames)
        if len(fieldnames) != len(set(fieldnames)):
            duplicates = sorted(
                {name for name in fieldnames if fieldnames.count(name) > 1}
            )
            raise ValueError(
                f"duplicate column names in table header: {', '.join(duplicates)}"
            )
        if len(set(predictors)) != len(predictors):
            raise ValueError("duplicate predictor names")
        if outcome in predictors:
            raise ValueError("outcome column must not also be listed as a predictor")
        if "intercept" in predictors:
            raise ValueError("'intercept' is reserved and cannot be a predictor")
        missing = [name for name in [outcome, *predictors] if name not in fieldnames]
        if missing:
            raise ValueError(f"missing column(s): {', '.join(missing)}")
        rows: list[list[float]] = []
        outcomes: list[int] = []
        dropped = 0
        for record in reader:
            try:
                values = [float(record[name]) for name in predictors]
                target_raw = float(record[outcome])
            except (TypeError, ValueError, OverflowError):
                dropped += 1
                continue
            # Reject NaN/inf and non-binary outcomes (e.g. 0.5) instead of
            # silently truncating int(0.5) to 0 or poisoning IRLS with NaN.
            if not all(math.isfinite(value) for value in values):
                dropped += 1
                continue
            if not math.isfinite(target_raw) or target_raw not in {0.0, 1.0}:
                dropped += 1
                continue
            rows.append(values)
            outcomes.append(int(target_raw))
    if not rows:
        raise ValueError("no complete rows after dropping missing/invalid values")
    return rows, outcomes, dropped


def standardized_mean_difference(treated: list[float], control: list[float]) -> float:
    """Absolute standardized mean difference (pooled SD); 0 means balanced."""
    if len(treated) < 2 or len(control) < 2:
        # ddof=1 的方差在 n<2 时除零产出 NaN——显式前置校验而非漏出 NaN
        raise ValueError("both groups need at least two observations")
    a = np.asarray(treated, dtype=float)
    b = np.asarray(control, dtype=float)
    if not (np.isfinite(a).all() and np.isfinite(b).all()):
        raise ValueError("observations must be finite")
    pooled = math.sqrt((float(np.var(a, ddof=1)) + float(np.var(b, ddof=1))) / 2.0)
    if pooled == 0:
        return 0.0 if float(np.mean(a)) == float(np.mean(b)) else float("inf")
    return abs(float(np.mean(a)) - float(np.mean(b))) / pooled


def result_to_dict(result: LogisticResult) -> dict[str, Any]:
    return result.model_dump(mode="json")
