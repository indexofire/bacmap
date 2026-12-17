"""Phase-0 research state/evidence invariants (P0/P1 state, scope, integrity)."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from bacmap.research import reporting
from bacmap.research.claim_export import (
    export_claim_evidence,
    read_claim_export,
)
from bacmap.research.claims import validate_claim
from bacmap.research.models import (
    ClaimStatus,
    ClaimType,
    CreateSessionRequest,
    EvidenceLevel,
    FigureDraftStatus,
    ResearchError,
    ResearchProfile,
    SessionStatus,
)
from bacmap.research.packages import ResearchPackageService
from bacmap.research.service import (
    ResearchObjectService,
    ResearchService,
)
from bacmap.research.store import (
    ResearchObjectStore,
    ResearchStore,
    research_db_path,
)
from bacmap.store import runs as runs_store
from bacmap.store.genome_object_service import ensure_gom_schema
from bacmap.store.lab_results import LabResultService


@pytest.fixture(autouse=True)
def _no_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def _run(home: Path, strains: list[str], run_id: str) -> None:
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


def _home(tmp_path: Path) -> Path:
    _run(tmp_path, ["S1", "S2", "S3", "S4"], "run-1")
    _run(tmp_path, ["T1", "T2"], "run-2")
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
            ["S1", "S2", "S3", "S4"], ["R", "S", "R", "S"], strict=True
        ):
            labs.add(sid, "mic", "meropenem", "0.25", interpretation=interp)
    return tmp_path


def _generic_request(
    study_id: str = "",
    cohort_id: str = "",
    *,
    spec: dict | None = None,
) -> CreateSessionRequest:
    effective_spec = {
        "exposures": ["blaKPC"],
        "outcomes": ["meropenem"],
    }
    if spec:
        effective_spec.update(spec)
    return CreateSessionRequest(
        analysis_type="association",
        study_id=study_id,
        cohort_id=cohort_id,
        spec=effective_spec,
    )


def _p1_request(
    run_id: str = "run-1",
    *,
    study_id: str = "",
    cohort_id: str = "",
    plan_id: str = "",
    profile: ResearchProfile = ResearchProfile.RESEARCH,
) -> CreateSessionRequest:
    return CreateSessionRequest(
        run_id=run_id,
        gene="blaKPC",
        test_name="meropenem",
        profile=profile,
        study_id=study_id,
        cohort_id=cohort_id,
        plan_id=plan_id,
    )


# ---------------------------------------------------------------------------
# P0 effective scope / data class
# ---------------------------------------------------------------------------


def test_effective_scope_rejects_cross_study_spec_cohort_and_missing_links(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study_d2 = objects.create_study("D2 study", "KPN", 2, "t")
    study_d4 = objects.create_study("D4 study", "KPN", 4, "t")
    cohort_d4 = objects.create_cohort(
        study_d4.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="d4",
        actor="t",
    )
    service = ResearchService(home)
    with pytest.raises(ResearchError) as exc:
        service.create_session(
            _generic_request(
                study_d2.study_id,
                spec={"cohort_id": cohort_d4.cohort_id},
            ),
            actor="t",
        )
    assert exc.value.code == "validation_error"
    assert "does not belong to study" in exc.value.message

    with pytest.raises(ResearchError) as missing_cohort:
        service.create_session(
            _generic_request(
                study_d2.study_id,
                spec={"cohort_id": "cohort-missing"},
            ),
            actor="t",
        )
    assert missing_cohort.value.code == "not_found"
    with pytest.raises(ResearchError) as missing_plan:
        service.create_session(
            _p1_request(study_id=study_d2.study_id, plan_id="plan-missing"),
            actor="t",
        )
    assert missing_plan.value.code == "not_found"

    # sensitive metadata cannot be analysed under a D2 study
    cohort_d2 = objects.create_cohort(
        study_d2.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="d2",
        actor="t",
    )
    with pytest.raises(ResearchError, match="data_class"):
        service.create_session(
            _generic_request(
                study_d2.study_id,
                spec={
                    "cohort_id": cohort_d2.cohort_id,
                    "exposures": [
                        {"kind": "metadata", "name": "city", "value": "x"}
                    ],
                },
            ),
            actor="t",
        )


def test_scope_infers_d3_d4_and_persists_cohort_plan_edges(tmp_path: Path) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    # D4 cohort in spec without study_id inherits D4 and cannot be packaged.
    study_d4 = objects.create_study("D4 scope", "KPN", 4, "t")
    cohort_d4 = objects.create_cohort(
        study_d4.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="d4",
        actor="t",
    )
    view_d4 = ResearchService(home).create_session(
        _generic_request(spec={"cohort_id": cohort_d4.cohort_id}),
        actor="t",
    )
    assert view_d4.session.data_class == 4
    assert view_d4.session.study_id == study_d4.study_id
    assert view_d4.session.cohort_id == cohort_d4.cohort_id
    with ResearchObjectStore(home) as store:
        edge_types = {
            edge.edge_type for edge in store.list_edges_for_id(view_d4.session.session_id)
        }
    assert {"PART_OF", "USES_COHORT"} <= edge_types
    with pytest.raises(ValueError, match="exceeds D2"):
        reporting.build_submission_package(
            home, study_d4.study_id, tmp_path / "out-d4"
        )

    # D2 generic via spec.cohort_id persists cohort and USES_COHORT edge.
    study_d2 = objects.create_study("D2 spec cohort", "KPN", 2, "t")
    cohort_d2 = objects.create_cohort(
        study_d2.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="d2",
        actor="t",
    )
    view_d2 = ResearchService(home).create_session(
        _generic_request(
            study_d2.study_id, spec={"cohort_id": cohort_d2.cohort_id}
        ),
        actor="t",
    )
    assert view_d2.session.cohort_id == cohort_d2.cohort_id
    with ResearchObjectStore(home) as store:
        edges = store.list_edges_for_id(view_d2.session.session_id)
    assert any(
        edge.edge_type == "USES_COHORT"
        and edge.dst_type == "cohort"
        and edge.dst_id == cohort_d2.cohort_id
        for edge in edges
    )

    # D3 plan_id alone infers study/cohort and persists all objects + edges.
    study_d3 = objects.create_study("D3 plan scope", "KPN", 3, "t")
    cohort_d3 = objects.create_cohort(
        study_d3.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="d3",
        actor="t",
    )
    objects.freeze_cohort(cohort_d3.cohort_id, "t")
    plan_d3 = objects.create_plan(
        study_d3.study_id,
        cohort_d3.cohort_id,
        {"run_id": "run-1", "gene": "blaKPC", "test_name": "meropenem"},
        "t",
    )
    objects.freeze_plan(plan_d3.plan_id, "t")
    view_plan = ResearchService(home).create_session(
        _p1_request(plan_id=plan_d3.plan_id), actor="t"
    )
    assert view_plan.session.data_class == 3
    assert view_plan.session.study_id == study_d3.study_id
    assert view_plan.session.cohort_id == cohort_d3.cohort_id
    assert view_plan.session.plan_id == plan_d3.plan_id
    with ResearchObjectStore(home) as store:
        edges = store.list_edges_for_id(view_plan.session.session_id)
    assert {
        edge.edge_type for edge in edges
    } >= {"USES_COHORT", "GENERATED_BY", "PART_OF"}


# ---------------------------------------------------------------------------
# Claim evidence / type gates
# ---------------------------------------------------------------------------


def test_claim_evidence_rejects_cross_study_open_test_and_missing_refs(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("claim evidence", "KPN", 2, "t")
    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="c",
        actor="t",
    )
    service = ResearchService(home)
    open_view = service.create_session(
        _p1_request(
            study_id=study.study_id,
            cohort_id=cohort.cohort_id,
            profile=ResearchProfile.OPEN_TEST,
        ),
        actor="t",
    )
    research_view = service.create_session(
        _p1_request(study_id=study.study_id, cohort_id=cohort.cohort_id),
        actor="t",
    )
    assert research_view.session.status is SessionStatus.REVIEW_REQUIRED
    with pytest.raises(ResearchError, match="review"):
        objects.claim_from_session(
            research_view.session.session_id, "blaKPC is associated", "E2", "t"
        )
    service.review_session(research_view.session.session_id, actor="r")
    objects.claim_from_session(
        research_view.session.session_id, "blaKPC is associated", "E2", "t"
    )

    with pytest.raises(ResearchError, match=r"open-test|TEST/UNVERIFIED"):
        objects.create_claim(
            study.study_id,
            "observation",
            "open test observation",
            "E0",
            {"session_id": open_view.session.session_id},
            "t",
        )
    other = objects.create_study("other study", "KPN", 2, "t")
    with pytest.raises(ResearchError, match="belongs to study"):
        objects.create_claim(
            other.study_id,
            "observation",
            "cross study",
            "E0",
            {"session_id": research_view.session.session_id},
            "t",
        )
    with pytest.raises(ResearchError, match="does not exist"):
        objects.create_claim(
            study.study_id,
            "observation",
            "missing report",
            "E0",
            {"report_id": "hreport-missing"},
            "t",
        )
    with pytest.raises(ResearchError, match="does not exist"):
        objects.create_claim(
            study.study_id,
            "observation",
            "missing run",
            "E0",
            {"run_id": "run-missing"},
            "t",
        )


def test_claim_type_gates_require_verified_objects_and_g1_revalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("type gates", "KPN", 2, "t")
    causal = objects.create_claim(
        study.study_id,
        "causal",
        "blaKPC causes resistance",
        "E3",
        {"design": "experimental"},
        "t",
    )
    with pytest.raises(ResearchError, match=r"experimental|design"):
        objects.review_claim(causal.claim_id, "approve", "", "r")
    mechanism = objects.create_claim(
        study.study_id,
        "mechanism",
        "blaKPC mediates resistance",
        "E4",
        {"functional": True},
        "t",
    )
    with pytest.raises(ResearchError, match="functional"):
        objects.review_claim(mechanism.claim_id, "approve", "", "r")

    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": f"S{i}", "run_id": "run-1"} for i in range(1, 5)],
        name="c",
        actor="t",
    )
    objects.freeze_cohort(cohort.cohort_id, "t")
    plan = objects.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"run_id": "run-1", "gene": "blaKPC", "test_name": "meropenem"},
        "t",
    )
    objects.freeze_plan(plan.plan_id, "t")
    experiment = objects.record_experiment(
        plan.plan_id, "success", ["run-1"], {"n": 4}, actor="t"
    )
    real_causal = objects.create_claim(
        study.study_id,
        "causal",
        "blaKPC causes resistance",
        "E3",
        {"experiment_id": experiment.experiment_id},
        "t",
    )
    assert objects.review_claim(real_causal.claim_id, "approve", "", "r").status is (
        ClaimStatus.APPROVED_FOR_EXPORT
    )

    # G1 revalidates SUPPORTED claims too after debug bypass is closed.
    debug_study = objects.create_study("debug claim", "KPN", 2, "t")
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: True)
    weak = objects.create_claim(
        debug_study.study_id,
        "association",
        "gene is associated",
        "E1",
        {},
        "t",
    )
    assert objects.review_claim(weak.claim_id, "support", "", "r").status is (
        ClaimStatus.SUPPORTED
    )
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    assert validate_claim  # keep import used
    readiness = objects.publication_readiness(debug_study.study_id)
    g1 = next(gate for gate in readiness["gates"] if gate["id"] == "G1")
    assert g1["ok"] is False
    assert any("E2" in blocker for blocker in g1["blockers"])


# ---------------------------------------------------------------------------
# P0/P1 export / package integrity
# ---------------------------------------------------------------------------


def test_claim_context_export_and_package_block_d4_and_missing_evidence(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("integrity", "KPN", 2, "t")
    with ResearchStore(home) as research:
        research.create_session(
            session_id="rs-d4",
            run_id="run-1",
            gene="g",
            test_name="t",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=4,
            created_by="t",
            payload={"note": "legacy D4"},
        )
    with ResearchObjectStore(home) as store:
        forged = store.create_claim(
            study.study_id,
            ClaimType.OBSERVATION,
            "D4 evidence",
            EvidenceLevel.E0,
            {"session_id": "rs-d4"},
            "t",
        )
    with pytest.raises(ResearchError, match=r"D4|exceeds D2"):
        objects.claim_context(forged.claim_id)
    with pytest.raises(ResearchError, match=r"D4|exceeds D2"):
        export_claim_evidence(home, forged.claim_id, actor="t")
    with pytest.raises(ValueError, match="exceeds D2"):
        reporting.build_submission_package(home, study.study_id, tmp_path / "out-d4")

    missing_study = objects.create_study("missing evidence study", "KPN", 2, "t")
    with ResearchObjectStore(home) as store:
        missing = store.create_claim(
            missing_study.study_id,
            ClaimType.OBSERVATION,
            "missing evidence",
            EvidenceLevel.E0,
            {"session_id": "rs-missing", "report_id": "hreport-missing"},
            "t",
        )
    context = objects.claim_context(missing.claim_id)
    assert context["missing_evidence"]
    assert any("rs-missing" in item for item in context["missing_evidence"])
    payload = export_claim_evidence(home, missing.claim_id, actor="t")
    assert payload["missing_evidence"]
    package = reporting.build_submission_package(
        home, missing_study.study_id, tmp_path / "out-missing"
    )
    assert any("missing evidence" in blocker for blocker in package.blockers)


def test_claim_export_and_package_hashes_and_nonpersistent_build(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("package integrity", "KPN", 2, "t")
    claim = objects.create_claim(
        study.study_id, "observation", "observed", "E0", {}, "t"
    )
    payload = export_claim_evidence(home, claim.claim_id, actor="t")
    export_path = Path(payload["path"])
    assert export_path.is_file()
    export_path.write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        read_claim_export(home, claim.claim_id, payload["export_id"])

    exporter = ResearchPackageService(home)
    record = exporter.build(study.study_id, actor="web")
    manifest_path = Path(record.path) / "submission_manifest.json"
    assert manifest_path.is_file()
    manifest_path.write_text("{\"tampered\": true}", encoding="utf-8")
    with pytest.raises(ValueError, match="manifest sha256 mismatch"):
        exporter.load_manifest(record)
    with pytest.raises(ValueError, match="manifest sha256 mismatch"):
        exporter.zip_path(record)

    # Outside package root rejected.
    from bacmap.research.models import SubmissionPackageRecord

    outside = tmp_path / "outside-package"
    outside.mkdir()
    fake = SubmissionPackageRecord(
        package_id="pkg-outside",
        study_id=study.study_id,
        path=str(outside),
        created_at="2026-01-01T00:00:00+00:00",
        created_by="web",
        manifest_sha256="0" * 64,
    )
    with pytest.raises(ValueError, match="outside the packages root"):
        exporter.load_manifest(fake)

    # Reporting package build is read-only (no claim exports / ledger writes).
    before_exports = _table_count(home, "research_claim_exports")
    before_ledger = _table_count(home, "research_ledger")
    reporting.build_submission_package(home, study.study_id, tmp_path / "pkg-a")
    reporting.build_submission_package(home, study.study_id, tmp_path / "pkg-b")
    assert _table_count(home, "research_claim_exports") == before_exports
    assert _table_count(home, "research_ledger") == before_ledger


def _table_count(home: Path, table: str) -> int:
    with sqlite3.connect(research_db_path(home)) as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM " + table  # noqa: S608 — fixed test table
            ).fetchone()[0]
        )


def test_package_build_and_publication_do_not_truncate_claims_or_sessions(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("unbounded package", "KPN", 2, "t")
    with ResearchObjectStore(home) as store:
        for index in range(105):
            store.create_claim(
                study.study_id,
                ClaimType.OBSERVATION,
                f"observed {index}",
                EvidenceLevel.E0,
                {},
                "t",
            )
    with ResearchStore(home) as research:
        for index in range(205):
            research.create_session(
                session_id=f"rs-bulk-{index:03d}",
                run_id="run-1",
                gene="g",
                test_name="t",
                profile=ResearchProfile.RESEARCH,
                status=SessionStatus.REVIEWED,
                data_class=2,
                created_by="t",
                study_id=study.study_id,
                payload={},
            )
    record = ResearchPackageService(home).build(study.study_id, actor="web")
    manifest = ResearchPackageService(home).load_manifest(record)
    claim_entries = [
        item for item in manifest["files"] if item["kind"] == "claim_evidence"
    ]
    assert len(claim_entries) == 105
    rows = json.loads(
        (Path(record.path) / "supplementary" / "claims.json").read_text(
            encoding="utf-8"
        )
    )
    assert len(rows) == 105


# ---------------------------------------------------------------------------
# State transitions / CAS / terminal states
# ---------------------------------------------------------------------------


def test_concurrent_claim_review_and_cohort_freeze_have_single_winner(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("cas", "KPN", 2, "t")
    claim = objects.create_claim(
        study.study_id, "association", "gene is associated", "E2", {}, "t"
    )
    barrier = threading.Barrier(2)
    results: list[object] = []

    def review(decision: str) -> None:
        barrier.wait(timeout=5)
        try:
            results.append(
                objects.review_claim(claim.claim_id, decision, "", "r")
            )
        except Exception as exc:
            results.append(exc)

    threads = [
        threading.Thread(target=review, args=("approve",)),
        threading.Thread(target=review, args=("reject",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert sum(not isinstance(item, Exception) for item in results) == 1
    failures = [item for item in results if isinstance(item, Exception)]
    assert len(failures) == 1
    assert isinstance(failures[0], ResearchError)
    assert failures[0].code == "conflict"
    with ResearchObjectStore(home) as store:
        final = store.get_claim(claim.claim_id)
        ledger = store.list_ledger("claim", claim.claim_id, limit=None)
    assert final.status in {ClaimStatus.APPROVED_FOR_EXPORT, ClaimStatus.REJECTED}
    review_events = [
        row for row in ledger if row["event"] in {"claim.approve", "claim.reject"}
    ]
    assert len(review_events) == 1
    expected_event = {
        ClaimStatus.APPROVED_FOR_EXPORT: "claim.approve",
        ClaimStatus.REJECTED: "claim.reject",
    }[final.status]
    assert review_events[0]["event"] == expected_event

    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="freeze-cas",
        actor="t",
    )
    barrier = threading.Barrier(2)
    freeze_results: list[object] = []

    def freeze() -> None:
        barrier.wait(timeout=5)
        try:
            freeze_results.append(objects.freeze_cohort(cohort.cohort_id, "r"))
        except Exception as exc:
            freeze_results.append(exc)

    threads = [threading.Thread(target=freeze), threading.Thread(target=freeze)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert sum(not isinstance(item, Exception) for item in freeze_results) == 1
    with ResearchObjectStore(home) as store:
        ledger = store.list_ledger("cohort", cohort.cohort_id, limit=None)
    assert sum(row["event"] == "cohort.frozen" for row in ledger) == 1


def test_terminal_claim_plan_draft_and_signed_checklist_states(
    tmp_path: Path,
) -> None:
    from bacmap.research.checklist import ChecklistService
    from bacmap.research.models import ChecklistOverride, ChecklistReviewStatus
    from bacmap.research.references import ReferenceService

    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("terminal", "KPN", 2, "t")
    claim = objects.create_claim(
        study.study_id, "observation", "observed", "E0", {}, "t"
    )
    rejected = objects.review_claim(claim.claim_id, "reject", "no", "r")
    assert rejected.status is ClaimStatus.REJECTED
    with pytest.raises(ResearchError, match="terminal"):
        objects.review_claim(claim.claim_id, "support", "", "r")
    references = ReferenceService(home)
    reference = references.add_reference(title="Ref", actor="t")
    with pytest.raises(ValueError, match="citations are locked"):
        references.link_to_claim(claim.claim_id, reference["reference_id"], actor="t")

    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="c",
        actor="t",
    )
    objects.freeze_cohort(cohort.cohort_id, "t")
    plan = objects.create_plan(study.study_id, cohort.cohort_id, {"x": 1}, "t")
    objects.freeze_plan(plan.plan_id, "t")
    with pytest.raises(ResearchError, match="only draft plans"):
        objects.update_plan(plan.plan_id, {"x": 2}, actor="t")

    service = ResearchService(home)
    view = service.create_session(_p1_request(), actor="t")
    draft_path = tmp_path / "draft.svg"
    draft_path.write_text(
        "<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8"
    )
    final_draft = service.create_draft(
        view.session.session_id, draft_path, actor="t"
    )
    service.finalize_draft(final_draft.draft_id, actor="t")
    assert service.get_draft(final_draft.draft_id).status is FigureDraftStatus.FINAL
    with pytest.raises(ResearchError, match="already final"):
        service.reject_draft(final_draft.draft_id, actor="t")
    with pytest.raises(ResearchError, match="already final"):
        service.add_draft_feedback(final_draft.draft_id, "late", actor="t")
    rejected_draft = service.create_draft(
        view.session.session_id, draft_path, actor="t"
    )
    service.reject_draft(rejected_draft.draft_id, actor="t")
    with pytest.raises(ResearchError, match="already rejected"):
        service.finalize_draft(rejected_draft.draft_id, actor="t")
    with pytest.raises(ResearchError, match="already rejected"):
        service.add_draft_feedback(rejected_draft.draft_id, "late", actor="t")

    checklists = ChecklistService(home)
    base = checklists.base(study.study_id)
    overrides = [
        ChecklistOverride(item_id=item.item_id, status="partial")
        for item in base.items
    ]
    signed = checklists.sign(study.study_id, overrides, actor="reviewer")
    assert signed.status is ChecklistReviewStatus.SIGNED
    with pytest.raises(ValueError, match="signed"):
        checklists.save(study.study_id, overrides, actor="web")
    checklists.reset(study.study_id, actor="web")
    saved = checklists.save(study.study_id, overrides, actor="web")
    assert saved.status is ChecklistReviewStatus.DRAFT


# ---------------------------------------------------------------------------
# Execution / freeze gates
# ---------------------------------------------------------------------------


def test_cohort_member_mismatch_and_run_plan_scope_gates(tmp_path: Path) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("execution", "KPN", 2, "t")
    with pytest.raises(ResearchError, match=r"mismatch|run"):
        objects.create_cohort(
            study.study_id,
            [{"isolate_id": "NOPE", "run_id": "run-1"}],
            name="bad",
            actor="t",
        )
    partial = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="partial",
        actor="t",
    )
    objects.freeze_cohort(partial.cohort_id, "t")
    plan = objects.create_plan(
        study.study_id,
        partial.cohort_id,
        {"run_id": "run-1", "gene": "blaKPC", "test_name": "meropenem"},
        "t",
    )
    objects.freeze_plan(plan.plan_id, "t")
    with pytest.raises(ResearchError, match=r"outside.*cohort|cohort.*snapshot"):
        objects.run_plan(plan.plan_id, "t")

    with pytest.raises(ResearchError, match="no such run"):
        objects.record_experiment(plan.plan_id, "success", ["run-missing"], actor="t")
    with pytest.raises(ResearchError, match="outside plan cohort"):
        objects.record_experiment(plan.plan_id, "success", ["run-2"], actor="t")

    # Tampered cohort members cannot be re-frozen silently.
    tampered = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="tampered",
        actor="t",
    )
    with sqlite3.connect(research_db_path(home)) as conn:
        conn.execute(
            "UPDATE cohorts SET members_json = ? WHERE cohort_id = ?",
            (
                json.dumps([{"isolate_id": "T1", "run_id": "run-1"}]),
                tampered.cohort_id,
            ),
        )
    with pytest.raises(ResearchError, match=r"mismatch|run"):
        objects.freeze_cohort(tampered.cohort_id, "t")

    # Zero-row reviewed session cannot produce a claim.
    zero_study = objects.create_study("zero-row", "KPN", 2, "t")
    zero_cohort = objects.create_cohort(
        zero_study.study_id,
        [{"isolate_id": "T1", "run_id": "run-2"}],
        name="zero",
        actor="t",
    )
    zero_view = ResearchService(home).create_session(
        _p1_request(
            "run-2",
            study_id=zero_study.study_id,
            cohort_id=zero_cohort.cohort_id,
        ),
        actor="t",
    )
    assert zero_view.stat is not None and zero_view.stat.n == 0
    ResearchService(home).review_session(zero_view.session.session_id, actor="r")
    with pytest.raises(ResearchError, match="no analyzable evidence"):
        objects.claim_from_session(
            zero_view.session.session_id, "blaKPC is associated", "E2", "t"
        )
    with pytest.raises(ResearchError, match="no analyzable evidence"):
        objects.create_claim(
            zero_study.study_id,
            "observation",
            "zero evidence",
            "E0",
            {"session_id": zero_view.session.session_id},
            "t",
        )


def test_valid_execution_readiness_and_tampered_plan_hash_gates(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("valid flow", "KPN", 2, "t")
    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": f"S{i}", "run_id": "run-1"} for i in range(1, 5)],
        name="all",
        actor="t",
    )
    objects.freeze_cohort(cohort.cohort_id, "t")
    plan = objects.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"run_id": "run-1", "gene": "blaKPC", "test_name": "meropenem"},
        "t",
    )
    objects.freeze_plan(plan.plan_id, "t")
    view = objects.run_plan(plan.plan_id, "t")
    assert view.session.plan_id == plan.plan_id
    assert view.session.cohort_id == cohort.cohort_id
    objects.record_experiment(plan.plan_id, "success", ["run-1"], {"n": 4}, actor="t")
    ResearchService(home).review_session(view.session.session_id, actor="r")
    claim = objects.claim_from_session(
        view.session.session_id, "blaKPC is associated with meropenem", "E2", "t"
    )
    objects.review_claim(claim.claim_id, "approve", "ok", "r")
    readiness = objects.publication_readiness(study.study_id)
    assert readiness["ready"] is True, readiness

    # Tampering frozen plan spec without updating plan_hash fails G0 and G3.
    with sqlite3.connect(research_db_path(home)) as conn:
        conn.execute(
            "UPDATE analysis_plans SET spec_json = ? WHERE plan_id = ?",
            (
                json.dumps(
                    {
                        "run_id": "run-1",
                        "gene": "blaNDM",
                        "test_name": "meropenem",
                    }
                ),
                plan.plan_id,
            ),
        )
    tampered = objects.publication_readiness(study.study_id)
    gates = {gate["id"]: gate for gate in tampered["gates"]}
    assert gates["G0"]["ok"] is False
    assert gates["G3"]["ok"] is False


def test_g3_requires_linked_session_and_reports_missing_runs(tmp_path: Path) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study = objects.create_study("g3", "KPN", 2, "t")
    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": f"S{i}", "run_id": "run-1"} for i in range(1, 5)],
        name="all",
        actor="t",
    )
    objects.freeze_cohort(cohort.cohort_id, "t")
    plan = objects.create_plan(
        study.study_id,
        cohort.cohort_id,
        {"run_id": "run-1", "gene": "blaKPC", "test_name": "meropenem"},
        "t",
    )
    objects.freeze_plan(plan.plan_id, "t")
    objects.record_experiment(plan.plan_id, "success", ["run-1"], {"n": 4}, actor="t")
    claim = objects.create_claim(
        study.study_id, "observation", "observed", "E0", {}, "t"
    )
    objects.review_claim(claim.claim_id, "approve", "ok", "r")
    gates = {
        gate["id"]: gate
        for gate in objects.publication_readiness(study.study_id)["gates"]
    }
    assert gates["G3"]["ok"] is False
    assert any("linked research session" in b for b in gates["G3"]["blockers"])

    # Forged experiment referencing a missing run is rejected by G3.
    with sqlite3.connect(research_db_path(home)) as conn:
        conn.execute(
            "UPDATE experiments SET run_ids_json = ? WHERE plan_id = ?",
            (json.dumps(["run-missing"]), plan.plan_id),
        )
    gates = {
        gate["id"]: gate
        for gate in objects.publication_readiness(study.study_id)["gates"]
    }
    assert gates["G3"]["ok"] is False
    assert any("missing run" in b for b in gates["G3"]["blockers"])


def test_hotspot_claim_ownership_and_tampered_report_hash(
    research_home: Path,
) -> None:
    from bacmap.research.hotspot_report import generate_hotspot_report
    from bacmap.research.hotspots import HotspotService

    home = research_home
    hotspots = HotspotService(home)
    hotspot = hotspots.create_hotspot("hotspot claim", "q", ["AMR"], actor="t")
    hotspots.create_queryer(
        hotspot.hotspot_id,
        "NDM",
        {
            "all": [
                {
                    "field": "amr_gene",
                    "op": "contains_any",
                    "value": ["blaNDM"],
                }
            ]
        },
        actor="t",
    )
    report = generate_hotspot_report(home, hotspot.hotspot_id, actor="t")
    promoted = hotspots.promote(hotspot.hotspot_id, create_plan=False, actor="t")
    promoted_study_id = promoted["study"]["study_id"]
    objects = ResearchObjectService(home)
    other_study = objects.create_study("other hotspot study", "KPN", 2, "t")
    with pytest.raises(ResearchError, match=r"promotion study|promoted to study"):
        hotspots.create_claim_draft(
            hotspot.hotspot_id,
            study_id=other_study.study_id,
            claim_type="observation",
            wording="wrong study",
            actor="t",
        )
    claim = hotspots.create_claim_draft(
        hotspot.hotspot_id,
        study_id=promoted_study_id,
        claim_type="observation",
        wording="owned claim",
        actor="t",
    )
    Path(report["path"]).write_text("tampered report", encoding="utf-8")
    with pytest.raises(ResearchError, match="sha256 mismatch"):
        objects.claim_context(claim.claim_id)


def test_overlapping_runs_are_deduplicated_in_generic_scope(tmp_path: Path) -> None:
    home = _home(tmp_path)
    _run(home, ["S1", "S2"], "run-3")
    service = ResearchService(home)
    view = service.create_session(
        CreateSessionRequest(
            analysis_type="association",
            spec={
                "run_ids": ["run-1", "run-3"],
                "exposures": ["blaKPC"],
                "outcomes": ["meropenem"],
            },
            profile=ResearchProfile.RESEARCH,
        ),
        actor="t",
    )
    assert view.result is not None
    assert view.result.scope["n_members"] == 4
    assert view.result.scope["n_duplicates"] == 2
    assert any("duplicate member" in d for d in view.result.diagnostics)
    assert view.result.rows[0].n == 4


def test_package_recursively_blocks_forged_d2_session_pointing_at_d4_cohort(
    tmp_path: Path,
) -> None:
    home = _home(tmp_path)
    objects = ResearchObjectService(home)
    study_d2 = objects.create_study("D2 packaging", "KPN", 2, "t")
    study_d4 = objects.create_study("D4 hidden", "KPN", 4, "t")
    cohort_d4 = objects.create_cohort(
        study_d4.study_id,
        [{"isolate_id": "S1", "run_id": "run-1"}],
        name="d4",
        actor="t",
    )
    with ResearchStore(home) as research:
        research.create_session(
            session_id="rs-forged-d2",
            run_id="run-1",
            gene="g",
            test_name="t",
            profile=ResearchProfile.RESEARCH,
            status=SessionStatus.REVIEWED,
            data_class=2,
            created_by="t",
            study_id=study_d2.study_id,
            cohort_id=cohort_d4.cohort_id,
            payload={},
        )
    with pytest.raises(ValueError, match="exceeds D2"):
        reporting.build_submission_package(
            home, study_d2.study_id, tmp_path / "out-forged"
        )
    gates = {
        gate["id"]: gate
        for gate in objects.publication_readiness(study_d2.study_id)["gates"]
    }
    assert gates["G2"]["ok"] is False
