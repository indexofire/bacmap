"""Wave 7 Batch 7D regression tests: Research engine, stats, phylo, DAG & references."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pytest

from bacmap.research import (
    advstats,
    claims,
    dagstore,
    figures,
    hotspot_mining,
    numeric_audit,
    phylo,
    reference_format,
    reference_import,
    regression,
)
from bacmap.research.dag import DagNode, ResearchDag
from bacmap.research.models import (
    Claim,
    ClaimType,
    CreateSessionRequest,
    EvidenceLevel,
    ResearchProfile,
)
from bacmap.research.references import ReferenceService
from bacmap.research.service import ResearchError, ResearchService
from bacmap.store import runs
from bacmap.store.genome_object_service import ensure_gom_schema
from bacmap.store.lab_results import LabResultService
from bacmap.tasks.engine import dag_engine


def _make_research_home(home: Path) -> tuple[Path, str]:
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True)
    (wf / "config" / "config.yaml").write_text("threads: 2\n", encoding="utf-8")
    strains = [f"S{i:02d}" for i in range(8)]
    run = runs.create_run(
        "bacmap", wf, strains, db_path=home / "runs.sqlite", task_id="task-1"
    )
    with sqlite3.connect(home / "runs.sqlite") as conn:
        conn.execute(
            "UPDATE analysis_runs SET run_id = ? WHERE run_id = ?",
            ("run-1", run.run_id),
        )
    ensure_gom_schema(home / "gom.sqlite")
    with sqlite3.connect(home / "gom.sqlite") as conn:
        for i, sid in enumerate(strains):
            if i < 4:
                conn.execute(
                    "INSERT INTO strain_amr_genes (strain_id, gene_name, database)"
                    " VALUES (?,?,?)",
                    (sid, "blaKPC-33", "card"),
                )
    with LabResultService(home / "data" / "bacmap.sqlite") as svc:
        for i, sid in enumerate(strains):
            svc.add(
                sid,
                "mic",
                "meropenem",
                "0.25",
                interpretation="R" if i < 3 else "S",
            )
    view = ResearchService(home).create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC-33",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
        ),
        actor="tester",
    )
    return home, view.session.session_id


def test_attach_figure_and_create_draft_confine_paths_and_validate_draft(
    tmp_path: Path,
) -> None:
    home, session_id = _make_research_home(tmp_path / "home")
    outside_svg = tmp_path / "outside.svg"
    outside_svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")

    svc = ResearchService(home)
    with pytest.raises(ResearchError, match="bacmap home"):
        svc.attach_figure(session_id, outside_svg)
    with pytest.raises(ResearchError, match="bacmap home"):
        svc.create_draft(session_id, outside_svg)

    # Inside home, an SVG draft with <script> XSS payload must fail figure_checks validation.
    xss_svg = home / "xss.svg"
    xss_svg.write_text(
        "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
        encoding="utf-8",
    )
    with pytest.raises(ResearchError, match=r"quality gate|script|validation"):
        svc.create_draft(session_id, xss_svg)


def test_dag_code_approval_rejects_modified_dag_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    dag1 = ResearchDag(
        data_class=3,
        nodes=[
            DagNode(
                id="s1",
                op="script.python@1.0",
                params={"code": "print('safe')"},
            )
        ],
    )
    dag2 = ResearchDag(
        data_class=3,
        nodes=[
            DagNode(
                id="s1",
                op="script.python@1.0",
                params={"code": "print('evil')"},
            )
        ],
    )
    # First run enters awaiting_approval and records dag1.plan_hash() in dag_runs.
    res1 = dag_engine.run_dag(
        {"home": str(home), "task_id": "t-code", "dag": dag1.model_dump(mode="json")}
    )
    assert res1["status"] == "AWAITING_APPROVAL"

    # Simulate approval recorded for task t-code.
    tasks_db = home / "tasks.sqlite"
    with sqlite3.connect(tasks_db) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS approvals"
            " (task_id TEXT, decision TEXT, approver TEXT, signature TEXT)"
        )
        conn.execute(
            "INSERT INTO approvals (task_id, decision, approver, signature)"
            " VALUES ('t-code', 'approve', 'alice', 'sig')"
        )

    # Mutating the DAG payload after approval MUST be rejected instead of running evil code!
    res2 = dag_engine.run_dag(
        {"home": str(home), "task_id": "t-code", "dag": dag2.model_dump(mode="json")}
    )
    assert res2["status"] == "FAILED"
    assert "hash" in res2["message"].lower() or "approval" in res2["message"].lower()


def test_phylo_render_iqtree_command_does_not_split_threads_flag(tmp_path: Path) -> None:
    aln = tmp_path / "aln.fa"
    aln.write_text(">t1\nACGTACGT\n>t2\nACGAACGT\n>t3\nACCTACGT\n>t4\nACGTACCT\n")
    profile = phylo.profile_alignment(aln)
    plan = phylo.recommend_plan(profile, "ml")
    cmd = phylo.render_iqtree_command(plan, aln, "run", profile=profile)
    t_idx = cmd.index("-T")
    assert cmd[t_idx + 1] == "AUTO"
    b_idx = cmd.index("-B")
    assert cmd[b_idx + 1] == str(plan.bootstrap)


def test_dag_put_artifact_refreshes_detached_producer(tmp_path: Path) -> None:
    with dagstore.DagStore(tmp_path) as store:
        store.ensure_run("t1", "h1", 2)
        store.mark_running("t1", "n1", "op@1.0")
        aid1 = store.put_artifact(
            type_="Table", value={"rows": [1]}, task_id="t1", node_id="n1", data_class=2
        )
        store.mark_succeeded("t1", "n1", {"out": aid1}, cache_hit=False)
        # Changing t1's DAG hash detaches producer_task to ''.
        store.ensure_run("t1", "h1-changed", 2)

        # Second task produces identical content-addressed artifact and reclaims ownership.
        store.ensure_run("t2", "h2", 2)
        store.mark_running("t2", "n2", "op@1.0")
        aid2 = store.put_artifact(
            type_="Table", value={"rows": [1]}, task_id="t2", node_id="n2", data_class=2
        )
        assert aid2 == aid1

        row = store._conn.execute(
            "SELECT producer_task, producer_node FROM dag_artifacts WHERE artifact_id = ?",
            (aid1,),
        ).fetchone()
        assert row is not None
        assert row["producer_task"] == "t2"
        assert row["producer_node"] == "n2"


def test_fit_logistic_handles_large_scale_predictors_accurately() -> None:
    rng = np.random.default_rng(42)
    n = 400
    # Huge-scale predictor (e.g. genome size ~5e6) causes ill-conditioned raw X^T W X.
    x_raw = rng.normal(5_000_000.0, 50_000.0, size=n)
    z = (x_raw - 5_000_000.0) / 50_000.0
    probs = 1.0 / (1.0 + np.exp(-(0.2 + 1.5 * z)))
    y = (rng.uniform(0, 1, size=n) < probs).astype(int).tolist()

    res_scaled = regression.fit_logistic([[float(v)] for v in z], y, ["z"])
    res_raw = regression.fit_logistic([[float(v)] for v in x_raw], y, ["genome_size"])

    assert res_raw.converged is True
    assert all(se > 0 for se in res_raw.std_errors)
    # Rescaled slope & SE should match the standardized model closely.
    assert res_raw.coefficients[1] * 50_000.0 == pytest.approx(
        res_scaled.coefficients[1], rel=1e-3
    )
    assert res_raw.std_errors[1] * 50_000.0 == pytest.approx(
        res_scaled.std_errors[1], rel=1e-3
    )


def test_numeric_audit_detects_comma_numbers_unit_suffix_and_paren_digits() -> None:
    tokens_comma = numeric_audit.numeric_tokens("共纳入 1,234 株菌株，总长 5,120,000.5 bp")
    assert "1234" in tokens_comma or "1,234" in tokens_comma
    assert "5120000.5" in tokens_comma or "5,120,000.5" in tokens_comma

    tokens_unit = numeric_audit.numeric_tokens("MIC 为 512mg/L，测序深度 99x")
    assert "512" in tokens_unit
    assert "99" in tokens_unit

    tokens_paren = numeric_audit.numeric_tokens("OR(999) 且 n(5000)，基因 aac(6')-Ib-cr")
    assert "999" in tokens_paren
    assert "5000" in tokens_paren
    assert "6" not in tokens_paren


def test_validate_claim_approve_rejects_d3_d4_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _sid = _make_research_home(tmp_path / "home")
    from bacmap.research.store import ResearchObjectStore

    with ResearchObjectStore(home) as store:
        study = store.create_study("S1", "KPN", 2, "tester")
    claim = Claim(
        claim_id="cl-1",
        study_id=study.study_id,
        claim_type=ClaimType.OBSERVATION,
        evidence_level=EvidenceLevel.E1,
        wording="Observed resistant strains.",
        evidence={},
    )
    monkeypatch.setattr(claims, "claim_max_data_class", lambda _h, _c: 3)
    with pytest.raises(ValueError, match=r"D3|D4|data_class|ADR-16"):
        claims.validate_claim(claim, "approve", home=home)


def test_advstats_identifier_rejects_leading_digit_and_fixes_matching_iptw_scripts() -> None:
    assert advstats._valid_identifier("1col") is False
    assert advstats._valid_identifier("col1") is True

    iptw_spec = advstats.AnalysisSpec(
        method="iptw",
        data_path="/input/ds/data.csv",
        treatment="treat",
        outcome="res",
        confounders=["age"],
    )
    iptw_r = advstats.render_r_script(iptw_spec)
    assert "!is.na(w1$weights)" in iptw_r
    assert "w_valid" in iptw_r or "w1$weights[!is.na(w1$weights)]" in iptw_r

    match_spec = advstats.AnalysisSpec(
        method="matching",
        data_path="/input/ds/data.csv",
        treatment="treat",
        outcome="res",
        confounders=["age"],
    )
    match_r = advstats.render_r_script(match_spec)
    assert 'rownames(tab) != "distance"' in match_r
    assert "if (length(vals) == 0) NA_real_" in match_r


def test_references_conflicting_doi_pmid_bibtex_escape_concat_and_ris_pm_order(
    tmp_path: Path,
) -> None:
    svc = ReferenceService(tmp_path)
    svc.add_reference(
        title="Paper A", doi="10.1000/aaa", pmid="12345678", actor="tester"
    )
    # Matching DOI with a DIFFERENT existing PMID must raise ValueError instead of silently deduplicating.
    with pytest.raises(ValueError, match="conflicting"):
        svc.add_reference(
            title="Paper A conflict", doi="10.1000/aaa", pmid="87654321", actor="tester"
        )

    # _bibtex_verbatim must escape backslashes as well as braces.
    escaped = reference_format._bibtex_verbatim(r"10.1000/a\b{c}")
    assert r"\\" in escaped or r"\textbackslash{}" in escaped

    # BibTeX `#` string concatenation support.
    bib = (
        '@article{k1,\n'
        '  title = "Part One" # " " # "Part Two",\n'
        '  author = {Alice Smith},\n'
        '  year = 2025\n'
        '}\n'
    )
    parsed_bib = reference_import.parse_bibtex(bib)
    assert len(parsed_bib) == 1
    assert parsed_bib[0]["title"] == "Part One Part Two"

    # RIS prefers PM over AN when both are present.
    ris = (
        "TY  - JOUR\n"
        "TI  - Study Title\n"
        "AN  - 11111111\n"
        "PM  - 99999999\n"
        "ER  -\n"
    )
    parsed_ris = reference_import.parse_ris(ris)
    assert len(parsed_ris) == 1
    assert parsed_ris[0]["pmid"] == "99999999"


def test_submission_package_preserves_distinct_artifacts_without_collision(
    tmp_path: Path,
) -> None:
    from bacmap.research.models import Artifact, ArtifactKind
    from bacmap.research.reporting import build_submission_package
    from bacmap.research.service import ResearchObjectService

    home, _sid = _make_research_home(tmp_path / "home")
    svc = ResearchService(home)
    osvc = ResearchObjectService(home)
    study = osvc.create_study("Study Collide", "KPN", 2, "tester")
    view2 = svc.create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC-33",
            test_name="meropenem",
            profile=ResearchProfile.RESEARCH,
            study_id=study.study_id,
        ),
        actor="tester",
    )
    sid2 = view2.session.session_id
    sdir = home / "research" / sid2
    sub1 = sdir / "a"
    sub2 = sdir / "b"
    sub1.mkdir(parents=True)
    sub2.mkdir(parents=True)
    f1 = sub1 / "fig.svg"
    f2 = sub2 / "fig.svg"
    f1.write_text("<svg id='1'/>", encoding="utf-8")
    f2.write_text("<svg id='2'/>", encoding="utf-8")

    with svc._store() as store:
        for f in (f1, f2):
            store.put_artifact(
                Artifact(
                    session_id=sid2,
                    kind=ArtifactKind.FIGURE_CUSTOM,
                    path=str(f),
                    sha256=figures.sha256_file(f),
                    created_at="2026-01-01T00:00:00+00:00",
                )
            )

    pkg = build_submission_package(home, study.study_id, tmp_path / "pkg")
    fig_files = [f for f in pkg.files if f.kind == "figure_custom"]
    assert len(fig_files) == 2
    assert len({f.path for f in fig_files}) == 2
    assert {Path(f.path).read_text(encoding="utf-8") for f in fig_files} == {
        "<svg id='1'/>",
        "<svg id='2'/>",
    }


def test_attach_figure_selects_canonical_spec_by_kind(tmp_path: Path) -> None:
    home, sid = _make_research_home(tmp_path / "home")
    svc = ResearchService(home)
    view = svc.get_session(sid)
    assert view.stat is not None
    forest_spec = figures.build_forest_spec(view.session, view.stat)
    spec_file = home / "forest_spec.json"
    figures.write_spec(forest_spec, spec_file)
    out_svg = home / "forest.svg"
    out_svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")

    art = svc.attach_figure(sid, out_svg, spec_path=spec_file, renderer="agent-script")
    assert art.figure_id == forest_spec.figure_id


def test_hotspot_mining_recognizes_chinese_ast_and_promote_returns_frozen_cohort(
    tmp_path: Path,
) -> None:
    from bacmap.research.hotspots import QuerySubject

    subjects = [
        QuerySubject(
            strain_id="S1",
            species="Salmonella",
            amr_genes=["blaKPC"],
            labs=[{"test_name": "meropenem", "interpretation": "耐药", "result": "16"}],
        ),
        QuerySubject(
            strain_id="S2",
            species="Salmonella",
            labs=[{"test_name": "meropenem", "interpretation": "敏感", "result": "0.25"}],
        ),
        QuerySubject(
            strain_id="S3",
            species="Salmonella",
            labs=[{"test_name": "meropenem", "interpretation": "中介", "result": "2"}],
        ),
    ]
    lab_rows = hotspot_mining._lab_tests(subjects)
    assert len(lab_rows) == 1
    assert lab_rows[0]["resistant"] == 1
    assert lab_rows[0]["susceptible"] == 1
    assert lab_rows[0]["intermediate"] == 1

    # Also confirm hotspots.py assigns the returned frozen cohort object on promote.
    hotspots_src = (
        Path(__file__).resolve().parents[2] / "src/bacmap/research/hotspots.py"
    ).read_text(encoding="utf-8")
    assert "cohort = service.freeze_cohort(cohort.cohort_id, actor)" in hotspots_src
