"""Evidence, citation, claim, experiment, request, package, checklist, and analysis store mixin."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from bacmap.research._store_migrations import _now, research_transaction
from bacmap.research._store_rows import (
    _row_to_analysis,
    _row_to_checklist_review,
    _row_to_claim,
    _row_to_claim_export,
    _row_to_claim_reference,
    _row_to_edge,
    _row_to_experiment,
    _row_to_package,
    _row_to_reference,
    _row_to_request,
    _row_to_session,
)
from bacmap.research.models import (
    AnalysisRecord,
    AnalysisSession,
    ChecklistReview,
    ChecklistReviewStatus,
    Claim,
    ClaimExport,
    ClaimReferenceLink,
    ClaimStatus,
    ClaimType,
    EvidenceEdge,
    EvidenceLevel,
    Experiment,
    ExperimentStatus,
    Reference,
    ResearchRequest,
    ResearchRequestStatus,
    Study,
    SubmissionPackageRecord,
)


class _ResearchObjectStoreBase:
    """Typed base contract shared by ``ResearchObjectStore`` and its domain mixins."""

    home: Path
    db: Path
    _conn: sqlite3.Connection
    _owns_conn: bool

    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        raise NotImplementedError

    def get_study(self, study_id: str) -> Study:
        raise NotImplementedError

    def _ledger(
        self,
        object_type: str,
        object_id: str,
        event: str,
        actor: str,
        payload: dict[str, Any],
    ) -> None:
        raise NotImplementedError


class _ResearchEvidenceStoreMixin(_ResearchObjectStoreBase):
    """Persistence methods for claims, references, edges, experiments, requests, deliverables."""

    def add_claim_export(
        self,
        export_id: str,
        claim_id: str,
        sha256: str,
        path: str,
        actor: str,
    ) -> ClaimExport:
        self.get_claim(claim_id)
        self._conn.execute(
            "INSERT INTO research_claim_exports (export_id, claim_id, sha256, path,"
            " format, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
            (export_id, claim_id, sha256, path, "markdown", actor, _now()),
        )
        return self.get_claim_export(export_id)

    def get_claim_export(self, export_id: str) -> ClaimExport:
        row = self._conn.execute(
            "SELECT * FROM research_claim_exports WHERE export_id = ?",
            (export_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such claim export: {export_id}")
        return _row_to_claim_export(row)

    def list_claim_exports(
        self, claim_id: str, limit: int = 20
    ) -> list[ClaimExport]:
        rows = self._conn.execute(
            "SELECT * FROM research_claim_exports WHERE claim_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (claim_id, max(1, min(limit, 200))),
        ).fetchall()
        return [_row_to_claim_export(row) for row in rows]

    def latest_claim_export(self, claim_id: str) -> ClaimExport | None:
        rows = self.list_claim_exports(claim_id, limit=1)
        return rows[0] if rows else None

    def add_reference(
        self,
        reference_id: str,
        *,
        title: str,
        doi: str = "",
        pmid: str = "",
        authors: str = "",
        journal: str = "",
        year: int | None = None,
        abstract: str = "",
        url: str = "",
        source: str = "manual",
        actor: str = "",
    ) -> Reference:
        from bacmap.research.reference_format import normalize_pmid
        from bacmap.research.references import normalize_doi

        normalized_doi = normalize_doi(doi) if doi.strip() else ""
        normalized_pmid = normalize_pmid(pmid) if pmid.strip() else ""
        now = _now()
        try:
            self._conn.execute(
                "INSERT INTO research_references (reference_id, doi, pmid, title,"
                " authors, journal, year, abstract, url, source, created_by,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    reference_id,
                    normalized_doi,
                    normalized_pmid,
                    title.strip(),
                    authors.strip(),
                    journal.strip(),
                    year,
                    abstract.strip(),
                    url.strip(),
                    source,
                    actor,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("a reference with this DOI/PMID already exists") from exc
        return self.get_reference(reference_id)

    def get_reference(self, reference_id: str) -> Reference:
        row = self._conn.execute(
            "SELECT * FROM research_references WHERE reference_id = ?",
            (reference_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such reference: {reference_id}")
        return _row_to_reference(row)

    def find_reference(self, *, doi: str = "", pmid: str = "") -> Reference | None:
        if doi.strip():
            from bacmap.research.references import normalize_doi

            try:
                doi_key = normalize_doi(doi)
            except ValueError:
                doi_key = doi.strip()
            row = self._conn.execute(
                "SELECT * FROM research_references"
                " WHERE lower(trim(doi)) = lower(?)",
                (doi_key,),
            ).fetchone()
            if row is not None:
                return _row_to_reference(row)
        if pmid.strip():
            from bacmap.research.reference_format import normalize_pmid

            try:
                pmid_key = normalize_pmid(pmid)
            except ValueError:
                pmid_key = pmid.strip()
            row = self._conn.execute(
                "SELECT * FROM research_references WHERE pmid = ?",
                (pmid_key,),
            ).fetchone()
            if row is not None:
                return _row_to_reference(row)
        return None

    def update_reference_identifiers(
        self,
        reference_id: str,
        *,
        doi: str = "",
        pmid: str = "",
        actor: str = "",
    ) -> Reference:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).update_reference_identifiers(
                    reference_id, doi=doi, pmid=pmid, actor=actor
                )
        from bacmap.research.reference_format import normalize_pmid
        from bacmap.research.references import normalize_doi

        existing = self.get_reference(reference_id)
        norm_doi = normalize_doi(doi.strip()) if doi.strip() else ""
        norm_pmid = normalize_pmid(pmid.strip()) if pmid.strip() else ""
        new_doi = existing.doi or norm_doi
        new_pmid = existing.pmid or norm_pmid
        if new_doi == existing.doi and new_pmid == existing.pmid:
            return existing
        locked = self._conn.execute(
            "SELECT c.claim_id, c.status FROM research_claim_references rcr"
            " INNER JOIN claims c ON c.claim_id = rcr.claim_id"
            " WHERE rcr.reference_id = ?"
            " AND c.status IN ('approved_for_export', 'rejected')"
            " LIMIT 1",
            (reference_id,),
        ).fetchone()
        if locked is not None:
            raise ValueError(
                f"reference {reference_id} is cited by locked claim "
                f"{locked['claim_id']} ({locked['status']}); "
                "identifiers cannot be modified"
            )
        try:
            self._conn.execute(
                "UPDATE research_references SET doi = ?, pmid = ?, updated_at = ?"
                " WHERE reference_id = ?",
                (new_doi, new_pmid, _now(), reference_id),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                "reference DOI/PMID conflicts with another record"
            ) from exc
        self._ledger(
            "reference",
            reference_id,
            "reference.identifiers_updated",
            actor,
            {"doi": new_doi, "pmid": new_pmid},
        )
        return self.get_reference(reference_id)

    def list_references(self, query: str = "", limit: int = 100) -> list[Reference]:
        clauses: list[str] = []
        args: list[object] = []
        text = query.strip()
        if text:
            like = f"%{text}%"
            clauses.append(
                "(title LIKE ? OR authors LIKE ? OR journal LIKE ?"
                " OR abstract LIKE ? OR doi LIKE ? OR pmid LIKE ?)"
            )
            args.extend([like] * 6)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = self._conn.execute(
            "SELECT * FROM research_references"  # noqa: S608 — 片段为模块内常量
            + where
            + " ORDER BY COALESCE(year, 0) DESC, created_at DESC LIMIT ?",
            [*args, max(1, min(limit, 500))],
        ).fetchall()
        return [_row_to_reference(row) for row in rows]

    def link_claim_reference(
        self,
        claim_id: str,
        reference_id: str,
        role: str,
        actor: str,
    ) -> ClaimReferenceLink:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).link_claim_reference(
                    claim_id, reference_id, role, actor
                )
        claim = self.get_claim(claim_id)
        self.get_reference(reference_id)
        if claim.status in {ClaimStatus.APPROVED_FOR_EXPORT, ClaimStatus.REJECTED}:
            raise ValueError(f"claim is {claim.status.value}; citations are locked")
        self._conn.execute(
            "INSERT INTO research_claim_references (claim_id, reference_id, role,"
            " added_by, added_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(claim_id, reference_id) DO UPDATE SET"
            " role = excluded.role, added_by = excluded.added_by,"
            " added_at = excluded.added_at",
            (claim_id, reference_id, role, actor, _now()),
        )
        return self.get_claim_reference_link(claim_id, reference_id)

    def get_claim_reference_link(
        self, claim_id: str, reference_id: str
    ) -> ClaimReferenceLink:
        row = self._conn.execute(
            "SELECT * FROM research_claim_references"
            " WHERE claim_id = ? AND reference_id = ?",
            (claim_id, reference_id),
        ).fetchone()
        if row is None:
            raise KeyError(
                f"reference {reference_id} is not linked to claim {claim_id}"
            )
        return _row_to_claim_reference(row)

    def unlink_claim_reference(self, claim_id: str, reference_id: str) -> bool:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).unlink_claim_reference(
                    claim_id, reference_id
                )
        claim = self.get_claim(claim_id)
        if claim.status in {ClaimStatus.APPROVED_FOR_EXPORT, ClaimStatus.REJECTED}:
            raise ValueError(f"claim is {claim.status.value}; citations are locked")
        cur = self._conn.execute(
            "DELETE FROM research_claim_references"
            " WHERE claim_id = ? AND reference_id = ?",
            (claim_id, reference_id),
        )
        return bool(cur.rowcount)

    def list_claim_references(self, claim_id: str) -> list[ClaimReferenceLink]:
        rows = self._conn.execute(
            "SELECT * FROM research_claim_references WHERE claim_id = ?"
            " ORDER BY added_at",
            (claim_id,),
        ).fetchall()
        return [_row_to_claim_reference(row) for row in rows]

    def list_claim_references_with_details(self, claim_id: str) -> list[dict[str, Any]]:
        """Batch-fetch linked references for a claim via one LEFT JOIN (no N+1)."""
        rows = self._conn.execute(
            "SELECT rcr.reference_id AS link_ref_id, rcr.role, rcr.added_by, rcr.added_at,"
            " r.reference_id, r.doi, r.pmid, r.title, r.authors, r.journal, r.year,"
            " r.abstract, r.url, r.source, r.created_by, r.created_at, r.updated_at"
            " FROM research_claim_references AS rcr"
            " LEFT JOIN research_references AS r ON r.reference_id = rcr.reference_id"
            " WHERE rcr.claim_id = ?"
            " ORDER BY rcr.added_at",
            (claim_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            if row["reference_id"] is None:
                raise KeyError(f"linked reference {row['link_ref_id']} is missing")
            reference = _row_to_reference(row)
            out.append(
                {
                    **reference.model_dump(mode="json"),
                    "role": str(row["role"] or "supporting"),
                    "added_by": str(row["added_by"] or ""),
                    "added_at": str(row["added_at"]),
                }
            )
        return out

    def create_claim(
        self,
        study_id: str,
        claim_type: ClaimType,
        wording: str,
        evidence_level: EvidenceLevel,
        evidence: dict[str, Any],
        actor: str,
    ) -> Claim:
        self.get_study(study_id)
        cid = f"claim-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO claims (claim_id, study_id, claim_type, wording, evidence_level,"
            " status, evidence_json, created_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                study_id,
                claim_type.value,
                wording,
                evidence_level.value,
                ClaimStatus.PROPOSED.value,
                json.dumps(evidence, ensure_ascii=False),
                actor,
                now,
                now,
            ),
        )
        return self.get_claim(cid)

    def get_claim(self, claim_id: str) -> Claim:
        row = self._conn.execute(
            "SELECT * FROM claims WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such claim: {claim_id}")
        return _row_to_claim(row)

    def list_claims(
        self, study_id: str | None = None, limit: int | None = 100
    ) -> list[Claim]:
        if study_id:
            sql = "SELECT * FROM claims WHERE study_id = ? ORDER BY created_at DESC"
            args: list[object] = [study_id]
        else:
            sql = "SELECT * FROM claims ORDER BY created_at DESC"
            args = []
        if limit is not None:
            sql += " LIMIT ?"
            args.append(max(1, min(limit, 200)))
        rows = self._conn.execute(sql, args).fetchall()
        return [_row_to_claim(r) for r in rows]

    def review_claim(
        self, claim_id: str, decision: str, message: str, actor: str
    ) -> Claim:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).review_claim(
                    claim_id, decision, message, actor
                )
        mapping = {
            "support": ClaimStatus.SUPPORTED,
            "challenge": ClaimStatus.CHALLENGED,
            "reject": ClaimStatus.REJECTED,
            "approve": ClaimStatus.APPROVED_FOR_EXPORT,
        }
        if decision not in mapping:
            raise ValueError(f"unknown claim decision: {decision}")
        claim = self.get_claim(claim_id)
        if claim.status in {ClaimStatus.REJECTED, ClaimStatus.APPROVED_FOR_EXPORT}:
            raise ValueError(
                f"claim {claim_id} is {claim.status.value}; terminal claims cannot change state"
            )
        if claim.status is ClaimStatus.CHALLENGED and decision == "approve":
            raise ValueError(
                f"claim {claim_id} is challenged; support it before approving export"
            )
        from bacmap.research.claims import validate_claim

        validate_claim(claim, decision, home=self.home, conn=self._conn)
        now = _now()
        cur = self._conn.execute(
            "UPDATE claims SET status = ?, reviewed_by = ?, reviewed_at = ?, message = ?,"
            " updated_at = ? WHERE claim_id = ? AND status = ?",
            (
                mapping[decision].value,
                actor,
                now,
                message,
                now,
                claim_id,
                claim.status.value,
            ),
        )
        if cur.rowcount != 1:
            fresh = self.get_claim(claim_id)
            if fresh.status in {ClaimStatus.REJECTED, ClaimStatus.APPROVED_FOR_EXPORT}:
                raise ValueError(
                    f"claim {claim_id} is {fresh.status.value}; "
                    "terminal claims cannot change state"
                )
            raise ValueError(
                f"claim {claim_id} changed concurrently to {fresh.status.value}"
            )
        self._ledger("claim", claim_id, f"claim.{decision}", actor, {"message": message})
        return self.get_claim(claim_id)

    def create_experiment(
        self,
        study_id: str,
        plan_id: str,
        plan_hash: str,
        status: ExperimentStatus,
        run_ids: list[str],
        outcome: dict[str, Any],
        deviation: str,
        actor: str,
    ) -> Experiment:
        eid = f"exp-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO experiments (experiment_id, study_id, plan_id, plan_hash, status,"
            " run_ids_json, outcome_json, deviation, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                eid,
                study_id,
                plan_id,
                plan_hash,
                status.value,
                json.dumps(run_ids, ensure_ascii=False),
                json.dumps(outcome, ensure_ascii=False),
                deviation,
                actor,
                now,
            ),
        )
        return self.get_experiment(eid)

    def get_experiment(self, experiment_id: str) -> Experiment:
        row = self._conn.execute(
            "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such experiment: {experiment_id}")
        return _row_to_experiment(row)

    def list_experiments(
        self,
        study_id: str | None = None,
        plan_id: str | None = None,
        limit: int | None = 100,
    ) -> list[Experiment]:
        clauses: list[str] = []
        args: list[object] = []
        if study_id:
            clauses.append("study_id = ?")
            args.append(study_id)
        if plan_id:
            clauses.append("plan_id = ?")
            args.append(plan_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"SELECT * FROM experiments{where} ORDER BY created_at DESC"  # noqa: S608
        if limit is not None:
            sql += " LIMIT ?"
            args.append(max(1, min(limit, 200)))
        rows = self._conn.execute(sql, args).fetchall()
        return [_row_to_experiment(r) for r in rows]

    def list_sessions_by_study(
        self, study_id: str, limit: int | None = 200
    ) -> list[AnalysisSession]:
        if limit is None:
            rows = self._conn.execute(
                "SELECT * FROM analysis_sessions WHERE study_id = ?"
                " ORDER BY created_at DESC",
                (study_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM analysis_sessions WHERE study_id = ?"
                " ORDER BY created_at DESC LIMIT ?",
                (study_id, max(1, min(limit, 500))),
            ).fetchall()
        return [_row_to_session(r) for r in rows]

    def add_edge(
        self,
        src_type: str,
        src_id: str,
        edge_type: str,
        dst_type: str,
        dst_id: str,
        reason: str,
        actor: str,
    ) -> EvidenceEdge:
        eid = f"edge-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO evidence_edges (edge_id, src_type, src_id, edge_type, dst_type, dst_id,"
            " reason, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (eid, src_type, src_id, edge_type, dst_type, dst_id, reason, actor, now),
        )
        return EvidenceEdge(
            edge_id=eid,
            src_type=src_type,
            src_id=src_id,
            edge_type=edge_type,
            dst_type=dst_type,
            dst_id=dst_id,
            reason=reason,
            created_by=actor,
            created_at=now,
        )

    def ensure_edge(
        self,
        src_type: str,
        src_id: str,
        edge_type: str,
        dst_type: str,
        dst_id: str,
        reason: str,
        actor: str,
    ) -> EvidenceEdge:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).ensure_edge(
                    src_type, src_id, edge_type, dst_type, dst_id, reason, actor
                )
        row = self._conn.execute(
            "SELECT * FROM evidence_edges WHERE src_type=? AND src_id=? AND"
            " edge_type=? AND dst_type=? AND dst_id=?",
            (src_type, src_id, edge_type, dst_type, dst_id),
        ).fetchone()
        if row is not None:
            return _row_to_edge(row)
        return self.add_edge(
            src_type, src_id, edge_type, dst_type, dst_id, reason, actor
        )

    def list_edges_for_id(self, identifier: str) -> list[EvidenceEdge]:
        rows = self._conn.execute(
            "SELECT * FROM evidence_edges WHERE src_id = ? OR dst_id = ?"
            " ORDER BY created_at",
            (identifier, identifier),
        ).fetchall()
        return [_row_to_edge(row) for row in rows]

    def list_ledger(
        self,
        object_type: str | None = None,
        object_id: str | None = None,
        limit: int | None = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[object] = []
        if object_type:
            clauses.append("object_type = ?")
            args.append(object_type)
        if object_id:
            clauses.append("object_id = ?")
            args.append(object_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"SELECT * FROM research_ledger{where} ORDER BY seq DESC"  # noqa: S608
        if limit is not None:
            sql += " LIMIT ?"
            args.append(max(1, min(limit, 500)))
        rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def list_edges(self, src_type: str, src_id: str) -> list[EvidenceEdge]:
        rows = self._conn.execute(
            "SELECT * FROM evidence_edges WHERE src_type = ? AND src_id = ? ORDER BY created_at",
            (src_type, src_id),
        ).fetchall()
        return [
            EvidenceEdge(
                edge_id=r["edge_id"],
                src_type=r["src_type"],
                src_id=r["src_id"],
                edge_type=r["edge_type"],
                dst_type=r["dst_type"],
                dst_id=r["dst_id"],
                reason=r["reason"],
                created_by=r["created_by"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def create_request(self, request: ResearchRequest) -> ResearchRequest:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).create_request(request)
        self._conn.execute(
            "INSERT INTO research_requests"
            " (request_id, question, pathogen_scope, data_class, run_ids_json, gene,"
            "  test_name, analysis, members_json, plan_spec_json, note, status,"
            "  proposed_by, created_at, reviewed_by, reviewed_at, review_note,"
            "  study_id, cohort_id, plan_id, session_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                request.request_id,
                request.question,
                request.pathogen_scope,
                request.data_class,
                json.dumps(request.run_ids, ensure_ascii=False),
                request.gene,
                request.test_name,
                request.analysis,
                json.dumps(request.members, ensure_ascii=False),
                json.dumps(request.plan_spec, ensure_ascii=False),
                request.note,
                request.status.value,
                request.proposed_by,
                request.created_at or _now(),
                request.reviewed_by,
                request.reviewed_at,
                request.review_note,
                request.study_id,
                request.cohort_id,
                request.plan_id,
                request.session_id,
            ),
        )
        self._ledger(
            "request",
            request.request_id,
            "request.proposed",
            request.proposed_by,
            {"question": request.question, "analysis": request.analysis},
        )
        return self.get_request(request.request_id)

    def get_request(self, request_id: str) -> ResearchRequest:
        row = self._conn.execute(
            "SELECT * FROM research_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such research request: {request_id}")
        return _row_to_request(row)

    def list_requests(
        self, status: str | None = None, limit: int = 100
    ) -> list[ResearchRequest]:
        sql = "SELECT * FROM research_requests"
        params: list[object] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_request(row) for row in rows]

    def review_request(
        self,
        request_id: str,
        *,
        status: ResearchRequestStatus,
        actor: str,
        note: str = "",
        study_id: str = "",
        cohort_id: str = "",
        plan_id: str = "",
        session_id: str = "",
    ) -> ResearchRequest:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).review_request(
                    request_id,
                    status=status,
                    actor=actor,
                    note=note,
                    study_id=study_id,
                    cohort_id=cohort_id,
                    plan_id=plan_id,
                    session_id=session_id,
                )
        cur = self._conn.execute(
            "UPDATE research_requests SET status=?, reviewed_by=?, reviewed_at=?,"
            " review_note=?, study_id=?, cohort_id=?, plan_id=?, session_id=?"
            " WHERE request_id=? AND status=?",
            (
                status.value,
                actor,
                _now(),
                note,
                study_id,
                cohort_id,
                plan_id,
                session_id,
                request_id,
                ResearchRequestStatus.PROPOSED.value,
            ),
        )
        if cur.rowcount != 1:
            row = self._conn.execute(
                "SELECT status FROM research_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"no such research request: {request_id}")
            raise ValueError(f"request {request_id} is already {row['status']}")
        if study_id:
            self.ensure_edge(
                "request",
                request_id,
                "REQUEST_OF",
                "study",
                study_id,
                f"research request {status.value}",
                actor,
            )
        self._ledger(
            "request",
            request_id,
            f"request.{status.value}",
            actor,
            {
                "note": note,
                "study_id": study_id,
                "cohort_id": cohort_id,
                "plan_id": plan_id,
                "session_id": session_id,
            },
        )
        return self.get_request(request_id)

    def create_package(
        self, record: SubmissionPackageRecord
    ) -> SubmissionPackageRecord:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).create_package(record)
        self._conn.execute(
            "INSERT INTO submission_packages"
            " (package_id, study_id, path, created_at, created_by, label,"
            "  manifest_sha256, n_files, blockers_json)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                record.package_id,
                record.study_id,
                record.path,
                record.created_at,
                record.created_by,
                record.label,
                record.manifest_sha256,
                record.n_files,
                json.dumps(record.blockers, ensure_ascii=False),
            ),
        )
        self.ensure_edge(
            "package",
            record.package_id,
            "PACKAGE_OF",
            "study",
            record.study_id,
            f"submission package with {record.n_files} files",
            record.created_by,
        )
        self._ledger(
            "package",
            record.package_id,
            "package.created",
            record.created_by,
            {"study_id": record.study_id, "n_files": record.n_files},
        )
        return self.get_package(record.package_id)

    def get_package(self, package_id: str) -> SubmissionPackageRecord:
        row = self._conn.execute(
            "SELECT * FROM submission_packages WHERE package_id = ?", (package_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such submission package: {package_id}")
        return _row_to_package(row)

    def list_packages(
        self, study_id: str, limit: int = 50
    ) -> list[SubmissionPackageRecord]:
        rows = self._conn.execute(
            "SELECT * FROM submission_packages WHERE study_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (study_id, max(1, min(limit, 200))),
        ).fetchall()
        return [_row_to_package(row) for row in rows]

    def get_checklist_review(self, study_id: str) -> ChecklistReview | None:
        row = self._conn.execute(
            "SELECT * FROM checklist_reviews WHERE study_id = ?", (study_id,)
        ).fetchone()
        return None if row is None else _row_to_checklist_review(row)

    def save_checklist_review(
        self, review: ChecklistReview, *, actor: str = ""
    ) -> ChecklistReview:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).save_checklist_review(
                    review, actor=actor
                )
        existing = self.get_checklist_review(review.study_id)
        if existing is not None and existing.status is ChecklistReviewStatus.SIGNED:
            raise ValueError(
                f"checklist for study {review.study_id} is signed; "
                "reset before editing"
            )
        self._conn.execute(
            "INSERT OR REPLACE INTO checklist_reviews"
            " (study_id, overrides_json, status, reviewed_by, reviewed_at, note, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                review.study_id,
                json.dumps(
                    [item.model_dump(mode="json") for item in review.overrides],
                    ensure_ascii=False,
                ),
                review.status.value,
                review.reviewed_by,
                review.reviewed_at,
                review.note,
                review.updated_at or _now(),
            ),
        )
        self._ledger(
            "checklist",
            review.study_id,
            f"checklist.{review.status.value}",
            actor or review.reviewed_by,
            {"n_overrides": len(review.overrides)},
        )
        updated = self.get_checklist_review(review.study_id)
        if updated is None:
            raise RuntimeError(f"checklist review disappeared: {review.study_id}")
        return updated

    def delete_checklist_review(self, study_id: str, actor: str = "") -> None:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).delete_checklist_review(
                    study_id, actor
                )
        self.get_study(study_id)
        self._conn.execute(
            "DELETE FROM checklist_reviews WHERE study_id = ?", (study_id,)
        )
        self._ledger("checklist", study_id, "checklist.reset", actor, {})

    def create_analysis(self, record: AnalysisRecord) -> AnalysisRecord:
        if self._owns_conn:
            with research_transaction(self.home) as conn:
                return type(self)(self.home, conn=conn).create_analysis(record)
        self._conn.execute(
            "INSERT INTO research_analyses"
            " (analysis_id, study_id, analysis_type, title, input_paths_json,"
            "  input_sha256_json, params_json, result_json, result_sha256, note,"
            "  created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                record.analysis_id,
                record.study_id,
                record.analysis_type,
                record.title,
                json.dumps(record.input_paths, ensure_ascii=False),
                json.dumps(record.input_sha256, ensure_ascii=False),
                json.dumps(record.params, ensure_ascii=False),
                json.dumps(record.result, ensure_ascii=False),
                record.result_sha256,
                record.note,
                record.created_by,
                record.created_at,
            ),
        )
        self.ensure_edge(
            "analysis",
            record.analysis_id,
            "ANALYSIS_OF",
            "study",
            record.study_id,
            f"{record.analysis_type} result",
            record.created_by,
        )
        self._ledger(
            "analysis",
            record.analysis_id,
            "analysis.created",
            record.created_by,
            {"study_id": record.study_id, "type": record.analysis_type},
        )
        return self.get_analysis(record.analysis_id)

    def get_analysis(self, analysis_id: str) -> AnalysisRecord:
        row = self._conn.execute(
            "SELECT * FROM research_analyses WHERE analysis_id = ?", (analysis_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no such analysis: {analysis_id}")
        return _row_to_analysis(row)

    def list_analyses(
        self,
        study_id: str,
        analysis_type: str | None = None,
        limit: int | None = 100,
    ) -> list[AnalysisRecord]:
        sql = "SELECT * FROM research_analyses WHERE study_id = ?"
        params: list[object] = [study_id]
        if analysis_type:
            sql += " AND analysis_type = ?"
            params.append(analysis_type)
        sql += " ORDER BY created_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(1, min(limit, 500)))
        rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_analysis(row) for row in rows]
