"""Pure SQLite row-to-model mappers for ``research.sqlite`` entities."""

from __future__ import annotations

import json
import sqlite3

from bacmap.research.models import (
    AnalysisPlan,
    AnalysisRecord,
    AnalysisSession,
    ChecklistOverride,
    ChecklistReview,
    ChecklistReviewStatus,
    Claim,
    ClaimExport,
    ClaimReferenceLink,
    ClaimStatus,
    ClaimType,
    Cohort,
    CohortMember,
    CohortStatus,
    EvidenceEdge,
    EvidenceLevel,
    Experiment,
    ExperimentStatus,
    FigureDraft,
    FigureDraftStatus,
    PlanStatus,
    Reference,
    ResearchProfile,
    ResearchRequest,
    ResearchRequestStatus,
    SessionStatus,
    Study,
    StudyStatus,
    SubmissionPackageRecord,
)


def _row_to_session(row: sqlite3.Row) -> AnalysisSession:
    payload = json.loads(row["payload_json"])
    return AnalysisSession(
        session_id=row["session_id"],
        run_id=row["run_id"],
        gene=row["gene"],
        test_name=row["test_name"],
        analysis_type=str(payload.get("analysis_type", "association")),
        spec=dict(payload.get("spec") or {}),
        run_ids=[str(item) for item in (payload.get("run_ids") or [])],
        profile=ResearchProfile(row["profile"]),
        status=SessionStatus(row["status"]),
        data_class=int(row["data_class"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        label=row["label"],
        study_id=row["study_id"],
        cohort_id=row["cohort_id"],
        plan_id=row["plan_id"],
        note=str(payload.get("note", "")),
        payload=payload,
    )


def _row_to_study(row: sqlite3.Row) -> Study:
    return Study(
        study_id=row["study_id"],
        question=row["question"],
        pathogen_scope=row["pathogen_scope"],
        data_class=int(row["data_class"]),
        status=StudyStatus(row["status"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_cohort(row: sqlite3.Row) -> Cohort:
    return Cohort(
        cohort_id=row["cohort_id"],
        study_id=row["study_id"],
        name=row["name"],
        rules=json.loads(row["rules_json"]),
        members=[CohortMember(**m) for m in json.loads(row["members_json"])],
        snapshot_hash=row["snapshot_hash"],
        status=CohortStatus(row["status"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_plan(row: sqlite3.Row) -> AnalysisPlan:
    return AnalysisPlan(
        plan_id=row["plan_id"],
        study_id=row["study_id"],
        cohort_id=row["cohort_id"],
        spec=json.loads(row["spec_json"]),
        plan_hash=row["plan_hash"],
        status=PlanStatus(row["status"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_reference(row: sqlite3.Row) -> Reference:
    return Reference(
        reference_id=str(row["reference_id"]),
        doi=str(row["doi"] or ""),
        pmid=str(row["pmid"] or ""),
        title=str(row["title"]),
        authors=str(row["authors"] or ""),
        journal=str(row["journal"] or ""),
        year=int(row["year"]) if row["year"] is not None else None,
        abstract=str(row["abstract"] or ""),
        url=str(row["url"] or ""),
        source=str(row["source"] or "manual"),
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_claim_reference(row: sqlite3.Row) -> ClaimReferenceLink:
    return ClaimReferenceLink(
        claim_id=str(row["claim_id"]),
        reference_id=str(row["reference_id"]),
        role=str(row["role"] or "supporting"),
        added_by=str(row["added_by"] or ""),
        added_at=str(row["added_at"]),
    )


def _row_to_claim_export(row: sqlite3.Row) -> ClaimExport:
    return ClaimExport(
        export_id=str(row["export_id"]),
        claim_id=str(row["claim_id"]),
        sha256=str(row["sha256"]),
        path=str(row["path"]),
        format=str(row["format"] or "markdown"),
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
    )


def _row_to_claim(row: sqlite3.Row) -> Claim:
    return Claim(
        claim_id=row["claim_id"],
        study_id=row["study_id"],
        claim_type=ClaimType(row["claim_type"]),
        wording=row["wording"],
        evidence_level=EvidenceLevel(row["evidence_level"]),
        status=ClaimStatus(row["status"]),
        evidence=json.loads(row["evidence_json"]),
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
        message=row["message"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_experiment(row: sqlite3.Row) -> Experiment:
    return Experiment(
        experiment_id=row["experiment_id"],
        study_id=row["study_id"],
        plan_id=row["plan_id"],
        plan_hash=row["plan_hash"],
        status=ExperimentStatus(row["status"]),
        run_ids=list(json.loads(row["run_ids_json"])),
        outcome=json.loads(row["outcome_json"]),
        deviation=row["deviation"],
        created_by=row["created_by"],
        created_at=row["created_at"],
    )


def _row_to_request(row: sqlite3.Row) -> ResearchRequest:
    return ResearchRequest(
        request_id=row["request_id"],
        question=row["question"],
        pathogen_scope=row["pathogen_scope"],
        data_class=int(row["data_class"]),
        run_ids=list(json.loads(row["run_ids_json"])),
        gene=row["gene"],
        test_name=row["test_name"],
        analysis=row["analysis"],
        members=list(json.loads(row["members_json"])),
        plan_spec=dict(json.loads(row["plan_spec_json"])),
        note=row["note"],
        status=ResearchRequestStatus(row["status"]),
        proposed_by=row["proposed_by"],
        created_at=row["created_at"],
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
        review_note=row["review_note"],
        study_id=row["study_id"],
        cohort_id=row["cohort_id"],
        plan_id=row["plan_id"],
        session_id=row["session_id"],
    )


def _row_to_draft(row: sqlite3.Row) -> FigureDraft:
    return FigureDraft(
        draft_id=row["draft_id"],
        session_id=row["session_id"],
        path=row["path"],
        sha256=row["sha256"],
        note=row["note"],
        feedback=row["feedback"],
        status=FigureDraftStatus(row["status"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
    )


def _row_to_package(row: sqlite3.Row) -> SubmissionPackageRecord:
    return SubmissionPackageRecord(
        package_id=row["package_id"],
        study_id=row["study_id"],
        path=row["path"],
        created_at=row["created_at"],
        created_by=row["created_by"],
        label=row["label"],
        manifest_sha256=row["manifest_sha256"],
        n_files=int(row["n_files"]),
        blockers=list(json.loads(row["blockers_json"])),
    )


def _row_to_checklist_review(row: sqlite3.Row) -> ChecklistReview:
    raw = json.loads(row["overrides_json"])
    overrides = [ChecklistOverride.model_validate(item) for item in raw]
    return ChecklistReview(
        study_id=row["study_id"],
        overrides=overrides,
        status=ChecklistReviewStatus(row["status"]),
        reviewed_by=row["reviewed_by"],
        reviewed_at=row["reviewed_at"],
        note=row["note"],
        updated_at=row["updated_at"],
    )


def _row_to_edge(row: sqlite3.Row) -> EvidenceEdge:
    return EvidenceEdge(
        edge_id=row["edge_id"],
        src_type=row["src_type"],
        src_id=row["src_id"],
        edge_type=row["edge_type"],
        dst_type=row["dst_type"],
        dst_id=row["dst_id"],
        reason=row["reason"],
        created_by=row["created_by"],
        created_at=row["created_at"],
    )


def _row_to_analysis(row: sqlite3.Row) -> AnalysisRecord:
    return AnalysisRecord(
        analysis_id=row["analysis_id"],
        study_id=row["study_id"],
        analysis_type=row["analysis_type"],
        title=row["title"],
        input_paths=list(json.loads(row["input_paths_json"])),
        input_sha256=dict(json.loads(row["input_sha256_json"])),
        params=dict(json.loads(row["params_json"])),
        result=dict(json.loads(row["result_json"])),
        result_sha256=row["result_sha256"],
        note=row["note"],
        created_by=row["created_by"],
        created_at=row["created_at"],
    )
