"""Regression tests for the quantitative research core audit fixes (phase 1)."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from statistics import NormalDist
from typing import Any

import pytest

from bacmap.research import advstats
from bacmap.research.benchmarks import _count_rows, run_bvbrc_amr_benchmark, verify_benchmark_dir
from bacmap.research.config import (
    EnvBuildConfig,
    parse_research_config,
    validate_build_params,
    validate_image_base,
    validate_package_spec,
)
from bacmap.research.discovery import ExploreBudget, explore_candidates, score_candidate
from bacmap.research.numeric_audit import audit_numbers, numeric_tokens
from bacmap.research.power import external_validation
from bacmap.research.regression import fit_logistic, load_table
from bacmap.research.render import verdict_zh
from bacmap.research.stats import (
    _fisher_two_sided,
    associate_counts,
    benjamini_hochberg,
    mantel_haenszel,
)

_Z95 = NormalDist().inv_cdf(0.975)


def _fisher_reference(a: int, b: int, c: int, d: int) -> float:
    n = a + b + c + d
    row1 = a + b
    col1 = a + c
    if row1 in (0, n) or col1 in (0, n):
        return 1.0
    denom = math.comb(n, col1)
    observed = math.comb(row1, a) * math.comb(n - row1, col1 - a) / denom
    lo = max(0, col1 - (n - row1))
    hi = min(row1, col1)
    total = 0.0
    for x in range(lo, hi + 1):
        prob = math.comb(row1, x) * math.comb(n - row1, col1 - x) / denom
        if prob <= observed * (1 + 1e-12):
            total += prob
    return min(1.0, total)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# P1: Fisher exact large-table continuity and extreme margins
# ---------------------------------------------------------------------------


def test_fisher_large_table_continuity_and_exact_reference() -> None:
    p2000 = associate_counts(5, 5, 5, 1985).p_value
    p2001 = associate_counts(5, 5, 5, 1986).p_value
    assert p2000 is not None and p2001 is not None
    assert p2000 == pytest.approx(_fisher_reference(5, 5, 5, 1985), rel=1e-9)
    assert p2001 == pytest.approx(_fisher_reference(5, 5, 5, 1986), rel=1e-9)
    # No discontinuity jump at n=2000 vs n=2001.
    assert p2001 == pytest.approx(p2000, rel=0.01)
    assert 0.0 < p2001 < 1.0


def test_fisher_extreme_imbalanced_and_underflow_reference() -> None:
    p_imbalanced = associate_counts(5, 5, 5, 1986).p_value
    assert p_imbalanced == pytest.approx(2.362532736883279e-10, rel=1e-9)
    p_null = associate_counts(0, 10, 5, 1986).p_value
    assert p_null is not None and p_null == pytest.approx(1.0, rel=1e-12)
    # Extreme table: tiny but representable nonzero p (no normal-approx underflow).
    p_tiny = associate_counts(100, 0, 0, 1901).p_value
    assert p_tiny is not None and p_tiny > 0.0
    assert p_tiny == pytest.approx(1.0 / math.comb(2001, 100), rel=1e-9)
    # Degenerate margins still have Fisher p=1.
    assert _fisher_two_sided(3000, 0, 1500, 0) == 1.0


def test_fisher_is_symmetric_and_bounded() -> None:
    p1 = _fisher_two_sided(6, 1, 2, 7)
    p2 = _fisher_two_sided(6, 2, 1, 7)  # transpose b <-> c
    assert p1 is not None and p2 is not None
    assert p1 == pytest.approx(p2, rel=1e-12)
    for table in ((6, 1, 2, 7), (5, 5, 5, 1986), (0, 10, 5, 1986), (20, 2, 2, 20)):
        stat = associate_counts(*table)
        assert stat.p_value is not None
        assert 0.0 <= stat.p_value <= 1.0
    with pytest.raises(ValueError, match="non-negative"):
        associate_counts(-1, 1, 1, 1)


# ---------------------------------------------------------------------------
# P1: Mantel-Haenszel Greenland-Robins variance and raw-count test
# ---------------------------------------------------------------------------


def test_mantel_haenszel_single_stratum_equals_woolf() -> None:
    out = mantel_haenszel([(10, 2, 3, 15)])
    assert out["odds_ratio"] == pytest.approx(25.0)
    var = 1 / 10 + 1 / 2 + 1 / 3 + 1 / 15
    assert var == pytest.approx(1.0)
    log_or = math.log(25.0)
    assert out["ci_low"] == pytest.approx(math.exp(log_or - _Z95 * math.sqrt(var)))
    assert out["ci_high"] == pytest.approx(math.exp(log_or + _Z95 * math.sqrt(var)))
    n = 30
    expected = (10 + 2) * (10 + 3) / n
    hyper_var = (12 * 18 * 13 * 17) / (n * n * (n - 1))
    chi2 = (10 - expected) ** 2 / hyper_var
    p_ref = math.erfc(math.sqrt(chi2 / 2))
    assert out["p_value"] == pytest.approx(p_ref, rel=1e-12)
    assert out["n"] == 30 and out["n_strata"] == 1


def test_mantel_haenszel_two_strata_reference_ci() -> None:
    out = mantel_haenszel([(10, 2, 3, 15), (4, 5, 6, 7)])
    assert out["odds_ratio"] == pytest.approx(4.011627906976744, rel=1e-12)
    assert out["ci_low"] == pytest.approx(1.3113492513, rel=1e-6)
    assert out["ci_high"] == pytest.approx(12.2722138651, rel=1e-6)
    assert out["ci_low"] < out["odds_ratio"] < out["ci_high"]
    assert out["p_value"] is not None and 0.0 < out["p_value"] < 0.05


def test_mantel_haenszel_zero_cell_correction_only_affects_or_ci() -> None:
    table = (0, 5, 5, 10)
    out = mantel_haenszel([table])
    assert out["odds_ratio"] == pytest.approx((0.5 * 10.5) / (5.5 * 5.5))
    assert any("0.5 correction" in d for d in out["diagnostics"])
    assert out["n"] == 20
    n = 20
    observed = 0.0
    expected = (0 + 5) * (0 + 5) / n
    hyper_var = (5 * 15 * 5 * 15) / (n * n * (n - 1))
    chi2 = (observed - expected) ** 2 / hyper_var
    p_ref = math.erfc(math.sqrt(chi2 / 2))
    assert out["p_value"] == pytest.approx(p_ref, rel=1e-12)


def test_mantel_haenszel_skips_degenerate_and_empty_strata() -> None:
    out = mantel_haenszel([(0, 0, 5, 5), (0, 0, 0, 0), (10, 2, 3, 15)])
    assert out["n_strata"] == 1
    assert out["odds_ratio"] == pytest.approx(25.0)
    assert out["n"] == 30
    assert any("degenerate" in d for d in out["diagnostics"])
    assert any("empty stratum" in d for d in out["diagnostics"])
    only_degenerate = mantel_haenszel([(0, 0, 5, 5)])
    assert only_degenerate["odds_ratio"] is None
    assert only_degenerate["p_value"] is None
    assert only_degenerate["ci_low"] is None and only_degenerate["ci_high"] is None
    assert only_degenerate["n_strata"] == 0


# ---------------------------------------------------------------------------
# P1/P2: External validation conditional correction and degenerate rejection
# ---------------------------------------------------------------------------


def test_external_validation_matches_stat_result_without_correction() -> None:
    derivation = associate_counts(20, 2, 2, 20)
    validation = associate_counts(2, 6, 6, 2)
    out = external_validation(derivation, validation)
    assert out["diagnostics"] == []
    deriv, valid = out["cohorts"]
    assert deriv["corrected"] is False and valid["corrected"] is False
    assert deriv["odds_ratio"] == derivation.odds_ratio
    assert deriv["ci_low"] == derivation.ci_low
    assert deriv["ci_high"] == derivation.ci_high
    assert valid["odds_ratio"] == validation.odds_ratio
    assert valid["ci_low"] == validation.ci_low
    assert valid["ci_high"] == validation.ci_high

    var1 = 1 / 20 + 1 / 2 + 1 / 2 + 1 / 20
    var2 = 1 / 2 + 1 / 6 + 1 / 6 + 1 / 2
    ln1, ln2 = math.log(100.0), math.log(1 / 9)
    w1, w2 = 1 / var1, 1 / var2
    pooled = (w1 * ln1 + w2 * ln2) / (w1 + w2)
    q_ref = w1 * (ln1 - pooled) ** 2 + w2 * (ln2 - pooled) ** 2
    p_ref = math.erfc(math.sqrt(q_ref / 2))
    assert out["pooled_odds_ratio"] == pytest.approx(math.exp(pooled))
    assert out["q_statistic"] == pytest.approx(q_ref, rel=1e-12)
    assert out["p_value"] == pytest.approx(p_ref, rel=1e-12)
    assert out["consistent"] is False


def test_external_validation_zero_cell_conditional_correction() -> None:
    zero = associate_counts(0, 5, 5, 10)
    other = associate_counts(20, 2, 2, 20)
    out = external_validation(zero, other)
    zero_cohort, other_cohort = out["cohorts"]
    assert zero_cohort["corrected"] is True
    assert other_cohort["corrected"] is False
    assert zero_cohort["odds_ratio"] == zero.odds_ratio
    assert zero_cohort["ci_low"] == zero.ci_low
    assert zero_cohort["ci_high"] == zero.ci_high
    assert any("Haldane" in d for d in out["diagnostics"])


def test_external_validation_rejects_degenerate_tables() -> None:
    valid = associate_counts(20, 2, 2, 20)
    for table in ((0, 0, 5, 5), (5, 5, 0, 0), (0, 5, 0, 10), (5, 0, 10, 0)):
        degenerate = associate_counts(*table)
        with pytest.raises(ValueError, match=r"empty row/column|not estimable"):
            external_validation(degenerate, valid)
        with pytest.raises(ValueError, match=r"empty row/column|not estimable"):
            external_validation(valid, degenerate)
    with pytest.raises(ValueError, match="alpha"):
        external_validation(valid, valid, alpha=0.8)


# ---------------------------------------------------------------------------
# P1: advstats failure-path result contract and provenance helper
# ---------------------------------------------------------------------------


def test_advstats_parse_result_text_and_summarize_run_failure() -> None:
    payload, error = advstats.parse_result_text(
        json.dumps(
            {"method": "mixed_logistic", "ok": False, "error": "Model failed to converge"}
        )
    )
    assert error == "" and payload is not None
    summary = advstats.summarize_run(
        payload, returncode=1, stderr="iteration limit reached\n"
    )
    assert summary["ok"] is False
    assert summary["error"] == "Model failed to converge"
    assert summary["returncode"] == 1

    missing, missing_error = advstats.parse_result_text("")
    assert missing is None and "empty" in missing_error
    invalid, invalid_error = advstats.parse_result_text("{not json")
    assert invalid is None and "not valid JSON" in invalid_error
    no_object, no_object_error = advstats.parse_result_text("[1, 2]")
    assert no_object is None and "JSON object" in no_object_error

    missing_summary = advstats.summarize_run(
        None,
        method="cox",
        returncode=1,
        stderr="boom",
        result_error="result.json missing",
    )
    assert missing_summary["ok"] is False
    assert "1" in missing_summary["error"] and "boom" in missing_summary["error"]
    assert missing_summary["method"] == "cox"

    malformed_ok = advstats.summarize({"method": "cox", "ok": "true"})
    assert malformed_ok["ok"] is False
    assert malformed_ok["error"] == "container run failed"


def test_advstats_prepare_result_saves_artifacts_and_hashes_on_failure(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload_text = json.dumps(
        {"method": "mixed_logistic", "ok": False, "error": "convergence failure"}
    )
    (workspace / "result.json").write_text(payload_text, encoding="utf-8")
    out_dir = tmp_path / "out"
    script = "# deterministic script\n"
    params = {"method": "mixed_logistic", "data_path": "/input/data.csv"}
    stderr = "warning line\n"
    summary = advstats.prepare_result(
        workspace=workspace,
        out_dir=out_dir,
        task_id="task-1",
        params=params,
        script=script,
        image="docker://bacmap-stats:r45",
        method="mixed_logistic",
        returncode=1,
        stderr=stderr,
    )
    assert summary["ok"] is False
    assert summary["error"] == "convergence failure"
    assert summary["task_id"] == "task-1"
    assert summary["script_sha256"] == _sha256(script.encode())
    assert summary["stderr_sha256"] == _sha256(stderr.encode())
    assert summary["result_sha256"] == _sha256(payload_text.encode())
    assert summary["spec_sha256"] == advstats.artifact_hashes(
        spec=params, script=script, stderr=stderr, payload_text=payload_text
    )["spec_sha256"]
    assert (out_dir / "advstats.R").read_text(encoding="utf-8") == script
    assert (out_dir / "stderr.log").read_text(encoding="utf-8") == stderr
    saved = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
    assert saved["ok"] is False and saved["error"] == "convergence failure"
    assert saved["script_sha256"] == summary["script_sha256"]
    ledger = advstats.ledger_entry(summary, result_path=out_dir / "result.json")
    assert ledger["ok"] is False
    assert ledger["error"] == "convergence failure"
    assert ledger["script_sha256"] == _sha256(script.encode())
    assert ledger["result"] == str(out_dir / "result.json")


def test_advstats_prepare_result_missing_and_invalid_json(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    out_dir = tmp_path / "out"
    summary = advstats.prepare_result(
        workspace=workspace,
        out_dir=out_dir,
        task_id="task-2",
        params={"method": "cox"},
        script="s",
        image="img",
        method="cox",
        returncode=1,
        stderr="sandbox stderr",
    )
    assert summary["ok"] is False
    assert "result.json missing" in summary["error"]
    assert "sandbox stderr" in summary["error"]
    assert summary["result_sha256"] == _sha256(b"")
    assert (out_dir / "result.json").is_file()
    assert (out_dir / "stderr.log").read_text(encoding="utf-8") == "sandbox stderr"

    (workspace / "result.json").write_text("{broken", encoding="utf-8")
    invalid = advstats.prepare_result(
        workspace=workspace,
        out_dir=tmp_path / "out2",
        task_id="task-3",
        params={"method": "cox"},
        script="s",
        image="img",
        method="cox",
        returncode=1,
    )
    assert invalid["ok"] is False
    assert "not valid JSON" in invalid["error"]
    assert invalid["result_sha256"] == _sha256(b"{broken")

    (workspace / "result.json").write_text(
        json.dumps({"method": "cox", "ok": True, "estimates": []}), encoding="utf-8"
    )
    nonzero = advstats.prepare_result(
        workspace=workspace,
        out_dir=tmp_path / "out3",
        task_id="task-4",
        params={"method": "cox"},
        script="s",
        image="img",
        method="cox",
        returncode=2,
    )
    assert nonzero["ok"] is False
    assert "2" in nonzero["error"]


def test_advstats_read_result_payload_reports_missing_and_valid(tmp_path: Path) -> None:
    path = tmp_path / "result.json"
    payload, error = advstats.read_result_payload(path)
    assert payload is None and "missing" in error
    path.write_text(json.dumps({"method": "cox", "ok": True}), encoding="utf-8")
    payload, error = advstats.read_result_payload(path)
    assert error == "" and payload is not None and payload["ok"] is True


# ---------------------------------------------------------------------------
# P2: advstats spec role exclusivity / unused fields / script content
# ---------------------------------------------------------------------------


def test_advstats_spec_rejects_role_conflicts_and_unused_fields() -> None:
    bad_kwargs: list[dict[str, Any]] = [
        {
            "method": "cox",
            "data_path": "/in.csv",
            "time": "days",
            "event": "died",
            "predictors": ["days"],
        },
        {
            "method": "cox",
            "data_path": "/in.csv",
            "time": "days",
            "event": "died",
            "predictors": ["x"],
            "outcome": "y",
        },
        {
            "method": "iptw",
            "data_path": "/in.csv",
            "treatment": "tx",
            "outcome": "y",
            "confounders": ["tx", "age"],
        },
        {
            "method": "iptw",
            "data_path": "/in.csv",
            "treatment": "tx",
            "outcome": "y",
            "confounders": ["age"],
            "predictors": ["x"],
        },
        {
            "method": "matching",
            "data_path": "/in.csv",
            "treatment": "tx",
            "outcome": "y",
            "confounders": ["age"],
            "predictors": ["x"],
        },
        {
            "method": "mixed_logistic",
            "data_path": "/in.csv",
            "outcome": "y",
            "group": "ward",
            "confounders": ["age"],
        },
        {
            "method": "survival_km",
            "data_path": "/in.csv",
            "time": "days",
            "event": "died",
            "predictors": ["x"],
        },
        {
            "method": "survival_km",
            "data_path": "/in.csv",
            "time": "days",
            "event": "died",
            "treatment": "tx",
            "group": "ward",
        },
        {
            "method": "cox",
            "data_path": "/in.csv",
            "time": "days",
            "event": "died",
            "predictors": ["x"],
            "treatment": "tx",
        },
    ]
    for kwargs in bad_kwargs:
        with pytest.raises(ValueError, match=r"does not use|multiple roles|one of"):
            advstats.AnalysisSpec(**kwargs)

    with pytest.raises(ValueError, match="at least one predictor"):
        advstats.AnalysisSpec(
            method="cox", data_path="/in.csv", time="days", event="died"
        )


def test_advstats_matching_and_iptw_scripts_use_appropriate_inference() -> None:
    matching_script = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="matching",
            data_path="/in.csv",
            treatment="tx",
            outcome="y",
            confounders=["age", "sex"],
        )
    )
    assert "svydesign(ids=~subclass, weights=md$weights, data=md)" in matching_script
    assert "matched_pairs=length(unique(md$subclass))" in matching_script
    assert "subclasses=length(unique(md$subclass))" in matching_script
    assert "matched_treated=sum(md$tx==1)" in matching_script
    assert "matched_control=sum(md$tx==0)" in matching_script
    assert "cluster=\"subclass\"" in matching_script
    assert "pnorm" in matching_script

    iptw_script = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="iptw",
            data_path="/in.csv",
            treatment="tx",
            outcome="y",
            confounders=["age"],
        )
    )
    assert "df_iptw <- degf(des)" in iptw_script
    assert "tcrit <- qt(1 - alpha / 2, df_iptw)" in iptw_script
    assert "pt(-abs(est_iptw/se_iptw), df_iptw)" in iptw_script
    assert "reference_distribution=\"t\"" in iptw_script
    assert "df=df_iptw" in iptw_script
    assert "z_alpha*unname(co[2,2])" not in iptw_script

    spec = advstats.AnalysisSpec(
        method="cox",
        data_path="/in.csv",
        time="days",
        event="died",
        predictors=["tx"],
    )
    assert advstats.render_r_script(spec) == advstats.render_r_script(spec)


# ---------------------------------------------------------------------------
# P2: degenerate 2x2 and verdicts
# ---------------------------------------------------------------------------


def test_associate_counts_degenerate_returns_not_estimable_and_verdict() -> None:
    for table in (
        (0, 0, 5, 5),
        (5, 5, 0, 0),
        (0, 5, 0, 10),
        (5, 0, 10, 0),
    ):
        stat = associate_counts(*table)
        assert stat.odds_ratio is None
        assert stat.ci_low is None and stat.ci_high is None
        assert stat.p_value == 1.0
        assert any("degenerate" in d for d in stat.diagnostics)
        assert not any("Haldane" in d for d in stat.diagnostics)
        assert "数据不足" in verdict_zh(stat)
    all_zero = associate_counts(0, 0, 0, 0)
    assert all_zero.odds_ratio is None and all_zero.p_value is None
    assert "数据不足" in verdict_zh(all_zero)
    normal_zero_cell = associate_counts(0, 5, 5, 10)
    assert normal_zero_cell.odds_ratio == pytest.approx((0.5 * 10.5) / (5.5 * 5.5))
    assert any("Haldane" in d for d in normal_zero_cell.diagnostics)


# ---------------------------------------------------------------------------
# P2: logistic rank deficiency and input validation
# ---------------------------------------------------------------------------


def test_logistic_rejects_rank_deficient_designs() -> None:
    x = list(range(1, 25))
    y = [i % 2 for i in x]
    with pytest.raises(ValueError, match=r"rank deficient|collinear|identifiable"):
        fit_logistic([[float(v), float(v)] for v in x], y, ["x", "x_dup"])
    with pytest.raises(ValueError, match=r"rank deficient|collinear|identifiable"):
        fit_logistic([[float(v), 1.0] for v in x], y, ["x", "const"])
    with pytest.raises(ValueError, match="duplicate feature_names"):
        fit_logistic([[float(v), float(v)] for v in x], y, ["x", "x"])
    with pytest.raises(ValueError, match="intercept"):
        fit_logistic([[float(v)] for v in x], y, ["intercept"])


def test_load_table_rejects_duplicate_headers_and_role_conflicts(tmp_path: Path) -> None:
    duplicate_header = tmp_path / "dup_header.csv"
    duplicate_header.write_text("x,x,y\n1,2,0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate column"):
        load_table(duplicate_header, "y", ["x"])

    table = tmp_path / "ok.csv"
    table.write_text("x,y\n1,0\n2,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate predictor"):
        load_table(table, "y", ["x", "x"])
    with pytest.raises(ValueError, match="outcome column"):
        load_table(table, "y", ["x", "y"])
    with pytest.raises(ValueError, match="intercept"):
        load_table(table, "y", ["intercept"])

    valid = tmp_path / "valid.csv"
    valid.write_text("x,y\n1,0\n2,1\n3,1\n", encoding="utf-8")
    rows, outcomes, dropped = load_table(valid, "y", ["x"])
    assert dropped == 0 and outcomes == [0, 1, 1]
    assert rows == [[1.0], [2.0], [3.0]]


# ---------------------------------------------------------------------------
# P2: numeric audit false positives / swallowing
# ---------------------------------------------------------------------------


def test_numeric_audit_allows_nested_diagnostics_and_gene_identifiers() -> None:
    slots = {
        "n": 2001,
        "or": "2.00",
        "p": "0.03",
        "diagnostics": ["n>2000: p-value uses a two-proportion normal approximation"],
    }
    text = "n>2000 check n=2001 OR=2.00 p=0.03"
    assert audit_numbers(text, slots) == []
    assert numeric_tokens("aac(6')-Ib-cr") == []
    assert audit_numbers("aac(6')-Ib-cr", {}) == []
    assert numeric_tokens("blaCTX-M-15 and aac(6')-Ib-cr") == []


def test_numeric_audit_mask_keeps_heading_and_date_following_numbers() -> None:
    assert numeric_tokens("# 5 samples") == ["5"]
    assert audit_numbers("# 5 samples", {}) == ["5"]
    assert audit_numbers("# 5 samples", {"n": 5}) == []
    # Numbered H2/H3 headings remain structural.
    assert numeric_tokens("## 1 方法\n### 1.1 数据") == []

    assert numeric_tokens("2026-12-16") == []
    assert audit_numbers("2026-12-16", {}) == []
    assert numeric_tokens("2026-12-16 999 cases") == ["999"]
    assert audit_numbers("2026-12-16 999 cases", {}) == ["999"]
    assert numeric_tokens("2026-12-16T10:20:30+00:00") == []
    # Pure 16+ digit numbers are data, not hex hashes; hashes require letters.
    assert numeric_tokens("1234567890123456") == ["1234567890123456"]
    assert numeric_tokens("9f2c1d4b6a8e0f3c5b7d9a1e2f4c6b8d") == []


# ---------------------------------------------------------------------------
# P2: discovery scoring q-underflow and strict table validation
# ---------------------------------------------------------------------------


def test_discovery_score_candidate_q_zero_is_strongest() -> None:
    score_zero = score_candidate(0.0, 100.0, 1000)
    score_tiny = score_candidate(1e-300, 100.0, 1000)
    score_moderate = score_candidate(0.01, 100.0, 1000)
    assert score_zero > score_tiny > score_moderate > 0.0
    assert score_candidate(None, 4.0, 100) == 0.0
    assert score_candidate(-0.1, 4.0, 100) == 0.0
    assert score_candidate(1.1, 4.0, 100) == 0.0


def test_discovery_keeps_q_underflow_candidate_with_max_candidates_one() -> None:
    strong = [1000, 0, 0, 1001]  # n=2001, two-sided Fisher p underflows to 0.0
    cases = [
        {"exposure": "strong", "outcome": "y", "table": strong},
        {"exposure": "moderate", "outcome": "y", "table": [6, 1, 2, 7]},
    ]
    out = explore_candidates(
        "study-underflow",
        cases,
        ExploreBudget(max_tests=10, max_candidates=1, min_n=10, max_q=0.2),
    )
    assert out["stopped_reason"] == "max_candidates"
    assert out["n_candidates"] == 1
    candidate = out["candidates"][0]
    assert candidate["exposure"] == "strong"
    assert candidate["q_value"] == 0.0
    assert candidate["q_underflow"] is True
    assert candidate["score"] > 0.0
    assert benjamini_hochberg([0.0, 0.04])[0] == 0.0


def test_discovery_rejects_invalid_or_truncated_tables() -> None:
    bad_tables: list[object] = [
        [1.5, 1, 1, 1],
        [-1, 1, 1, 1],
        [1, 2, 3],
        [1, 2, 3, 4, 5],
        None,
        "1234",
        {"gene_pos_resistant": 1.0, "gene_pos_susceptible": 1, "gene_neg_resistant": 1, "gene_neg_susceptible": 1},
        {"gene_pos_resistant": 1, "gene_pos_susceptible": 1},
        [True, 1, 1, 1],
    ]
    for table in bad_tables:
        with pytest.raises(ValueError, match="invalid table"):
            explore_candidates(
                "study-bad",
                [{"exposure": "x", "outcome": "y", "table": table}],
            )
    out = explore_candidates(
        "study-ok",
        [{"exposure": "x", "outcome": "y", "table": {"a": 6, "b": 1, "c": 2, "d": 7}}],
        ExploreBudget(max_q=1.0, min_n=10),
    )
    assert out["n_tested"] == 1 and out["n_candidates"] == 1


# ---------------------------------------------------------------------------
# P2: config strict schema and injection rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        {"research": []},
        {"research": {"env": []}},
        {"research": {"approval": []}},
        {"research": {"bogus": 1}},
        {"research": {"env": {"bogus": 1}}},
        {"research": {"approval": {"bogus": 1}}},
        {"research": {"env": {"allow_network": "false"}}},
        {"research": {"env": {"mirrors": "https://m"}}},
        {"research": {"env": {"mirrors": ["https://m", 1]}}},
        {"research": {"env": {"mirrors": [""]}}},
        {"research": {"env": {"mirrors": ["https://m\nRUN evil"]}}},
        {"research": {"env": {"mirrors": ["not a url"]}}},
        {"research": {"env": {"mirrors": ["ftp://m"]}}},
        {"research": {"env": {"proxy": 3128}}},
        {"research": {"env": {"proxy": "http://p:3128\nRUN evil"}}},
        {"research": {"env": {"proxy": "http://p:3128; id"}}},
        {"research": {"env": {"proxy": "not a url"}}},
        {"research": {"approval": {"code_review": 1}}},
        {"research": {"approval": {"code_review": "sometimes"}}},
    ],
)
def test_research_config_rejects_bad_schema_and_injection(data: dict) -> None:
    with pytest.raises(ValueError):
        parse_research_config(data)


def test_research_config_and_build_param_validators() -> None:
    cfg = parse_research_config(
        {
            "research": {
                "env": {
                    "allow_network": True,
                    "mirrors": ["https://pypi.internal/simple"],
                    "proxy": "http://127.0.0.1:3128",
                },
                "approval": {"code_review": "plan"},
            }
        }
    )
    assert cfg.env.allow_network is True
    assert cfg.env.mirrors == ("https://pypi.internal/simple",)
    assert cfg.env.proxy == "http://127.0.0.1:3128"
    assert cfg.approval.code_review == "plan"
    defaults = parse_research_config({})
    assert defaults.env.allow_network is False
    assert defaults.env.mirrors == ()
    assert defaults.env.proxy == ""

    for bad_base in (
        "python:3.12-slim\nRUN evil",
        'python:3.12-slim"\nRUN evil',
        "python:3.12-slim && id",
        "",
    ):
        with pytest.raises(ValueError):
            validate_image_base(bad_base)
    for bad_pkg in ("curl\nRUN id", "pkg && id", "pkg; id", "$(id)", "", "pkg name"):
        with pytest.raises(ValueError):
            validate_package_spec(bad_pkg)
    with pytest.raises(ValueError):
        validate_build_params("python:3.12-slim", ["curl\nRUN id"], [])
    with pytest.raises(ValueError):
        validate_build_params("python:3.12-slim", [], ["pkg && id"])
    assert validate_build_params("python:3.12-slim", ["curl"], ["numpy==2.0"]) == (
        "python:3.12-slim",
        ("curl",),
        ("numpy==2.0",),
    )
    with pytest.raises(ValueError):
        EnvBuildConfig(proxy="http://p\nRUN evil")
    with pytest.raises(ValueError):
        EnvBuildConfig(mirrors=("https://m\nRUN evil",))


def test_env_dockerfile_rejects_injected_parameters() -> None:
    from bacmap.research.operators.builtin import render_env_dockerfile

    injected_cases: list[tuple[dict, dict]] = [
        ({"base": "python:3.12-slim\nRUN evil"}, {}),
        ({"base": "python:3.12-slim", "apt": ["curl\nRUN id"]}, {}),
        ({"base": "python:3.12-slim", "pip": ["pkg && id"]}, {}),
        ({"base": "python:3.12-slim"}, {"proxy": "http://p:3128\nRUN evil"}),
        ({"base": "python:3.12-slim"}, {"pypi": "https://pypi.internal/simple\nRUN evil"}),
    ]
    for params, kwargs in injected_cases:
        with pytest.raises(ValueError):
            render_env_dockerfile(params, **kwargs)


# ---------------------------------------------------------------------------
# P3: benchmark manifest integrity, semantic row counting, extra files
# ---------------------------------------------------------------------------


def _write_manifest(root: Path, files: dict[str, dict]) -> Path:
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps({"dataset": "test", "files": files}), encoding="utf-8")
    return manifest


def test_benchmark_count_rows_semantic_csv_and_corrupt_json(tmp_path: Path) -> None:
    csv_path = tmp_path / "quoted.csv"
    csv_path.write_text('a,b\n"line1\nline2",1\n"x",2\n\n', encoding="utf-8")
    assert _count_rows(csv_path) == 2
    json_path = tmp_path / "list.json"
    json_path.write_text("[1, 2, 3]", encoding="utf-8")
    assert _count_rows(json_path) == 3
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSON"):
        _count_rows(bad_json)


def test_benchmark_verify_reports_corrupt_json_and_semantic_min_rows(
    tmp_path: Path,
) -> None:
    data_json = tmp_path / "data.json"
    data_json.write_text("{broken", encoding="utf-8")
    _write_manifest(
        tmp_path,
        {"data.json": {"sha256": _sha256(data_json.read_bytes()), "min_rows": 1}},
    )
    out = verify_benchmark_dir(tmp_path)
    assert out["ok"] is False
    entry = out["checks"][0]
    assert entry["rows_ok"] is False
    assert "JSON" in entry["error"]

    root2 = tmp_path / "csvbench"
    root2.mkdir()
    data_csv = root2 / "data.csv"
    data_csv.write_text('a,b\n"line1\nline2",1\n"x",2\n', encoding="utf-8")
    digest = _sha256(data_csv.read_bytes())
    _write_manifest(root2, {"data.csv": {"sha256": digest, "min_rows": 3}})
    strict = verify_benchmark_dir(root2)
    assert strict["ok"] is False
    assert strict["checks"][0]["rows"] == 2
    assert strict["checks"][0]["rows_ok"] is False
    _write_manifest(root2, {"data.csv": {"sha256": digest, "min_rows": 2}})
    assert verify_benchmark_dir(root2)["ok"] is True


def test_benchmark_verify_rejects_extra_files_and_bad_manifest(tmp_path: Path) -> None:
    root = tmp_path / "bench"
    root.mkdir()
    data = root / "data.csv"
    data.write_text("a,b\n1,2\n", encoding="utf-8")
    digest = _sha256(data.read_bytes())
    _write_manifest(root, {"data.csv": {"sha256": digest, "min_rows": 1}})
    assert verify_benchmark_dir(root)["ok"] is True
    extra = root / "extra.txt"
    extra.write_text("not in manifest", encoding="utf-8")
    out = verify_benchmark_dir(root)
    assert out["ok"] is False
    assert "extra.txt" in out["extra_files"]
    assert out["diagnostics"]
    assert any(check.get("extra") for check in out["checks"])
    extra.unlink()
    assert verify_benchmark_dir(root)["ok"] is True

    bad_manifest = root / "bad_manifest.json"
    bad_manifest.write_text("{broken", encoding="utf-8")
    invalid = verify_benchmark_dir(root, bad_manifest)
    assert invalid["ok"] is False
    assert "invalid manifest" in invalid["reason"]
    empty_manifest = root / "empty_manifest.json"
    empty_manifest.write_text("{}", encoding="utf-8")
    empty = verify_benchmark_dir(root, empty_manifest)
    assert empty["ok"] is False
    assert "files" in empty["reason"]


def test_bvbrc_benchmark_passed_includes_manifest_integrity(tmp_path: Path) -> None:
    labels = (
        "genome_id,phenotype,isolation_source\n"
        "G1,Resistant,blood\n"
        "G2,Susceptible,blood\n"
        "G3,Resistant,urine\n"
        "G4,Susceptible,urine\n"
    )
    genes = (
        "genome_id,gene,product\n"
        "G1,blaKPC-2,KPC family\n"
        "G1,blaOXA-48,OXA-48 family\n"
        "G1,blaNDM-1,NDM family\n"
    )
    labels_path = tmp_path / "labels.csv"
    genes_path = tmp_path / "genes.csv"
    labels_path.write_text(labels, encoding="utf-8")
    genes_path.write_text(genes, encoding="utf-8")
    _write_manifest(
        tmp_path,
        {
            "labels.csv": {
                "sha256": _sha256(labels_path.read_bytes()),
                "min_rows": 4,
            },
            "genes.csv": {
                "sha256": _sha256(genes_path.read_bytes()),
                "min_rows": 3,
            },
        },
    )
    baseline = run_bvbrc_amr_benchmark(tmp_path)
    assert baseline["integrity_ok"] is True
    assert baseline["verification"]["ok"] is True
    assert baseline["passed"] is True

    # Same semantic data rows, but file bytes no longer match the manifest SHA.
    genes_path.write_text(genes + "\n", encoding="utf-8")
    tampered = run_bvbrc_amr_benchmark(tmp_path)
    assert tampered["integrity_ok"] is False
    assert tampered["verification"]["ok"] is False
    assert tampered["passed"] is False
