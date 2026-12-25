"""Wave 7 Batch 7C regression tests: Bio core, verifiers, reports & frontend views."""

from __future__ import annotations

import importlib
import json
import zipfile
from pathlib import Path

import pytest

from bacmap.core.analysis.gspec_typing import ecoh_serotype_summary
from bacmap.core.analysis.snv_gate import evaluate_gside_gate
from bacmap.core.analysis.trace_bundle import (
    inspect_trace_bundle,
    load_trace_bundle_for_compare,
    sha256_bytes,
)
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.core.verify.nli_reflector import ClaimType, decompose_claims
from bacmap.tools._scripts import generate_report

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_verify_amr_genes_fails_when_any_panel_failed_even_if_genes_found() -> None:
    v = DeterministicVerifier()
    res = v.verify_amr_genes(
        ["blaCTX-M-15", "tet(A)"],
        panel_state={"completed": ["card"], "failed": {"resfinder": "error"}},
    )
    assert res.passed is False
    assert res.details["failed_panels"] == {"resfinder": "error"}
    assert "blaCTX-M-15" in res.details["critical_genes"]


def test_nli_reflector_extracts_copula_serotype_and_rejects_stopwords() -> None:
    claims = decompose_claims("The serovar is Typhimurium and serotype was Enteritidis.")
    seros = [c.value for c in claims if c.claim_type is ClaimType.SEROTYPE]
    assert "Typhimurium" in seros
    assert "Enteritidis" in seros
    assert "is" not in seros
    assert "was" not in seros

    noise = decompose_claims("The serotype prediction is unknown and serovar is not determined.")
    noise_seros = [c.value.lower() for c in noise if c.claim_type is ClaimType.SEROTYPE]
    assert noise_seros == []

    st_claims = decompose_claims("该菌株 ST 是 19")
    assert any(c.claim_type is ClaimType.MLST_ST and c.value == "19" for c in st_claims)


def test_ecoh_serotype_placeholder_and_verifier_failed_status_guards() -> None:
    out = ecoh_serotype_summary(
        {"status": "no_scheme", "schemes": {"oh_serotype": "-:-", "o_type": "-", "h_type": "N/A"}}
    )
    assert out is not None
    assert out["serotype"] == "N/A"
    assert out["status"] == "no_scheme"

    v = DeterministicVerifier()
    # Explicit failed status must fail even if a stale/placeholder value is present.
    res_failed = v._verify_serotype_summary(
        {"value": "Typhimurium", "status": "failed"}, "SAL"
    )
    assert res_failed.passed is False

    res_placeholder = v._verify_serotype_summary(
        {"value": "-:-", "status": "ok"}, "ECO"
    )
    assert res_placeholder.passed is False


def _make_bundle(tmp_path: Path, cg_payload: object) -> Path:
    cg_bytes = json.dumps(cg_payload).encode("utf-8")
    manifest = {
        "schema": "bacmap.trace_bundle/1",
        "bundle_id": "tb-test-1",
        "sample_id": "S1",
        "species_code": "SAL",
        "species_name": "Salmonella enterica",
        "data_class": "D1",
        "exported_at": "2026-01-01T00:00:00Z",
        "modalities": {
            "cgmlst": {
                "included": True,
                "file": "cgmlst_profile.json",
                "sha256": sha256_bytes(cg_bytes),
                "size_bytes": len(cg_bytes),
                "scheme": "salmonella",
                "st_raw": "1",
                "n_called": 1,
                "n_total": 1,
            },
            "skf": {"included": False},
        },
    }
    tmp_path.mkdir(parents=True, exist_ok=True)
    bundle = tmp_path / "test.bmtrace.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("cgmlst_profile.json", cg_bytes)
    return bundle


def test_trace_bundle_rejects_non_dict_cgmlst_bool_alleles_and_string_loci(
    tmp_path: Path,
) -> None:
    bad_list = _make_bundle(tmp_path / "list", ["not", "a", "dict"])
    with pytest.raises(ValueError, match=r"cgmlst_profile\.json"):
        inspect_trace_bundle(bad_list)
    with pytest.raises(ValueError, match=r"cgmlst_profile\.json"):
        load_trace_bundle_for_compare(bad_list, tmp_path / "ext1")

    bad_fields = _make_bundle(
        tmp_path / "fields",
        {
            "sample_id": "S1",
            "scheme": "salmonella",
            "alleles": {"L1": True, "L2": 42},
            "n_called": True,
            "n_total": "bogus",
            "missing_loci": "ABC",
            "novel_loci": 123,
            "ambiguous_loci": {"x": 1},
        },
    )
    inspected = inspect_trace_bundle(bad_fields)
    assert inspected["cgmlst"]["missing_count"] == 0
    assert inspected["cgmlst"]["novel_count"] == 0
    assert inspected["cgmlst"]["ambiguous_count"] == 0
    assert inspected["cgmlst"]["n_called"] == 1
    assert inspected["cgmlst"]["n_total"] == 1

    ext_dir = tmp_path / "ext2"
    ext_dir.mkdir()
    _, profile, _ = load_trace_bundle_for_compare(bad_fields, ext_dir)
    assert profile is not None
    assert profile.alleles["L1"] is None
    assert profile.alleles["L2"] == 42
    assert profile.missing_loci == []
    assert profile.novel_loci == []
    assert profile.ambiguous_loci == []


def test_generate_report_rejects_traversal_and_restores_results_dir(
    tmp_path: Path,
) -> None:
    original = generate_report.RESULTS_DIR
    custom = tmp_path / "custom_results"
    custom.mkdir()
    try:
        rc = generate_report.main_args(
            ["--sample", "../evil", "--results-dir", str(custom)]
        )
        assert rc != 0
    except ValueError:
        pass
    assert original == generate_report.RESULTS_DIR

    try:
        rc2 = generate_report.main_args(
            ["--cohort", "--group", "../evil", "--results-dir", str(custom)]
        )
        assert rc2 != 0
    except ValueError:
        pass
    assert original == generate_report.RESULTS_DIR


def test_run_analysis_interpret_summary_uses_summary_amr_genes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "src" / "bacmap" / "tools" / "_scripts"))
    run_analysis = importlib.import_module("run_analysis")
    report_dir = tmp_path / "S1" / "report"
    report_dir.mkdir(parents=True)
    summary = {
        "steps": {
            "species": {"verdict": "Salmonella enterica"},
            "mlst": {"st": "19"},
            "serotype": {"value": "Typhimurium"},
            "amr": {
                "databases": {
                    "card": [{"GENE": "blaKPC-2"}],
                    "resfinder": [{"GENE": "tet(A)"}],
                }
            },
        }
    }
    (report_dir / "S1_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    monkeypatch.setattr(run_analysis, "RESULTS_DIR", tmp_path)
    run_analysis.interpret_summary("S1")
    out = capsys.readouterr().out
    assert "blaKPC-2" in out
    assert "tet(A)" in out


def test_generate_report_cohort_discovers_per_group_snp_summaries(
    tmp_path: Path,
) -> None:
    snp_group = tmp_path / "snp" / "salmonella"
    snp_group.mkdir(parents=True)
    (snp_group / "snp_summary.json").write_text(
        json.dumps(
            {
                "tree_newick": "(A:0.1,B:0.1);",
                "n_snp_sites": 12,
                "n_samples": 2,
                "missing_rate": 0.01,
                "samples": ["A", "B"],
                "pairwise_distances": {"A|B": 3},
            }
        ),
        encoding="utf-8",
    )
    rc = generate_report.main_args(["--cohort", "--results-dir", str(tmp_path)])
    assert rc == 0
    assert (snp_group / "cohort_report.html").is_file()


def test_generate_report_monophasic_salmonella_and_symmetric_distance_heatmap(
    tmp_path: Path,
) -> None:
    # Monophasic Salmonella (h2="-") must still render antigen formula 1,4,[5],12:i:-.
    summary = {
        "steps": {
            "species": {"verdict": "Salmonella enterica"},
            "serotype": {
                "value": "I 4,[5],12:i:-",
                "o_antigen": "1,4,[5],12",
                "h1": "i",
                "h2": "-",
            },
        }
    }
    v = DeterministicVerifier().verify_all(summary)
    out = tmp_path / "S1_report.html"
    generate_report.generate_html("S1", summary, v, out)
    html = out.read_text(encoding="utf-8")
    assert "1,4,[5],12:i:-" in html

    # Symmetric key lookup ("B|A") and unshaded "—" for missing pairs.
    table = generate_report._distance_heatmap_html(
        ["A", "B", "C"], {"B|A": 7}
    )
    assert ">7<" in table
    # Missing A|C pair must render "—" rather than fabricated 0.
    assert ">0<" not in table

    cohort_out = tmp_path / "cohort.html"
    generate_report.generate_cohort_html(
        {
            "tree_newick": "(A:0.1,B:0.1,C:0.1);",
            "n_snp_sites": 10,
            "n_samples": 3,
            "missing_rate": 0.0,
            "samples": ["A", "B", "C"],
            "pairwise_distances": {"B|A": 5},
        },
        cohort_out,
    )
    cohort_html = cohort_out.read_text(encoding="utf-8")
    assert ">5<" in cohort_html
    assert ">0<" not in cohort_html


def test_snv_gate_rejects_failed_status_and_genus_only_species() -> None:
    ok_status, _code, _name, reasons = evaluate_gside_gate(
        {"species": "Salmonella enterica", "status": "failed"}
    )
    assert ok_status is False
    assert any("status" in r for r in reasons)

    for bad_species in ("Salmonella sp.", "Escherichia spp.", "contaminated", "error", "pending_gspec"):
        ok, _code, _name, _reasons = evaluate_gside_gate({"species": bad_species})
        assert ok is False, f"expected rejection for {bad_species!r}"

    # Unregistered valid binomial still passes via fallback species_code, while single-word genus does not.
    ok_genus, *_ = evaluate_gside_gate({"species": "Pseudomonas"})
    assert ok_genus is False
    ok_binom, code_binom, *_ = evaluate_gside_gate({"species": "Pseudomonas aeruginosa"})
    assert ok_binom is True
    assert code_binom


def test_task_detail_view_latest_request_and_no_candidate_flicker() -> None:
    src = (REPO_ROOT / "frontend/src/views/TaskDetailView.vue").read_text(encoding="utf-8")
    assert "useLatestRequest" in src
    assert "onBeforeUnmount" in src
    # Should not unconditionally null out baselineCandidate on every poll before checking same task_id.
    fn_start = src.index("async function loadBaselineCandidate")
    fn_body = src[fn_start : fn_start + 700]
    assert "baselineCandidateTaskId === taskData.task_id" in fn_body


def test_dashboard_view_remounts_charts_when_dom_changes_and_disposes_status() -> None:
    src = (REPO_ROOT / "frontend/src/views/DashboardView.vue").read_text(encoding="utf-8")
    fn_start = src.index("async function renderCharts()")
    fn_body = src[fn_start : fn_start + 1400]
    assert "statusChart.getDom()" in fn_body
    assert "trendChart.getDom()" in fn_body
    assert "else if (statusChart)" in fn_body


def test_dag_hotspot_chat_views_security_and_race_contracts() -> None:
    dag_src = (REPO_ROOT / "frontend/src/views/DagView.vue").read_text(encoding="utf-8")
    assert "hasPermission('task.approve')" in dag_src
    assert 'type="password"' in dag_src
    assert 'autocomplete="off"' in dag_src

    hotspot_src = (REPO_ROOT / "frontend/src/views/ResearchHotspotView.vue").read_text(
        encoding="utf-8"
    )
    assert "useLatestRequest" in hotspot_src

    ws_src = (REPO_ROOT / "frontend/src/components/ChatWorkspace.vue").read_text(encoding="utf-8")
    assert ":disabled=\"chat.streaming.value\"" in ws_src or "target.value = chat.activeSessionId.value" in ws_src

    card_src = (REPO_ROOT / "frontend/src/components/ChatDataCard.vue").read_text(encoding="utf-8")
    assert "setTimeout(() => URL.revokeObjectURL(url)" in card_src
