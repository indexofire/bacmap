"""Regression tests for the P1 audit fixes (Batch B)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bacmap.core.utils import parse_mlst
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.core.verify.nli_reflector import extract_facts
from bacmap.research import advstats
from bacmap.research.benchmarks import verify_benchmark_dir
from bacmap.research.models import CreateSessionRequest
from bacmap.research.regression import fit_logistic, load_table
from bacmap.research.service import ResearchObjectService, ResearchService
from bacmap.research.stats import associate_counts


def test_fisher_degenerate_large_table_returns_one():
    stat = associate_counts(3000, 0, 1500, 0)
    assert stat.p_value == 1.0
    # Non-degenerate large tables still produce a p-value.
    stat2 = associate_counts(2001, 1, 1, 1000)
    assert stat2.p_value is not None
    assert 0.0 <= stat2.p_value <= 1.0


def test_load_table_rejects_nonfinite_and_nonbinary_rows(tmp_path: Path):
    table = tmp_path / "cohort.csv"
    table.write_text(
        "x,y\n1,0\nnan,1\n2,0.5\ninf,1\n3,1\n",
        encoding="utf-8",
    )
    rows, outcomes, dropped = load_table(table, "y", ["x"])
    assert rows == [[1.0], [3.0]]
    assert outcomes == [0, 1]
    assert dropped == 3

    with pytest.raises(ValueError, match="finite"):
        fit_logistic([[float("nan")], [1.0]], [0, 1], ["x"])


def test_benchmark_manifest_requires_hash_and_confines_paths(tmp_path: Path):
    data = tmp_path / "data.csv"
    data.write_text("a,b\n1,2\n", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "files": {
                    "../outside.csv": {"sha256": "0" * 64, "min_rows": 1},
                    "data.csv": {"min_rows": 1},
                }
            }
        ),
        encoding="utf-8",
    )
    out = verify_benchmark_dir(tmp_path)
    assert out["ok"] is False
    by_file = {check["file"]: check for check in out["checks"]}
    assert by_file["../outside.csv"]["error"]
    assert by_file["data.csv"]["sha256_ok"] is False


def test_advstats_alpha_matching_km_and_n_used():
    with pytest.raises(ValueError, match="outcome"):
        advstats.AnalysisSpec(
            method="matching",
            data_path="/input/d.csv",
            treatment="tx",
            confounders=["age"],
        )
    matching = advstats.AnalysisSpec(
        method="matching",
        data_path="/input/d.csv",
        treatment="tx",
        outcome="y",
        confounders=["age"],
        alpha=0.1,
    )
    m_script = advstats.render_r_script(matching)
    assert "alpha <- 0.1" in m_script
    assert "z_alpha <- qnorm(1 - alpha / 2)" in m_script
    assert "z_alpha*unname(co[2,2])" in m_script
    assert "matched_control=sum(md$tx==0)" in m_script
    assert "matched_treated=sum(md$tx==1)" in m_script
    assert "n_used=nrow(md)" in m_script

    mixed = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="mixed_logistic",
            data_path="/input/d.csv",
            outcome="y",
            group="ward",
            predictors=["x"],
        )
    )
    assert "n_used=nobs(fit)" in mixed
    assert "1.96*" not in mixed
    iptw = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="iptw",
            data_path="/input/d.csv",
            treatment="tx",
            outcome="y",
            confounders=["age"],
        )
    )
    assert "n_used=sum(!is.na(w1$weights))" in iptw
    km = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="survival_km",
            data_path="/input/d.csv",
            time="days",
            event="died",
            treatment="tx",
        )
    )
    assert "rownames(m) == 'median'" not in km
    assert "m[, 'median']" in km
    cox = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="cox",
            data_path="/input/d.csv",
            time="days",
            event="died",
            predictors=["tx"],
            alpha=0.01,
        )
    )
    assert "n_used=fit$n" in cox
    assert "confint(fit, level = 1 - alpha)" in cox
    assert advstats.summarize({"method": "cox", "ok": True, "n": 12, "n_used": None})[
        "n_used"
    ] == 12


def test_session_inherits_study_data_class_and_validates_links(tmp_path: Path):
    objects = ResearchObjectService(tmp_path)
    study = objects.create_study("D3 study", "KPN", 3, "t")
    other = objects.create_study("other", "KPN", 2, "t")
    cohort = objects.create_cohort(
        other.study_id, [{"isolate_id": "I1"}], {}, "c", "t"
    )
    service = ResearchService(tmp_path)
    request = CreateSessionRequest(
        run_id="run-1", gene="g", test_name="meropenem"
    )
    assert service._resolve_session_data_class(request) == 2
    d3_request = CreateSessionRequest(
        run_id="run-1", gene="g", test_name="meropenem", study_id=study.study_id
    )
    assert service._resolve_session_data_class(d3_request) == 3
    missing = CreateSessionRequest(
        run_id="run-1", gene="g", test_name="meropenem", study_id="study-nope"
    )
    with pytest.raises(Exception, match="no such study"):
        service._resolve_session_data_class(missing)
    mismatch = CreateSessionRequest(
        run_id="run-1",
        gene="g",
        test_name="meropenem",
        study_id=study.study_id,
        cohort_id=cohort.cohort_id,
    )
    with pytest.raises(Exception, match="does not belong to study"):
        service._resolve_session_data_class(mismatch)


def test_plan_requires_cohort_from_same_study(tmp_path: Path):
    objects = ResearchObjectService(tmp_path)
    study1 = objects.create_study("s1", "", 2, "t")
    study2 = objects.create_study("s2", "", 2, "t")
    cohort = objects.create_cohort(study2.study_id, [{"isolate_id": "I1"}], {}, "c", "t")
    objects.freeze_cohort(cohort.cohort_id, "t")
    with pytest.raises(ValueError, match="belongs to study"):
        objects.create_plan(study1.study_id, cohort.cohort_id, {"gene": "g"}, "t")


def test_claim_terminal_states_cannot_change(tmp_path: Path):
    objects = ResearchObjectService(tmp_path)
    study = objects.create_study("claim state", "", 2, "t")
    claim = objects.create_claim(
        study.study_id,
        "association",
        "gene is associated with resistance",
        "E2",
        {},
        "t",
    )
    rejected = objects.review_claim(claim.claim_id, "reject", "no", "r")
    assert rejected.status.value == "rejected"
    with pytest.raises(Exception, match="terminal"):
        objects.review_claim(claim.claim_id, "support", "retry", "r")
    second = objects.create_claim(
        study.study_id,
        "association",
        "gene is associated with resistance",
        "E2",
        {},
        "t",
    )
    approved = objects.review_claim(second.claim_id, "approve", "ok", "r")
    assert approved.status.value == "approved_for_export"
    with pytest.raises(Exception, match="terminal"):
        objects.review_claim(second.claim_id, "challenge", "retry", "r")


def test_verifier_and_nli_read_panel_genes_and_dict_mlst():
    summary = {
        "steps": {
            "species": {"species": "Salmonella"},
            "mlst": {
                "st": "19",
                "scheme": "salmonella_2",
                "alleles": {
                    "aroC": "10",
                    "dnaN": "7",
                    "hemD": "12",
                    "hisD": "9",
                    "purE": "5",
                    "sucA": "9",
                    "thrA": "2",
                },
            },
            "serotype": {"value": "Typhimurium", "serogroup": "B"},
            "amr": {"databases": {"ncbi": [{"GENE": "blaNDM-1"}]}},
            "virulence": {"databases": {"vfdb": [{"GENE": "invA"}]}},
            "plasmid": {"databases": {"plasmidfinder": [{"GENE": "IncF"}]}},
        }
    }
    result = DeterministicVerifier().verify_all(summary)
    assert result.needs_human_review is True
    mlst = next(c for c in result.checks if c.name == "mlst")
    assert mlst.passed is True
    facts = extract_facts(summary, "S1")
    assert facts.mlst_st == "19"
    assert "blaNDM-1" in facts.amr_genes
    assert "invA" in facts.virulence_genes
    assert "IncF" in facts.plasmids
    parsed = parse_mlst(summary["steps"]["mlst"])
    assert parsed["st"] == "19"


def test_mlst_unknown_scheme_uses_actual_alleles():
    summary = {
        "steps": {
            "species": {"species": "Salmonella"},
            "mlst": {
                "st": "19",
                "scheme": "unknown_scheme",
                "alleles": {"aroC": "10", "dnaN": "7"},
            },
            "serotype": {"value": "Typhimurium", "serogroup": "B"},
            "amr": {},
        }
    }
    result = DeterministicVerifier().verify_all(summary)
    mlst = next(c for c in result.checks if c.name == "mlst")
    assert mlst.passed is True
