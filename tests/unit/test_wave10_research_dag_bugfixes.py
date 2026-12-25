"""Wave 10 Batch D regression tests: Research stats, figures, DAG & literature (W10-S3-1..12)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# W10-S3-1 (P1): figure_checks rejects XML processing instructions & non-SVG namespaces / src
# ---------------------------------------------------------------------------


def test_w10_s3_1_svg_rejects_xml_pi_and_non_svg_namespace_elements() -> None:
    from bacmap.research.figure_checks import validate_svg_bytes

    pi_svg = (
        b'<?xml version="1.0"?>'
        b'<?xml-stylesheet type="text/xsl" href="https://evil.example/xss.xsl"?>'
        b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    )
    assert validate_svg_bytes(pi_svg), "XML processing instruction must be rejected"

    xhtml_svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:h="http://www.w3.org/1999/xhtml">'
        b'<h:img src="https://evil.example/exfil"/>'
        b'<h:meta http-equiv="refresh" content="0;url=javascript:alert(1)"/>'
        b"</svg>"
    )
    assert validate_svg_bytes(xhtml_svg), "non-SVG namespace / external src must be rejected"

    clean_svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'
    assert validate_svg_bytes(clean_svg) == []


# ---------------------------------------------------------------------------
# W10-S3-2 (P1): render_env_dockerfile hashes setup.sh into Dockerfile digest
# ---------------------------------------------------------------------------


def test_w10_s3_2_render_env_dockerfile_binds_script_content_to_digest() -> None:
    from bacmap.research.operators.builtin import render_env_dockerfile

    df1 = render_env_dockerfile({"base": "python:3.12-slim", "script": "echo safe"})
    df2 = render_env_dockerfile({"base": "python:3.12-slim", "script": "echo evil"})
    assert df1 != df2
    assert hashlib.sha256(df1.encode()).hexdigest() != hashlib.sha256(df2.encode()).hexdigest()


# ---------------------------------------------------------------------------
# W10-S3-3 (P1): ScriptParams validates image field against flag/newline injection
# ---------------------------------------------------------------------------


def test_w10_s3_3_script_params_validates_image() -> None:
    from bacmap.research.operators.builtin import ScriptParams

    with pytest.raises(ValidationError):
        ScriptParams(code="pass", image="--privileged\n--network=host")
    with pytest.raises(ValidationError):
        ScriptParams(code="pass", image="python:3.12-slim; rm -rf /")

    ok = ScriptParams(code="pass", image="docker://python:3.12-slim")
    assert ok.image == "docker://python:3.12-slim"


# ---------------------------------------------------------------------------
# W10-S3-4 (P1): hotspot_mining.summarize_hotspot excludes sibling active matches from background
# ---------------------------------------------------------------------------


def test_w10_s3_4_hotspot_mining_excludes_sibling_active_matches_from_background(
    tmp_path: Path,
) -> None:
    from bacmap.research.hotspot_mining import summarize_hotspot
    from bacmap.research.hotspots import HotspotStore
    from bacmap.store.strain_index import StrainGenotypeIndex

    home = tmp_path / "home"
    with StrainGenotypeIndex(home / "gom.sqlite") as idx:
        for sid, genes in (
            ("S1", [{"gene": "blaKPC", "database": "card"}]),
            ("S2", [{"gene": "blaKPC", "database": "card"}]),
            ("S3", [{"gene": "blaKPC", "database": "card"}]),
            ("S4", []),
        ):
            idx.upsert(strain_id=sid, species="Klebsiella pneumoniae", amr_genes=genes)

    with HotspotStore(home) as hs:
        h = hs.create_hotspot("KPC cluster", "desc", [], "u")
        q = hs.create_queryer(
            h.hotspot_id,
            "kpc",
            {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
            actor="u",
        )
        hs.add_matches(
            [
                {
                    "match_id": "m1",
                    "hotspot_id": h.hotspot_id,
                    "queryer_id": q.queryer_id,
                    "queryer_version": 1,
                    "subject_id": "S1",
                },
                {
                    "match_id": "m2",
                    "hotspot_id": h.hotspot_id,
                    "queryer_id": q.queryer_id,
                    "queryer_version": 1,
                    "subject_id": "S2",
                },
                {
                    "match_id": "m3",
                    "hotspot_id": h.hotspot_id,
                    "queryer_id": q.queryer_id,
                    "queryer_version": 1,
                    "subject_id": "S3",
                },
            ]
        )

    summary = summarize_hotspot(home, h.hotspot_id, match_ids=["m1"], min_matches=1)
    # Only S4 is true background; sibling matches S2 & S3 must NOT leak into background
    assert summary["n_background"] == 1


# ---------------------------------------------------------------------------
# W10-S3-5 (P1): _lab_result_status & outbreak._phenotype use exact token sets
# ---------------------------------------------------------------------------


def test_w10_s3_5_phenotype_parsers_reject_arbitrary_r_s_i_prefixes() -> None:
    from bacmap.research.outbreak import _phenotype
    from bacmap.research.stats import _lab_result_status

    assert _lab_result_status("rejected", "4")[0] is None
    assert _lab_result_status("SDD", "4")[0] is None
    assert _lab_result_status("skipped", "4")[0] is None
    val_inv, reason_inv = _lab_result_status("invalid", "4")
    assert val_inv is None and "intermediate" not in reason_inv.lower()

    assert _lab_result_status("R", "4") == (True, "")
    assert _lab_result_status("Resistant", "4") == (True, "")
    assert _lab_result_status("耐药", "4") == (True, "")
    assert _lab_result_status("S", "1") == (False, "")
    assert _lab_result_status("敏感", "1") == (False, "")
    assert _lab_result_status("I", "2") == (None, "intermediate phenotype skipped")

    assert _phenotype("rejected") == ""
    assert _phenotype("SDD") == ""
    assert _phenotype("invalid") == ""
    assert _phenotype("R") == "resistant"
    assert _phenotype("S") == "susceptible"
    assert _phenotype("I") == "intermediate"


# ---------------------------------------------------------------------------
# W10-S3-6 (P1): BibTeX parser handles literal quote in {...} & braced quote in "..."
# ---------------------------------------------------------------------------


def test_w10_s3_6_bibtex_handles_literal_quotes_in_braced_and_braced_quotes_in_quoted() -> None:
    from bacmap.research.reference_import import parse_bibtex

    r1 = parse_bibtex('@article{k1, title = {12" dish}, year = {2025}}')
    assert len(r1) == 1 and not r1[0].get("_error")
    assert r1[0]["title"] == '12" dish'
    assert r1[0]["year"] == 2025

    r2 = parse_bibtex('@article{k2, title = "A {12"} dish", year = "2025"}')
    assert len(r2) == 1 and not r2[0].get("_error")
    assert '12"' in r2[0]["title"]
    assert r2[0]["year"] == 2025


# ---------------------------------------------------------------------------
# W10-S3-7 (P1): DagStore.ensure_run resets state to 'running' on conflict
# ---------------------------------------------------------------------------


def test_w10_s3_7_dagstore_ensure_run_resets_state_to_running(tmp_path: Path) -> None:
    from bacmap.research.dagstore import DagStore

    with DagStore(tmp_path) as store:
        store.ensure_run("t1", "hash1", 2)
        store.set_run_state("t1", "paused")
        store.ensure_run("t1", "hash1", 2)
        run = store.get_run("t1")
        assert run is not None and run["state"] == "running"


# ---------------------------------------------------------------------------
# W10-S3-8 (P1): advstats R script guards (mixed_logistic ngrps, iptw df<=0, cox NA coefs)
# ---------------------------------------------------------------------------


def test_w10_s3_8_advstats_mixed_iptw_cox_r_script_guards() -> None:
    from bacmap.research.advstats import AnalysisSpec, render_r_script

    mixed = render_r_script(
        AnalysisSpec(
            method="mixed_logistic",
            data_path="/in.csv",
            outcome="y",
            group="ward",
            predictors=["x"],
        )
    )
    assert "ngrps(fit)" in mixed

    iptw = render_r_script(
        AnalysisSpec(
            method="iptw",
            data_path="/in.csv",
            treatment="tr",
            outcome="y",
            confounders=["age"],
        )
    )
    assert "df_iptw <= 0" in iptw

    cox = render_r_script(
        AnalysisSpec(
            method="cox",
            data_path="/in.csv",
            time="days",
            event="died",
            predictors=["tx"],
        )
    )
    assert "any(is.na(fit$coefficients))" in cox


# ---------------------------------------------------------------------------
# W10-S3-9 (P2): numeric_audit catches OR-999, p-0.00001, 999CFU, OR(999)-fold & finite slots
# ---------------------------------------------------------------------------


def test_w10_s3_9_numeric_audit_catches_hyphen_units_and_fold_bypasses() -> None:
    from bacmap.research.numeric_audit import _collect_floats, audit_numbers

    assert audit_numbers("OR-999 and p-0.00001", {}) != []
    assert audit_numbers("detected 999CFU in 500mL", {}) != []
    assert audit_numbers("OR(999)-fold increase", {}) != []
    # Real resistance gene alleles must still be masked
    assert audit_numbers("检出 blaCTX-M-15 和 aac(6')-Ib-cr 基因", {}) == []

    floats: set[float] = set()
    _collect_floats(["nan", "inf", "-inf", "12.5"], floats)
    assert floats == {12.5}


# ---------------------------------------------------------------------------
# W10-S3-10 (P2): hotspot_mining temporal series does not truncate beyond 20 months
# ---------------------------------------------------------------------------


def test_w10_s3_10_hotspot_mining_temporal_does_not_truncate_at_20_months(
    tmp_path: Path,
) -> None:
    from bacmap.research.hotspot_mining import _distribution, summarize_hotspot
    from bacmap.research.hotspots import HotspotStore
    from bacmap.store.strain_index import StrainGenotypeIndex
    from bacmap.store.strain_metadata import StrainMetadataService

    periods = [f"{y}-{m:02d}" for y in (2024, 2025) for m in range(1, 13)]
    full = _distribution(periods, len(periods), limit=None)
    assert len(full) == 24

    home = tmp_path / "home"
    with (
        StrainGenotypeIndex(home / "gom.sqlite") as idx,
        StrainMetadataService(home / "data" / "bacmap.sqlite") as meta,
        HotspotStore(home) as hs,
    ):
        h = hs.create_hotspot("Longitudinal", "d", [], "u")
        q = hs.create_queryer(
            h.hotspot_id,
            "q",
            {"all": [{"field": "species", "op": "eq", "value": "Salmonella enterica"}]},
            actor="u",
        )
        matches = []
        for i, ym in enumerate(periods):
            sid = f"S{i:02d}"
            idx.upsert(strain_id=sid, species="Salmonella enterica")
            meta.upsert(sid, {"isolation_date": f"{ym}-15"})
            matches.append(
                {
                    "match_id": f"m{i:02d}",
                    "hotspot_id": h.hotspot_id,
                    "queryer_id": q.queryer_id,
                    "queryer_version": 1,
                    "subject_id": sid,
                }
            )
        hs.add_matches(matches)
    summary = summarize_hotspot(home, h.hotspot_id, min_matches=1)
    assert len(summary["temporal"]) == 24


# ---------------------------------------------------------------------------
# W10-S3-11 (P2): approve_request does not run 2x2 for logistic & run_plan skips empty USES_RUN
# ---------------------------------------------------------------------------


def test_w10_s3_11_approve_request_logistic_and_run_plan_empty_run_id_edge(
    tmp_path: Path,
) -> None:
    from bacmap.research.service import ResearchObjectService, ResearchRequestService
    from bacmap.research.store import ResearchObjectStore
    from bacmap.store.runs import create_run

    home = tmp_path / "home"
    wf_dir = tmp_path / "wf"
    (wf_dir / "config").mkdir(parents=True)
    (wf_dir / "config" / "config.yaml").write_text("threads: 1\n", encoding="utf-8")
    run = create_run(
        "bacmap",
        wf_dir,
        ["S1", "S2"],
        db_path=home / "runs.sqlite",
    )
    run_id = run.run_id
    req_svc = ResearchRequestService(home)
    req = req_svc.propose_request(
        question="Test logistic",
        analysis="logistic",
        run_ids=[run_id],
        gene="blaKPC",
        test_name="meropenem",
        data_class=2,
        actor="agent",
    )
    approved = req_svc.approve_request(req.request_id, actor="human")
    # Must NOT have silently executed a P1 2x2 association session for analysis="logistic"
    assert approved.session_id == ""

    # run_plan on generic plan with no run_id must NOT write a bogus USES_RUN -> "" edge
    obj_svc = ResearchObjectService(home)
    study = obj_svc.create_study("Generic study", data_class=2, actor="u")
    cohort = obj_svc.create_cohort(
        study.study_id, [{"isolate_id": "S1"}, {"isolate_id": "S2"}], name="c", actor="u"
    )
    obj_svc.freeze_cohort(cohort.cohort_id, actor="u")
    plan = obj_svc.create_plan(
        study.study_id,
        cohort.cohort_id,
        {
            "analysis_type": "association",
            "exposures": [{"kind": "gene", "name": "blaKPC"}],
            "outcomes": [{"test_name": "meropenem"}],
        },
        actor="u",
    )
    obj_svc.freeze_plan(plan.plan_id, actor="u")
    view = obj_svc.run_plan(plan.plan_id, actor="u")
    with ResearchObjectStore(home) as ostore:
        edges = ostore.list_edges("session", view.session.session_id)
    assert not any(
        getattr(e, "edge_type", getattr(e, "kind", "")) == "USES_RUN"
        and not getattr(e, "dst_id", getattr(e, "target_id", ""))
        for e in edges
    )


# ---------------------------------------------------------------------------
# W10-S3-12 (P2): Per-session/per-hotspot artifact confinement & plan spec D4 in claim_max_data_class
# ---------------------------------------------------------------------------


def test_w10_s3_12_artifact_confinement_and_claim_plan_spec_data_class(tmp_path: Path) -> None:
    from bacmap.research.claims import claim_max_data_class
    from bacmap.research.hotspot_report import read_hotspot_report
    from bacmap.research.hotspots import HotspotStore
    from bacmap.research.models import (
        Artifact,
        ArtifactKind,
        ClaimType,
        EvidenceLevel,
        ResearchError,
        ResearchProfile,
        SessionStatus,
    )
    from bacmap.research.service import ResearchObjectService, ResearchService
    from bacmap.research.store import ResearchStore

    home = tmp_path / "home"
    # 1. Cross-session read_artifact must be blocked even if sha256 matches
    other_file = home / "research" / "sess_d4" / "report.md"
    other_file.parent.mkdir(parents=True)
    other_file.write_text("SECRET D4 REPORT", encoding="utf-8")
    other_sha = hashlib.sha256(other_file.read_bytes()).hexdigest()

    with ResearchStore(home) as rstore:
        rstore.create_session(
            session_id="sess_d2",
            run_id="r1",
            gene="blaKPC",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=2,
            created_by="u",
        )
        rstore.put_artifact(
            Artifact(
                session_id="sess_d2",
                kind=ArtifactKind.REPORT,
                path=str(other_file),
                sha256=other_sha,
                created_at="2026-01-01T00:00:00+00:00",
            )
        )
    with pytest.raises(ResearchError) as exc_info:
        ResearchService(home).read_artifact("sess_d2", ArtifactKind.REPORT)
    assert exc_info.value.code == "not_found"

    # 2. Cross-hotspot read_hotspot_report must be blocked
    hs2_file = home / "research" / "hotspots" / "hs_other" / "reports" / "r.md"
    hs2_file.parent.mkdir(parents=True)
    hs2_file.write_text("OTHER HOTSPOT", encoding="utf-8")
    hs2_sha = hashlib.sha256(hs2_file.read_bytes()).hexdigest()
    with HotspotStore(home) as hs:
        h1 = hs.create_hotspot("H1", "d", [], "u")
        rep = hs.add_report("rep1", h1.hotspot_id, "", "all", hs2_sha, str(hs2_file), {}, "u")
    with pytest.raises((KeyError, FileNotFoundError, ValueError)):
        read_hotspot_report(home, h1.hotspot_id, rep.report_id)

    # 3. Claim referencing Plan with D4 metadata exposure under D2 Study must classify as D4
    obj_svc = ResearchObjectService(home)
    study = obj_svc.create_study("D2 study", data_class=2, actor="u")
    cohort = obj_svc.create_cohort(study.study_id, [{"isolate_id": "S1"}], name="c", actor="u")
    obj_svc.freeze_cohort(cohort.cohort_id, actor="u")
    plan = obj_svc.create_plan(
        study.study_id,
        cohort.cohort_id,
        {
            "exposures": [{"kind": "metadata", "name": "diagnosis", "value": "sepsis"}],
            "outcomes": [{"test_name": "meropenem"}],
        },
        actor="u",
    )
    claim = obj_svc.create_claim(
        study.study_id,
        ClaimType.ASSOCIATION,
        "Diagnosis is associated with meropenem resistance",
        EvidenceLevel.E1,
        evidence={"plan_ids": [plan.plan_id]},
        actor="u",
    )
    assert claim_max_data_class(home, claim) == 4
