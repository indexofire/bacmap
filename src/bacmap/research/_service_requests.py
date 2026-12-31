"""``ResearchRequestService`` for agent-proposed research drafts and human approval."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from bacmap.research._service_objects import ResearchObjectService
from bacmap.research._service_sessions import ResearchService
from bacmap.research.models import (
    CreateSessionRequest,
    ResearchError,
    ResearchProfile,
    ResearchRequest,
    ResearchRequestStatus,
)
from bacmap.research.store import (
    ResearchObjectStore,
    research_transaction,
    run_belongs_to_cohort,
)


class ResearchRequestService:
    """Agent-proposed research requests; humans approve them in the Web console."""

    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self._conn = conn

    def _object_store(self) -> ResearchObjectStore:
        return ResearchObjectStore(self.home, conn=self._conn)

    @contextmanager
    def _bound(self) -> Iterator[sqlite3.Connection]:
        if self._conn is not None:
            yield self._conn
        else:
            with research_transaction(self.home) as conn:
                yield conn

    def propose_request(
        self,
        question: str,
        *,
        pathogen_scope: str = "",
        data_class: int = 2,
        run_ids: list[str] | None = None,
        gene: str = "",
        test_name: str = "",
        analysis: Literal["association", "logistic", "phylo", "figure"] = "association",
        members: list[dict[str, Any]] | None = None,
        plan_spec: dict[str, Any] | None = None,
        note: str = "",
        actor: str = "agent",
    ) -> ResearchRequest:
        request = ResearchRequest(
            request_id=f"rr-{uuid4().hex[:12]}",
            question=question,
            pathogen_scope=pathogen_scope,
            data_class=data_class,
            run_ids=list(run_ids or []),
            gene=gene,
            test_name=test_name,
            analysis=analysis,
            members=list(members or []),
            plan_spec=dict(plan_spec or {}),
            note=note,
            proposed_by=actor,
            created_at=datetime.now(UTC).isoformat(),
        )
        with self._bound() as conn, ResearchObjectStore(self.home, conn=conn) as store:
            return store.create_request(request)

    def list_requests(
        self, status: str | None = None, limit: int = 100
    ) -> list[ResearchRequest]:
        with self._object_store() as store:
            return store.list_requests(status=status, limit=limit)

    def get_request(self, request_id: str) -> ResearchRequest:
        with self._object_store() as store:
            try:
                return store.get_request(request_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc

    def approve_request(
        self,
        request_id: str,
        *,
        members: list[dict[str, Any]] | None = None,
        plan_spec: dict[str, Any] | None = None,
        actor: str = "web",
        note: str = "",
    ) -> ResearchRequest:
        created_dirs: list[Path] = []
        try:
            with self._bound() as conn:
                store = ResearchObjectStore(self.home, conn=conn)
                try:
                    request = store.get_request(request_id)
                except KeyError as exc:
                    raise ResearchError("not_found", str(exc)) from exc
                if request.status is not ResearchRequestStatus.PROPOSED:
                    raise ResearchError(
                        "conflict",
                        f"request {request_id} is already {request.status.value}",
                    )
                effective_members = (
                    list(members) if members is not None else list(request.members)
                )
                if not effective_members and request.run_ids:
                    effective_members = self._members_from_runs(request.run_ids)
                effective_spec = (
                    dict(plan_spec)
                    if plan_spec is not None
                    else dict(request.plan_spec)
                )
                if (
                    not effective_spec
                    and request.gene
                    and request.test_name
                    and request.run_ids
                ):
                    effective_spec = {
                        "run_id": request.run_ids[0],
                        "gene": request.gene,
                        "test_name": request.test_name,
                    }
                if effective_spec and not effective_members:
                    raise ResearchError(
                        "validation_error", "an analysis plan requires cohort members"
                    )
                generic = bool(effective_spec.get("exposures")) or effective_spec.get(
                    "analysis_type"
                ) not in (None, "", "association")
                p1_run_id = str(
                    effective_spec.get("run_id")
                    or (request.run_ids[0] if request.run_ids else "")
                ).strip()
                p1_gene = str(
                    effective_spec.get("gene") or request.gene or ""
                ).strip()
                p1_test_name = str(
                    effective_spec.get("test_name") or request.test_name or ""
                ).strip()
                if (
                    request.analysis in {"association", "logistic"}
                    and not generic
                    and not (p1_gene and p1_test_name)
                ):
                    raise ResearchError(
                        "validation_error",
                        f"{request.analysis} request requires gene and test_name",
                    )

                objects = ResearchObjectService(self.home, conn=conn)
                study = objects.create_study(
                    request.question, request.pathogen_scope, request.data_class, actor
                )
                cohort_id = ""
                if effective_members:
                    cohort = objects.create_cohort(
                        study.study_id,
                        effective_members,
                        name="discovery",
                        actor=actor,
                    )
                    objects.freeze_cohort(cohort.cohort_id, actor)
                    cohort_id = cohort.cohort_id
                plan_id = ""
                if effective_spec:
                    plan = objects.create_plan(
                        study.study_id, cohort_id, effective_spec, actor
                    )
                    objects.freeze_plan(plan.plan_id, actor)
                    plan_id = plan.plan_id
                session_id = ""
                service = ResearchService(self.home, conn=conn)
                if generic and effective_spec:
                    view = service.create_session(
                        CreateSessionRequest(
                            analysis_type=str(
                                effective_spec.get("analysis_type") or "association"
                            ),
                            spec=effective_spec,
                            profile=ResearchProfile.RESEARCH,
                            study_id=study.study_id,
                            cohort_id=cohort_id,
                            plan_id=plan_id,
                            note=request.note,
                        ),
                        actor=actor,
                    )
                    session_id = view.session.session_id
                    created_dirs.append(self.home / "research" / session_id)
                elif (
                    request.analysis == "association"
                    and p1_gene
                    and p1_test_name
                    and p1_run_id
                ):
                    if cohort_id:
                        frozen_cohort = store.get_cohort(cohort_id)
                        if not run_belongs_to_cohort(
                            self.home,
                            frozen_cohort,
                            p1_run_id,
                            require_all_strains=True,
                        ):
                            raise ResearchError(
                                "conflict",
                                f"run {p1_run_id} strains are outside frozen cohort {cohort_id}",
                            )
                    view = service.create_session(
                        CreateSessionRequest(
                            run_id=p1_run_id,
                            gene=p1_gene,
                            test_name=p1_test_name,
                            profile=ResearchProfile.RESEARCH,
                            study_id=study.study_id,
                            cohort_id=cohort_id,
                            plan_id=plan_id,
                            note=request.note,
                        ),
                        actor=actor,
                    )
                    session_id = view.session.session_id
                    created_dirs.append(self.home / "research" / session_id)
                return store.review_request(
                    request_id,
                    status=ResearchRequestStatus.APPROVED,
                    actor=actor,
                    note=note,
                    study_id=study.study_id,
                    cohort_id=cohort_id,
                    plan_id=plan_id,
                    session_id=session_id,
                )
        except BaseException:
            for created_dir in created_dirs:
                shutil.rmtree(created_dir, ignore_errors=True)
            raise

    def reject_request(
        self, request_id: str, *, actor: str = "web", note: str = ""
    ) -> ResearchRequest:
        with self._bound() as conn:
            store = ResearchObjectStore(self.home, conn=conn)
            try:
                request = store.get_request(request_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if request.status is not ResearchRequestStatus.PROPOSED:
                raise ResearchError(
                    "conflict", f"request {request_id} is already {request.status.value}"
                )
            return store.review_request(
                request_id,
                status=ResearchRequestStatus.REJECTED,
                actor=actor,
                note=note,
            )

    def _members_from_runs(self, run_ids: list[str]) -> list[dict[str, Any]]:
        from bacmap.store import runs as runs_store

        members: list[dict[str, Any]] = []
        seen: set[str] = set()
        for run_id in run_ids:
            run = runs_store.read_run(run_id, self.home / "runs.sqlite")
            if run is None:
                raise ResearchError("not_found", f"no such run: {run_id}")
            for strain_id in run.strain_ids:
                iso = str(strain_id)
                if iso in seen:
                    continue
                seen.add(iso)
                members.append({"isolate_id": iso, "run_id": run_id})
        return members
