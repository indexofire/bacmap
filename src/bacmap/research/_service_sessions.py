"""``ResearchService`` for analysis sessions, scope resolution, and artifact reading."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from bacmap.research._service_common import (
    EffectiveScope,
    _merge_scope_field,
    _required_metadata_data_class,
    _sha256,
    _string_id_list,
    default_profile,
)
from bacmap.research._service_figures import _ResearchFiguresMixin
from bacmap.research.figures import build_association_spec, write_spec
from bacmap.research.generic import analyze_association
from bacmap.research.models import (
    AnalysisSession,
    Artifact,
    ArtifactKind,
    AssociationResult,
    CreateSessionRequest,
    ResearchCapabilities,
    ResearchError,
    ResearchProfile,
    SessionStatus,
    SessionView,
)
from bacmap.research.render import (
    render_association_svg,
    render_generic_manuscript_markdown,
    render_generic_report_markdown,
    render_manuscript_markdown,
    render_report_markdown,
)
from bacmap.research.stats import analyze_amr_association
from bacmap.research.store import (
    ResearchObjectStore,
    ResearchStore,
    research_transaction,
    safe_confined_path,
    safe_entity_root,
)
from bacmap.store import runs
from bacmap.tools.spec import DataClass


class ResearchService(_ResearchFiguresMixin):
    """P1 薄链路服务；对象写入 research.sqlite，产物写入 research/<session_id>/。"""

    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self._conn = conn

    def _store(self) -> ResearchStore:
        return ResearchStore(self.home, conn=self._conn)

    def _objects(self) -> ResearchObjectStore:
        return ResearchObjectStore(self.home, conn=self._conn)

    def capabilities(
        self, profile: ResearchProfile | None = None
    ) -> ResearchCapabilities:
        p = profile or default_profile()
        return ResearchCapabilities(
            profile=p,
            statuses=[s.value for s in SessionStatus],
            artifacts=[k.value for k in ArtifactKind],
            description=(
                "Research Workbench: deterministic 2×2 association from an existing run, "
                "or generic multi-exposure/multi-outcome association over a cohort or run set. "
                "open-test marks output TEST/UNVERIFIED; research/publication require review."
            ),
        )

    @contextmanager
    def _bound(self) -> Iterator[ResearchService]:
        if self._conn is not None:
            yield self
        else:
            with research_transaction(self.home) as conn:
                yield ResearchService(self.home, conn=conn)

    def _resolve_effective_scope(  # noqa: C901 — single effective scope parser
        self,
        request: CreateSessionRequest,
        spec: dict[str, Any] | None = None,
        *,
        validate_runs: bool = True,
    ) -> EffectiveScope:
        """Single source of truth for effective Study/Cohort/Plan/Run scope."""
        spec_dict = dict(spec if spec is not None else (request.spec or {}))
        with self._objects() as objects:
            study_id = _merge_scope_field(
                "study_id", getattr(request, "study_id", ""), spec_dict.get("study_id")
            )
            cohort_id = _merge_scope_field(
                "cohort_id",
                getattr(request, "cohort_id", ""),
                spec_dict.get("cohort_id"),
            )
            plan_id = _merge_scope_field(
                "plan_id", getattr(request, "plan_id", ""), spec_dict.get("plan_id")
            )
            request_run_ids = _string_id_list(getattr(request, "run_ids", []))
            spec_run_ids = _string_id_list(spec_dict.get("run_ids"))
            if (
                request_run_ids
                and spec_run_ids
                and set(request_run_ids) != set(spec_run_ids)
            ):
                raise ResearchError(
                    "validation_error",
                    f"spec run_ids {spec_run_ids} does not match request run_ids "
                    f"{request_run_ids}",
                )
            base_run_ids = spec_run_ids or request_run_ids
            legacy_run_id = _merge_scope_field(
                "run_id",
                getattr(request, "run_id", ""),
                spec_dict.get("run_id"),
            )
            run_ids = list(
                dict.fromkeys(
                    [
                        *base_run_ids,
                        *([legacy_run_id] if legacy_run_id else []),
                    ]
                )
            )

            study = None
            cohort = None
            plan = None
            if study_id:
                try:
                    study = objects.get_study(study_id)
                except KeyError as exc:
                    raise ResearchError("not_found", str(exc)) from exc
            if plan_id:
                try:
                    plan = objects.get_plan(plan_id)
                except KeyError as exc:
                    raise ResearchError("not_found", str(exc)) from exc
                if study is not None and plan.study_id != study.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"plan {plan_id} does not belong to study {study.study_id}",
                    )
                if not cohort_id:
                    cohort_id = plan.cohort_id
                if study is None:
                    study_id = plan.study_id
                    try:
                        study = objects.get_study(study_id)
                    except KeyError as exc:
                        raise ResearchError("not_found", str(exc)) from exc
            if cohort_id:
                try:
                    cohort = objects.get_cohort(cohort_id)
                except KeyError as exc:
                    raise ResearchError("not_found", str(exc)) from exc
                if study is not None and cohort.study_id != study.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"cohort {cohort_id} does not belong to study {study.study_id}",
                    )
                if study is None:
                    study_id = cohort.study_id
                    try:
                        study = objects.get_study(study_id)
                    except KeyError as exc:
                        raise ResearchError("not_found", str(exc)) from exc
            if plan is not None:
                if plan.cohort_id != cohort_id:
                    raise ResearchError(
                        "validation_error",
                        f"plan {plan_id} references cohort {plan.cohort_id}, "
                        f"not {cohort_id}",
                    )
                if cohort is not None and cohort.study_id != plan.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"cohort {cohort_id} does not belong to study {plan.study_id}",
                    )
                if study is not None and plan.study_id != study.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"plan {plan_id} does not belong to study {study.study_id}",
                    )
            data_class = (
                int(study.data_class) if study is not None else int(DataClass.D2)
            )
            required = _required_metadata_data_class(spec_dict)
            if required > data_class:
                if study is not None:
                    raise ResearchError(
                        "validation_error",
                        f"metadata exposure requires data_class=D{required} but "
                        f"study {study.study_id} is D{data_class}",
                    )
                data_class = required
            if validate_runs:
                for run_id in run_ids:
                    if runs.read_run(run_id, self.home / "runs.sqlite") is None:
                        raise ResearchError("not_found", f"no such run: {run_id}")
            return EffectiveScope(
                study_id=study_id,
                cohort_id=cohort_id,
                plan_id=plan_id,
                run_ids=tuple(run_ids),
                data_class=data_class,
            )

    def _resolve_session_data_class(self, request: CreateSessionRequest) -> int:
        """Validate Study/Cohort/Plan binding and derive the session data class."""
        return self._resolve_effective_scope(
            request, request.spec or {}, validate_runs=False
        ).data_class

    def create_session(
        self,
        request: CreateSessionRequest,
        *,
        actor: str = "cli",
        profile: ResearchProfile | None = None,
    ) -> SessionView:
        p = profile or request.profile or default_profile()
        if request.spec or request.analysis_type not in ("", "association"):
            return self._create_generic_session(request, actor=actor, profile=p)
        run_id = request.run_id.strip()
        gene = request.gene.strip()
        test_name = request.test_name.strip()
        if not run_id or not gene or not test_name:
            raise ResearchError(
                "validation_error", "run_id, gene and test_name are required"
            )
        scope = self._resolve_effective_scope(request, {}, validate_runs=True)
        data_class = scope.data_class

        stat = analyze_amr_association(self.home, run_id, gene, test_name)
        session_id = f"rs-{uuid4().hex[:12]}"
        stat.session_id = session_id
        stat.created_at = datetime.now(UTC).isoformat()

        status = (
            SessionStatus.COMPLETE_TEST
            if p is ResearchProfile.OPEN_TEST
            else SessionStatus.REVIEW_REQUIRED
        )
        label = (
            "TEST/UNVERIFIED"
            if status is SessionStatus.COMPLETE_TEST
            else "REVIEW REQUIRED"
        )
        outdir = self._session_outdir(session_id)
        try:
            fig_path = outdir / "figure.svg"
            report_path = outdir / "report.md"
            manuscript_path = outdir / "manuscript.md"
            spec_path = outdir / "figure_spec.json"
            with self._bound() as svc:
                with svc._store() as store:
                    session = store.create_session(
                        session_id=session_id,
                        run_id=run_id,
                        gene=gene,
                        test_name=test_name,
                        profile=p,
                        status=status,
                        data_class=data_class,
                        created_by=actor,
                        label=label,
                        study_id=scope.study_id,
                        cohort_id=scope.cohort_id,
                        plan_id=scope.plan_id,
                        payload={"p1": True, "note": request.note},
                    )
                    figure_spec_model = build_association_spec(session, stat)
                    fig_path.write_text(
                        render_association_svg(figure_spec_model), encoding="utf-8"
                    )
                    report_path.write_text(
                        render_report_markdown(session, stat), encoding="utf-8"
                    )
                    manuscript_path.write_text(
                        render_manuscript_markdown(session, stat), encoding="utf-8"
                    )
                    write_spec(figure_spec_model, spec_path)
                    store.put_stat(stat)
                    for kind, path in (
                        (ArtifactKind.FIGURE, fig_path),
                        (ArtifactKind.REPORT, report_path),
                        (ArtifactKind.MANUSCRIPT, manuscript_path),
                        (ArtifactKind.FIGURE_SPEC, spec_path),
                    ):
                        store.put_artifact(
                            Artifact(
                                session_id=session_id,
                                kind=kind,
                                path=str(path),
                                sha256=_sha256(path),
                                created_at=stat.created_at,
                            )
                        )
                    store.ledger(
                        session_id,
                        "session.created",
                        actor,
                        {
                            "run_id": run_id,
                            "gene": gene,
                            "test_name": test_name,
                            "profile": p.value,
                            "study_id": scope.study_id,
                            "cohort_id": scope.cohort_id,
                            "plan_id": scope.plan_id,
                        },
                    )
                    artifacts = store.list_artifacts(session_id)
                with svc._objects() as objects:
                    if scope.study_id:
                        objects.ensure_edge(
                            "session",
                            session_id,
                            "PART_OF",
                            "study",
                            scope.study_id,
                            "research session belongs to study",
                            actor,
                        )
                    if scope.cohort_id:
                        objects.ensure_edge(
                            "session",
                            session_id,
                            "USES_COHORT",
                            "cohort",
                            scope.cohort_id,
                            "session uses cohort",
                            actor,
                        )
                    if scope.plan_id:
                        objects.ensure_edge(
                            "session",
                            session_id,
                            "GENERATED_BY",
                            "plan",
                            scope.plan_id,
                            "session executes analysis plan",
                            actor,
                        )
                    for used_run in scope.run_ids:
                        objects.ensure_edge(
                            "session",
                            session_id,
                            "USES_RUN",
                            "run",
                            used_run,
                            "research session input run",
                            actor,
                        )
            return SessionView(
                session=session,
                stat=stat,
                artifacts=artifacts,
            )
        except BaseException:
            shutil.rmtree(outdir, ignore_errors=True)
            raise

    def _create_generic_session(
        self,
        request: CreateSessionRequest,
        *,
        actor: str,
        profile: ResearchProfile,
    ) -> SessionView:
        """多 run/Cohort × 多暴露/多结局的通用关联会话。"""
        spec = dict(request.spec)
        spec.setdefault("analysis_type", request.analysis_type or "association")
        scope = self._resolve_effective_scope(request, spec=spec, validate_runs=True)
        if scope.cohort_id:
            spec["cohort_id"] = scope.cohort_id
        if scope.run_ids:
            spec["run_ids"] = list(scope.run_ids)
        effective_request = request.model_copy(
            update={
                "study_id": scope.study_id,
                "cohort_id": scope.cohort_id,
                "plan_id": scope.plan_id,
                "run_ids": list(scope.run_ids),
            }
        )
        result = analyze_association(
            self.home, spec, effective_request, conn=self._conn
        )
        session_id = f"rs-{uuid4().hex[:12]}"
        created_at = datetime.now(UTC).isoformat()
        run_ids = [str(item) for item in result.scope.get("run_ids", [])]
        if not run_ids:
            run_ids = [str(item) for item in scope.run_ids]
        exposures = [row.exposure for row in result.rows]
        outcomes = [row.outcome for row in result.rows]
        gene = exposures[0] if exposures else "通用关联"
        test_name = outcomes[0] if outcomes else "多表型"
        data_class = scope.data_class
        status = (
            SessionStatus.COMPLETE_TEST
            if profile is ResearchProfile.OPEN_TEST
            else SessionStatus.REVIEW_REQUIRED
        )
        label = (
            "TEST/UNVERIFIED"
            if status is SessionStatus.COMPLETE_TEST
            else "REVIEW REQUIRED"
        )
        outdir = self._session_outdir(session_id)
        payload = {
            "analysis_type": spec.get("analysis_type", "association"),
            "spec": spec,
            "run_ids": run_ids,
            "result": result.model_dump(mode="json"),
            "note": request.note,
            "p1": False,
        }
        try:
            with self._bound() as svc:
                with svc._store() as store:
                    session = store.create_session(
                        session_id=session_id,
                        run_id=run_ids[0] if run_ids else "",
                        gene=gene[:128],
                        test_name=test_name[:128],
                        profile=profile,
                        status=status,
                        data_class=data_class,
                        created_by=actor,
                        label=label,
                        study_id=scope.study_id,
                        cohort_id=scope.cohort_id,
                        plan_id=scope.plan_id,
                        payload=payload,
                    )
                    report_path = outdir / "report.md"
                    manuscript_path = outdir / "manuscript.md"
                    report_path.write_text(
                        render_generic_report_markdown(session, result),
                        encoding="utf-8",
                    )
                    manuscript_path.write_text(
                        render_generic_manuscript_markdown(session, result),
                        encoding="utf-8",
                    )
                    for kind, path in (
                        (ArtifactKind.REPORT, report_path),
                        (ArtifactKind.MANUSCRIPT, manuscript_path),
                    ):
                        store.put_artifact(
                            Artifact(
                                session_id=session_id,
                                kind=kind,
                                path=str(path),
                                sha256=_sha256(path),
                                created_at=created_at,
                            )
                        )
                    store.ledger(
                        session_id,
                        "session.created",
                        actor,
                        {
                            "analysis_type": spec.get("analysis_type", "association"),
                            "spec": spec,
                            "run_ids": run_ids,
                            "profile": profile.value,
                            "study_id": scope.study_id,
                            "cohort_id": scope.cohort_id,
                            "plan_id": scope.plan_id,
                        },
                    )
                    artifacts = store.list_artifacts(session_id)
                with svc._objects() as objects:
                    if scope.study_id:
                        objects.ensure_edge(
                            "session",
                            session_id,
                            "PART_OF",
                            "study",
                            scope.study_id,
                            "generic research session belongs to study",
                            actor,
                        )
                    if scope.cohort_id:
                        objects.ensure_edge(
                            "session",
                            session_id,
                            "USES_COHORT",
                            "cohort",
                            scope.cohort_id,
                            "session uses cohort",
                            actor,
                        )
                    if scope.plan_id:
                        objects.ensure_edge(
                            "session",
                            session_id,
                            "GENERATED_BY",
                            "plan",
                            scope.plan_id,
                            "session executes analysis plan",
                            actor,
                        )
                    for used_run in dict.fromkeys([*run_ids, *scope.run_ids]):
                        objects.ensure_edge(
                            "session",
                            session_id,
                            "USES_RUN",
                            "run",
                            used_run,
                            "generic research session input run",
                            actor,
                        )
            return SessionView(
                session=session,
                stat=None,
                result=result,
                artifacts=artifacts,
            )
        except BaseException:
            shutil.rmtree(outdir, ignore_errors=True)
            raise

    def get_session(self, session_id: str) -> SessionView:
        with self._store() as store:
            try:
                session = store.get_session(session_id)
            except KeyError as exc:
                raise ResearchError(
                    "not_found", f"no such research session: {session_id}"
                ) from exc
            result = None
            raw_result = session.payload.get("result")
            if isinstance(raw_result, dict):
                try:
                    result = AssociationResult.model_validate(raw_result)
                except ValueError:
                    result = None
            return SessionView(
                session=session,
                stat=store.get_stat(session_id),
                result=result,
                artifacts=store.list_artifacts(session_id),
            )

    def review_session(
        self, session_id: str, *, actor: str = "cli", note: str = ""
    ) -> SessionView:
        """Explicit human review transition: review_required -> reviewed."""
        with self._bound() as svc, svc._store() as store:
            try:
                store.review_session(session_id, actor, note)
                view = svc.get_session(session_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            except ValueError as exc:
                raise ResearchError("conflict", str(exc)) from exc
            return view

    def list_sessions(self, limit: int = 50) -> list[AnalysisSession]:
        with self._store() as store:
            return store.list_sessions(limit)

    def read_artifact(self, session_id: str, kind: str) -> Path:
        try:
            k = ArtifactKind(kind)
        except ValueError as exc:
            raise ResearchError(
                "validation_error", f"unknown artifact kind: {kind}"
            ) from exc
        with self._store() as store:
            try:
                session = store.get_session(session_id)
            except KeyError as exc:
                raise ResearchError(
                    "not_found", f"no such research session: {session_id}"
                ) from exc
            try:
                session_root = safe_entity_root(
                    self.home / "research",
                    session.session_id,
                    "session",
                    anchor=self.home,
                )
            except ValueError as exc:
                raise ResearchError(
                    "not_found",
                    f"artifact {kind!r} not found for session {session.session_id}",
                ) from exc
            unres_root = self.home / "research" / session.session_id
            for art in store.list_artifacts(session_id):
                if art.kind is k:
                    try:
                        resolved = safe_confined_path(
                            session_root,
                            art.path,
                            unres_root=unres_root,
                            label="artifact",
                        )
                    except ValueError:
                        continue
                    if resolved.is_file():
                        if _sha256(resolved) != art.sha256:
                            raise ResearchError(
                                "conflict",
                                f"artifact {kind!r} for session {session_id} "
                                "failed SHA256 verification",
                            )
                        return resolved
            raise ResearchError(
                "not_found",
                f"artifact {kind!r} not found for session {session.session_id}",
            )

    def ledger(self, session_id: str) -> list[dict[str, Any]]:
        with self._store() as store:
            return store.list_ledger(session_id)
