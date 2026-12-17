"""Regression tests for remaining research statistics/core audit findings."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from bacmap.research import advstats, generic
from bacmap.research.benchmarks import verify_benchmark_dir
from bacmap.research.config import parse_research_config
from bacmap.research.discovery import ExploreBudget, explore_candidates
from bacmap.research.generic import analyze_association
from bacmap.research.models import (
    ClaimStatus,
    CreateSessionRequest,
    ResearchError,
    ResearchProfile,
)
from bacmap.research.numeric_audit import audit_numbers, numeric_tokens
from bacmap.research.regression import load_table
from bacmap.research.service import (
    ResearchObjectService,
    ResearchRequestService,
    ResearchService,
)
from bacmap.research.stats import (
    analyze_amr_association,
    load_lab_phenotypes,
    mantel_haenszel,
)
from bacmap.research.store import research_db_path
from bacmap.store import runs as runs_store
from bacmap.store.genome_object_service import ensure_gom_schema
from bacmap.store.lab_results import LabResultService
from bacmap.store.schema import ensure_data_schema
from bacmap.store.strain_metadata import StrainMetadataService


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def _create_run(home: Path, strains: list[str], run_id: str = "run-1") -> None:
    wf = home / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True, exist_ok=True)
    (wf / "config" / "config.yaml").write_text("threads: 2\n", encoding="utf-8")
    run = runs_store.create_run(
        "bacmap", wf, strains, db_path=home / "runs.sqlite", task_id=f"task-{run_id}"
    )
    with sqlite3.connect(home / "runs.sqlite") as conn:
        conn.execute(
            "UPDATE analysis_runs SET run_id = ? WHERE run_id = ?",
            (run_id, run.run_id),
        )


def _setup_home(tmp_path: Path) -> Path:
    strains = ["S1", "S2", "S3", "S4"]
    _create_run(tmp_path, strains)
    ensure_gom_schema(tmp_path / "gom.sqlite")
    with sqlite3.connect(tmp_path / "gom.sqlite") as conn:
        for sid in ("S1", "S2"):
            conn.execute(
                "INSERT INTO strain_amr_genes (strain_id, gene_name, database)"
                " VALUES (?,?,?)",
                (sid, "blaKPC", "card"),
            )
    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as labs:
        for sid, interp in zip(
            strains, ["R", "S", "R", "S"], strict=True
        ):
            labs.add(sid, "mic", "meropenem", "0.25", interpretation=interp)
    return tmp_path


def _cohort_home(tmp_path: Path) -> tuple[Path, str, str]:
    objects = ResearchObjectService(tmp_path)
    study = objects.create_study("generic", "KPN", 2, "t")
    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1"}, {"isolate_id": "S2"}],
        name="c",
        actor="t",
    )
    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as labs:
        labs.add("S1", "mic", "meropenem", "0.25", interpretation="R")
        labs.add("S2", "mic", "meropenem", "0.25", interpretation="S")
    return tmp_path, study.study_id, cohort.cohort_id


def test_advstats_rejects_reserved_and_invalid_r_identifiers() -> None:
    for bad in ("if", "TRUE", "_gene", ".1", "...", "gene name!"):
        with pytest.raises(ValueError, match="R column name"):
            advstats.AnalysisSpec(
                method="cox",
                data_path="/input/d.csv",
                time="t",
                event="e",
                predictors=[bad],
            )
    # Syntactically valid R names remain accepted.
    spec = advstats.AnalysisSpec(
        method="cox",
        data_path="/input/d.csv",
        time="t",
        event="e",
        predictors=[".gene", "gene_1"],
    )
    assert spec.predictors == [".gene", "gene_1"]


def test_advstats_matching_outcome_check_and_iptw_balance_diagnostics() -> None:
    matching = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="matching",
            data_path="/input/d.csv",
            treatment="tx",
            outcome="y",
            confounders=["age"],
        )
    )
    assert "outcome column must be 0/1" in matching

    iptw = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="iptw",
            data_path="/input/d.csv",
            treatment="tx",
            outcome="y",
            confounders=["age"],
        )
    )
    assert iptw.count("weightit(") == 1
    assert "psd <-" not in iptw
    assert "bal <-" not in iptw
    assert "summary(w1)" in iptw
    assert "balance_summary" in iptw


def test_numeric_audit_signed_exponent_leading_dot_and_headings() -> None:
    assert numeric_tokens("p=1.23e-5, delta=-0.45, cut=.75") == [
        "1.23e-5",
        "-0.45",
        ".75",
    ]
    # Hyphenated names (blaCTX-M-15) are not data numbers; ASCII ranges keep both ends.
    assert numeric_tokens("range 1.20-8.00 and gene blaCTX-M-15") == ["1.20", "8.00"]
    assert numeric_tokens("## 章节 999 结果\n## 1 方法\n### 1.1 数据") == ["999"]
    assert audit_numbers("p=1.23e-5", {"p": 1.23e-5}) == []
    assert audit_numbers("delta=-0.45, cut=.75", {"delta": -0.45, "cut": 0.75}) == []
    assert audit_numbers("p=1.23e-5", {}) == ["1.23e-5"]


def test_config_rejects_wrongly_typed_security_values() -> None:
    with pytest.raises(ValueError, match="boolean"):
        parse_research_config(
            {"research": {"env": {"allow_network": "false"}}}
        )
    with pytest.raises(ValueError, match="string"):
        parse_research_config({"research": {"env": {"proxy": 3128}}})
    with pytest.raises(ValueError, match="string"):
        parse_research_config(
            {"research": {"approval": {"code_review": 1}}}
        )
    with pytest.raises(ValueError, match=r"unknown research\.approval\.code_review"):
        parse_research_config({"research": {"approval": {"code_review": ""}}})
    defaults = parse_research_config({})
    assert defaults.env.allow_network is False
    assert defaults.env.proxy == ""
    assert defaults.approval.code_review == "always"


def test_discovery_budget_counts_only_tested_cases_and_reports_max_tests() -> None:
    invalid = {"exposure": "", "outcome": "y", "table": [1, 1, 1, 1]}
    valid = [
        {"exposure": "a", "outcome": "y", "table": [5, 1, 1, 5]},
        {"exposure": "b", "outcome": "y", "table": [5, 1, 1, 5]},
        {"exposure": "c", "outcome": "y", "table": [5, 1, 1, 5]},
    ]
    out = explore_candidates(
        "study",
        [invalid, *valid],
        ExploreBudget(max_tests=2, min_n=1, max_q=1.0),
    )
    assert out["n_tested"] == 2
    assert out["stopped_reason"] == "max_tests"

    exact = explore_candidates(
        "study",
        [invalid, valid[0], valid[1]],
        ExploreBudget(max_tests=2, min_n=1, max_q=1.0),
    )
    assert exact["n_tested"] == 2


def test_load_table_rejects_nonbinary_and_nonfinite_values(tmp_path: Path) -> None:
    table = tmp_path / "cohort.csv"
    table.write_text(
        "x,y\n"
        "1,0\n"
        "2,0.4\n"
        "3,1.9\n"
        "4,inf\n"
        "5,nan\n"
        "nan,1\n"
        "6,1\n",
        encoding="utf-8",
    )
    rows, outcomes, dropped = load_table(table, "y", ["x"])
    assert rows == [[1.0], [6.0]]
    assert outcomes == [0, 1]
    assert dropped == 5


def test_verify_benchmark_rejects_absolute_manifest_path(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"files": {"/etc/passwd": {"sha256": "0" * 64}}}),
        encoding="utf-8",
    )
    out = verify_benchmark_dir(tmp_path)
    assert out["ok"] is False
    assert out["checks"][0]["error"] == "unsafe manifest path"


def test_generic_missing_gom_and_metadata_are_unknown_not_negative(
    tmp_path: Path,
) -> None:
    home, _study_id, cohort_id = _cohort_home(tmp_path)
    request = SimpleNamespace(cohort_id="")
    missing_gom = analyze_association(
        home,
        {
            "cohort_id": cohort_id,
            "exposures": ["blaKPC"],
            "outcomes": ["meropenem"],
        },
        request,
    )
    assert missing_gom.rows[0].n == 0
    assert all(value == 0 for value in missing_gom.rows[0].table.values())
    assert any("gom.sqlite" in message for message in missing_gom.diagnostics)

    missing_meta = analyze_association(
        home,
        {
            "cohort_id": cohort_id,
            "exposures": [
                {
                    "kind": "metadata",
                    "name": "sample_source",
                    "value": "clinical",
                }
            ],
            "outcomes": ["meropenem"],
        },
        request,
    )
    assert missing_meta.rows[0].n == 0
    assert all(value == 0 for value in missing_meta.rows[0].table.values())
    assert any(
        "strain_metadata.sample_source" in message
        for message in missing_meta.diagnostics
    )


def test_generic_unknown_cohort_is_research_error(tmp_path: Path) -> None:
    with pytest.raises(ResearchError) as excinfo:
        analyze_association(
            tmp_path,
            {
                "cohort_id": "cohort-missing",
                "exposures": ["blaKPC"],
                "outcomes": ["meropenem"],
            },
            SimpleNamespace(cohort_id=""),
        )
    assert excinfo.value.code == "not_found"


def test_generic_metadata_loader_runs_once_for_multiple_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _study_id, cohort_id = _cohort_home(tmp_path)
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as meta:
        meta.upsert("S1", {"sample_source": "clinical"})
        meta.upsert("S2", {"sample_source": "food"})
    with LabResultService(home / "data" / "bacmap.sqlite") as labs:
        labs.add("S1", "mic", "ciprofloxacin", "0.25", interpretation="R")
        labs.add("S2", "mic", "ciprofloxacin", "0.25", interpretation="S")

    calls = {"metadata": 0, "outcomes": 0}
    original_meta = generic._load_metadata_values
    original_outcomes = generic._load_outcomes

    def counted_meta(
        home_arg: Path,
        refs: list[dict],
        field: str,
        diagnostics: list[str] | None = None,
    ) -> list[str | None]:
        calls["metadata"] += 1
        return original_meta(home_arg, refs, field, diagnostics)

    def counted_outcomes(
        home_arg: Path,
        refs: list[dict],
        test_name: str,
        diagnostics: list[str] | None = None,
    ) -> list[bool | None]:
        calls["outcomes"] += 1
        return original_outcomes(home_arg, refs, test_name, diagnostics)

    monkeypatch.setattr(generic, "_load_metadata_values", counted_meta)
    monkeypatch.setattr(generic, "_load_outcomes", counted_outcomes)
    result = analyze_association(
        home,
        {
            "cohort_id": cohort_id,
            "exposures": [
                {
                    "kind": "metadata",
                    "name": "sample_source",
                    "value": "clinical",
                }
            ],
            "outcomes": ["meropenem", "ciprofloxacin"],
        },
        SimpleNamespace(cohort_id=""),
    )
    assert calls == {"metadata": 1, "outcomes": 2}
    assert len(result.rows) == 2
    assert all(row.exposure == "sample_source=clinical" for row in result.rows)
    assert all(row.n == 2 for row in result.rows)


def test_shared_phenotype_loader_newest_wins_without_older_fallback(
    tmp_path: Path,
) -> None:
    db = tmp_path / "data" / "bacmap.sqlite"
    ensure_data_schema(db)
    rows = [
        ("s1-old", "S1", "R", "2026-01-01T00:00:00+00:00"),
        ("s1-new", "S1", "I", "2026-01-02T00:00:00+00:00"),
        ("s2-first", "S2", "R", "2026-01-03T00:00:00+00:00"),
        ("s2-second", "S2", "I", "2026-01-03T00:00:00+00:00"),
        ("s3-new", "S3", "R", "2026-01-04T00:00:00+00:00"),
        ("s3-old", "S3", "S", "2026-01-01T00:00:00+00:00"),
    ]
    with sqlite3.connect(db) as conn:
        for row_id, sid, interp, created_at in rows:
            conn.execute(
                "INSERT INTO lab_results"
                " (id, strain_id, category, test_name, result, interpretation, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (row_id, sid, "mic", "meropenem", "0.25", interp, created_at),
            )
    statuses, diagnostics = load_lab_phenotypes(
        tmp_path, "meropenem", [["S1"], ["S2"], ["S3"], ["S4"]]
    )
    assert statuses == [None, None, True, None]
    assert any("S1: intermediate phenotype skipped" in msg for msg in diagnostics)
    assert any("S2: intermediate phenotype skipped" in msg for msg in diagnostics)


def test_stats_newest_intermediate_excludes_strain(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    with LabResultService(home / "data" / "bacmap.sqlite") as labs:
        labs.add("S1", "mic", "meropenem", "0.25", interpretation="I")
    stat = analyze_amr_association(home, "run-1", "blaKPC", "meropenem")
    assert stat.n == 3
    assert any("intermediate" in message for message in stat.diagnostics)


def test_mantel_haenszel_n_is_uncorrected_observed_count() -> None:
    out = mantel_haenszel([(0, 5, 5, 10)])
    assert out["n"] == 20
    assert any("0.5 correction" in message for message in out["diagnostics"])
    with_empty = mantel_haenszel([(0, 0, 0, 0), (0, 5, 5, 10)])
    assert with_empty["n"] == 20


def test_attach_two_custom_figures_keeps_both_artifacts(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    service = ResearchService(home)
    view = service.create_session(
        CreateSessionRequest(
            run_id="run-1", gene="blaKPC", test_name="meropenem"
        ),
        actor="t",
    )
    sid = view.session.session_id
    out1 = tmp_path / "custom-one.svg"
    out1.write_text(
        "<svg xmlns='http://www.w3.org/2000/svg' width='10' height='10'><title>one</title></svg>",
        encoding="utf-8",
    )
    out2 = tmp_path / "custom-two.svg"
    out2.write_text(
        "<svg xmlns='http://www.w3.org/2000/svg' width='10' height='10'><title>two</title></svg>",
        encoding="utf-8",
    )
    first = service.attach_figure(sid, out1, actor="t")
    second = service.attach_figure(sid, out2, actor="t")
    assert first.output != second.output
    assert Path(first.output).is_file() and Path(second.output).is_file()
    manifests = list((home / "research" / sid).glob("figure_custom_*.manifest.json"))
    assert len(manifests) == 2
    artifacts = service.get_session(sid).artifacts
    assert sum(a.kind.value == "figure_custom" for a in artifacts) == 2
    assert sum(a.kind.value == "figure_manifest" for a in artifacts) == 2
    ledger = service.ledger(sid)
    assert sum(entry["event"] == "figure.attached" for entry in ledger) == 2


def test_claim_from_open_test_session_and_challenged_approval_rejected(
    tmp_path: Path,
) -> None:
    home = _setup_home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("claim gate", "KPN", 2, "t")
    open_view = ResearchService(home).create_session(
        CreateSessionRequest(
            run_id="run-1",
            gene="blaKPC",
            test_name="meropenem",
            profile=ResearchProfile.OPEN_TEST,
            study_id=study.study_id,
        ),
        actor="t",
    )
    with pytest.raises(ResearchError, match=r"open-test|TEST/UNVERIFIED"):
        objects.claim_from_session(
            open_view.session.session_id, "blaKPC is associated", "E2", "t"
        )

    claim = objects.create_claim(
        study.study_id,
        "association",
        "blaKPC is associated with meropenem resistance",
        "E2",
        {},
        "t",
    )
    challenged = objects.review_claim(claim.claim_id, "challenge", "check", "r")
    assert challenged.status is ClaimStatus.CHALLENGED
    with pytest.raises(ResearchError, match="challenged"):
        objects.review_claim(claim.claim_id, "approve", "approve", "r")


def test_cohort_validation_rejects_empty_duplicates_and_missing_runs(
    tmp_path: Path,
) -> None:
    home = _setup_home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("cohort validation", "KPN", 2, "t")
    with pytest.raises(ResearchError, match="at least one member"):
        objects.create_cohort(study.study_id, [], name="empty", actor="t")
    with pytest.raises(ResearchError, match="duplicate isolate_id"):
        objects.create_cohort(
            study.study_id,
            [{"isolate_id": "S1"}, {"isolate_id": "S1"}],
            name="dups",
            actor="t",
        )
    with pytest.raises(ResearchError, match="duplicate dataset_id"):
        objects.create_cohort(
            study.study_id,
            [
                {"isolate_id": "S1", "dataset_id": "D1"},
                {"isolate_id": "S2", "dataset_id": "D1"},
            ],
            name="dups",
            actor="t",
        )
    with pytest.raises(ResearchError, match="missing run"):
        objects.create_cohort(
            study.study_id,
            [{"isolate_id": "S1", "run_id": "missing-run"}],
            name="missing",
            actor="t",
        )

    valid = objects.create_cohort(
        study.study_id, [{"isolate_id": "S1"}], name="valid", actor="t"
    )
    with sqlite3.connect(research_db_path(home)) as conn:
        conn.execute(
            "UPDATE cohorts SET members_json = ? WHERE cohort_id = ?",
            (json.dumps([{"isolate_id": "S1", "run_id": "missing-run"}]), valid.cohort_id),
        )
    with pytest.raises(ResearchError, match="missing run"):
        objects.freeze_cohort(valid.cohort_id, "t")


def test_run_plan_rejects_spec_cohort_mismatch_and_tampered_hash(
    tmp_path: Path,
) -> None:
    home = _setup_home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("plan execution", "KPN", 2, "t")
    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="cohort",
        actor="t",
    )
    objects.freeze_cohort(cohort.cohort_id, "t")
    mismatch = objects.create_plan(
        study.study_id,
        cohort.cohort_id,
        {
            "cohort_id": "cohort-other",
            "exposures": ["blaKPC"],
            "outcomes": ["meropenem"],
        },
        "t",
    )
    objects.freeze_plan(mismatch.plan_id, "t")
    with pytest.raises(ResearchError, match="does not match plan cohort"):
        objects.run_plan(mismatch.plan_id, "t")

    plan = objects.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"exposures": ["blaKPC"], "outcomes": ["meropenem"]},
        "t",
    )
    objects.freeze_plan(plan.plan_id, "t")
    with sqlite3.connect(research_db_path(home)) as conn:
        conn.execute(
            "UPDATE analysis_plans SET spec_json = ? WHERE plan_id = ?",
            (json.dumps({"exposures": ["blaNDM"], "outcomes": ["meropenem"]}), plan.plan_id),
        )
    with pytest.raises(ResearchError, match="hash does not match"):
        objects.run_plan(plan.plan_id, "t")


def _approve_spec_request(home: Path) -> str:
    service = ResearchRequestService(home)
    request = service.propose_request(
        "Does blaKPC associate with meropenem?",
        pathogen_scope="KPN",
        run_ids=["run-1"],
        gene="blaKPC",
        test_name="meropenem",
        actor="agent",
    )
    return request.request_id


def test_approve_request_executes_generic_plan_spec(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    service = ResearchRequestService(home)
    request = service.propose_request(
        "Generic plan approval",
        pathogen_scope="KPN",
        run_ids=["run-1"],
        plan_spec={
            "exposures": ["blaKPC"],
            "outcomes": ["meropenem"],
        },
        actor="agent",
    )
    reviewed = service.approve_request(request.request_id, actor="web")
    assert reviewed.plan_id
    assert reviewed.session_id
    view = ResearchService(home).get_session(reviewed.session_id)
    assert view.result is not None
    assert view.result.rows
    assert view.result.rows[0].exposure == "blaKPC"
    assert view.session.plan_id == reviewed.plan_id


def test_approve_request_rolls_back_all_rows_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _setup_home(tmp_path)
    service = ResearchRequestService(home)
    request_id = _approve_spec_request(home)

    def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("mid-approval failure")

    monkeypatch.setattr(ResearchService, "create_session", boom)
    with pytest.raises(RuntimeError, match="mid-approval"):
        service.approve_request(request_id, actor="web")
    tables = ("studies", "cohorts", "analysis_plans", "analysis_sessions")
    with sqlite3.connect(research_db_path(home)) as conn:
        for table in tables:
            count = conn.execute(
                "SELECT COUNT(*) FROM " + table  # noqa: S608 — test table whitelist
            ).fetchone()[0]
            assert count == 0, table
        status = conn.execute(
            "SELECT status FROM research_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()[0]
    assert status == "proposed"


def test_approve_request_double_approval_rejected(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    service = ResearchRequestService(home)
    request_id = _approve_spec_request(home)
    first = service.approve_request(request_id, actor="web")
    assert first.status.value == "approved"
    with pytest.raises(ResearchError, match="already approved"):
        service.approve_request(request_id, actor="web")
    with sqlite3.connect(research_db_path(home)) as conn:
        count = conn.execute("SELECT COUNT(*) FROM analysis_sessions").fetchone()[0]
    assert count == 1


def test_concurrent_approve_request_has_single_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _setup_home(tmp_path)
    service = ResearchRequestService(home)
    request_id = _approve_spec_request(home)
    original = ResearchService.create_session
    started = threading.Event()
    release = threading.Event()

    def slow_create(self: ResearchService, *args: object, **kwargs: object) -> object:
        started.set()
        release.wait(3.0)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ResearchService, "create_session", slow_create)
    results: list[object] = []

    def worker() -> None:
        try:
            results.append(service.approve_request(request_id, actor="web"))
        except Exception as exc:
            results.append(exc)

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert started.wait(3.0)
    second.start()
    time.sleep(0.1)
    release.set()
    first.join(5.0)
    second.join(5.0)
    assert len(results) == 2
    successes = [r for r in results if not isinstance(r, Exception)]
    failures = [r for r in results if isinstance(r, Exception)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], ResearchError)
    assert failures[0].code == "conflict"
    with sqlite3.connect(research_db_path(home)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM analysis_sessions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM studies").fetchone()[0] == 1
