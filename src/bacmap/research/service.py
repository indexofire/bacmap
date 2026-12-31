"""Research Workbench P1 服务：session → stat → figure/report/manuscript。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from bacmap.research import figure_checks, recipes
from bacmap.research.claims import (
    _finite_nonneg_int,
    _table_positive_total,
    validate_evidence_references,
)
from bacmap.research.figures import (
    FigureArtifact,
    FigureSpec,
    Renderer,
    build_artifact,
    build_association_spec,
    build_flow_spec,
    build_forest_spec,
    load_spec,
    spec_sha256,
    write_spec,
)
from bacmap.research.generic import analyze_association
from bacmap.research.models import (
    AnalysisPlan,
    AnalysisSession,
    Artifact,
    ArtifactKind,
    AssociationResult,
    Claim,
    Cohort,
    CreateSessionRequest,
    Experiment,
    FigureDraft,
    FigureDraftStatus,
    ResearchCapabilities,
    ResearchError,
    ResearchProfile,
    ResearchRequest,
    ResearchRequestStatus,
    SessionStatus,
    SessionView,
    StatResult,
    Study,
)
from bacmap.research.render import (
    render_association_svg,
    render_flow_svg,
    render_forest_svg,
    render_generic_manuscript_markdown,
    render_generic_report_markdown,
    render_manuscript_markdown,
    render_report_markdown,
)
from bacmap.research.stats import analyze_amr_association
from bacmap.research.store import (
    SENSITIVE_METADATA_FIELDS,
    ResearchObjectStore,
    ResearchStore,
    compute_cohort_snapshot_hash,
    compute_plan_hash,
    red_cohort_member_ids,
    research_transaction,
    run_belongs_to_cohort,
    safe_confined_path,
    safe_entity_root,
)
from bacmap.research.store import (
    required_metadata_data_class as _required_metadata_data_class,
)
from bacmap.store import runs
from bacmap.tools.spec import DataClass

_SENSITIVE_METADATA_FIELDS = SENSITIVE_METADATA_FIELDS

_PROTECTED_HOME_DIRS = frozenset({"data", "accounts", "logs", "refs", "runs", "workflows"})
_PROTECTED_FILENAMES = frozenset(
    {"config.toml", "config.local.yaml", "personal.json", "samples.tsv"}
)
_PROTECTED_SUFFIXES = frozenset(
    {
        ".sqlite",
        ".sqlite3",
        ".sqlite-wal",
        ".sqlite-shm",
        ".db",
        ".db-wal",
        ".db-shm",
        ".toml",
        ".yaml",
        ".yml",
        ".env",
        ".key",
        ".pem",
    }
)
_ALLOWED_CODE_SUFFIXES = frozenset(
    {
        ".py",
        ".r",
        ".sh",
        ".jl",
        ".js",
        ".ts",
        ".mjs",
        ".cjs",
        ".qmd",
        ".rmd",
        ".ipynb",
        ".m",
        ".pl",
        ".awk",
        ".txt",
    }
)


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    tmp = dest.with_name(f".{dest.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_copy(src: Path, dest: Path) -> None:
    tmp = dest.with_name(f".{dest.name}.{uuid4().hex}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _merge_scope_field(name: str, *values: object) -> str:
    cleaned = [str(value or "").strip() for value in values]
    nonempty = [value for value in cleaned if value]
    if not nonempty:
        return ""
    unique = list(dict.fromkeys(nonempty))
    if len(unique) > 1:
        raise ResearchError(
            "validation_error",
            f"conflicting {name} values: {', '.join(unique)}",
        )
    return unique[0]


def _string_id_list(value: object) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            if isinstance(item, (str, int)) and not isinstance(item, bool):
                text = str(item).strip()
                if text:
                    out.append(text)
        return list(dict.fromkeys(out))
    return []


@dataclass(frozen=True)
class EffectiveScope:
    study_id: str
    cohort_id: str
    plan_id: str
    run_ids: tuple[str, ...]
    data_class: int


def default_profile() -> ResearchProfile:
    raw = (os.environ.get("BACMAP_RESEARCH_PROFILE") or "research").strip().lower()
    try:
        return ResearchProfile(raw)
    except ValueError:
        return ResearchProfile.RESEARCH


class ResearchService:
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

    def capabilities(self, profile: ResearchProfile | None = None) -> ResearchCapabilities:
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
        spec: dict | None = None,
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
                "cohort_id", getattr(request, "cohort_id", ""), spec_dict.get("cohort_id")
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
            data_class = int(study.data_class) if study is not None else int(DataClass.D2)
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
            raise ResearchError("validation_error", "run_id, gene and test_name are required")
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
        label = "TEST/UNVERIFIED" if status is SessionStatus.COMPLETE_TEST else "REVIEW REQUIRED"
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
                            "session", session_id, "PART_OF", "study",
                            scope.study_id, "research session belongs to study", actor,
                        )
                    if scope.cohort_id:
                        objects.ensure_edge(
                            "session", session_id, "USES_COHORT", "cohort",
                            scope.cohort_id, "session uses cohort", actor,
                        )
                    if scope.plan_id:
                        objects.ensure_edge(
                            "session", session_id, "GENERATED_BY", "plan",
                            scope.plan_id, "session executes analysis plan", actor,
                        )
                    for used_run in scope.run_ids:
                        objects.ensure_edge(
                            "session", session_id, "USES_RUN", "run",
                            used_run, "research session input run", actor,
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
        label = "TEST/UNVERIFIED" if status is SessionStatus.COMPLETE_TEST else "REVIEW REQUIRED"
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
                            "session", session_id, "PART_OF", "study",
                            scope.study_id,
                            "generic research session belongs to study", actor,
                        )
                    if scope.cohort_id:
                        objects.ensure_edge(
                            "session", session_id, "USES_COHORT", "cohort",
                            scope.cohort_id, "session uses cohort", actor,
                        )
                    if scope.plan_id:
                        objects.ensure_edge(
                            "session", session_id, "GENERATED_BY", "plan",
                            scope.plan_id, "session executes analysis plan", actor,
                        )
                    for used_run in dict.fromkeys([*run_ids, *scope.run_ids]):
                        objects.ensure_edge(
                            "session", session_id, "USES_RUN", "run",
                            used_run, "generic research session input run", actor,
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
                raise ResearchError("not_found", f"no such research session: {session_id}") from exc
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
            raise ResearchError("validation_error", f"unknown artifact kind: {kind}") from exc
        with self._store() as store:
            try:
                session = store.get_session(session_id)
            except KeyError as exc:
                raise ResearchError("not_found", f"no such research session: {session_id}") from exc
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
                "not_found", f"artifact {kind!r} not found for session {session.session_id}"
            )

    def figure_spec(self, session_id: str) -> FigureSpec:
        """Return the stored figure contract (or rebuild it for legacy sessions)."""
        with self._store() as store:
            try:
                session = store.get_session(session_id)
            except KeyError as exc:
                raise ResearchError("not_found", f"no such research session: {session_id}") from exc
            stat = store.get_stat(session_id)
            try:
                session_root = safe_entity_root(
                    self.home / "research",
                    session.session_id,
                    "session",
                    anchor=self.home,
                )
            except ValueError as exc:
                raise ResearchError("validation_error", str(exc)) from exc
            unres_root = self.home / "research" / session.session_id
            for art in store.list_artifacts(session_id):
                if art.kind is ArtifactKind.FIGURE_SPEC:
                    try:
                        resolved = safe_confined_path(
                            session_root,
                            art.path,
                            unres_root=unres_root,
                            label="figure_spec",
                        )
                    except ValueError:
                        continue
                    if not resolved.is_file():
                        continue
                    if _sha256(resolved) != art.sha256:
                        raise ResearchError(
                            "conflict",
                            f"artifact 'figure_spec' for session {session_id} "
                            "failed SHA256 verification",
                        )
                    return load_spec(resolved)
        if stat is None:
            raise ResearchError("not_found", f"session {session_id} has no statistics")
        return build_association_spec(session, stat)

    def _session_outdir(self, session_id: str) -> Path:
        research_dir = self.home / "research"
        if research_dir.is_symlink():
            raise ResearchError("validation_error", "research root cannot be a symlink")
        research_dir.mkdir(parents=True, exist_ok=True)
        try:
            outdir = safe_entity_root(
                research_dir, session_id, "session", anchor=self.home
            )
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        outdir.mkdir(parents=True, exist_ok=True)
        return outdir

    def _drafts_outdir(self, session_id: str) -> Path:
        session_root = self._session_outdir(session_id)
        try:
            drafts_dir = safe_entity_root(
                session_root, "drafts", "figure drafts", anchor=self.home
            )
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        drafts_dir.mkdir(parents=True, exist_ok=True)
        return drafts_dir

    def _reject_symlink_traversal(
        self, raw_path: Path, resolved: Path, root: Path, what: str
    ) -> None:
        if raw_path.is_symlink():
            raise ResearchError(
                "validation_error", f"{what} path cannot be a symlink"
            )
        for anchor in (root, self.home):
            try:
                raw_rel = raw_path.relative_to(anchor)
            except ValueError:
                continue
            cursor = anchor
            for part in raw_rel.parts:
                cursor = cursor / part
                if cursor.is_symlink():
                    raise ResearchError(
                        "validation_error", f"{what} path traverses a symlink"
                    )
        cursor = root
        for part in resolved.relative_to(root).parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise ResearchError(
                    "validation_error", f"{what} path traverses a symlink"
                )

    def _home_path(
        self, raw: str | Path, what: str, *, session_id: str = ""
    ) -> Path:
        raw_path = Path(raw).expanduser()
        try:
            root = self.home.resolve()
            resolved = raw_path.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ResearchError("validation_error", f"invalid {what} path") from exc
        if resolved == root or root not in resolved.parents:
            raise ResearchError(
                "validation_error",
                f"{what} path must be inside the bacmap home directory",
            )
        self._reject_symlink_traversal(raw_path, resolved, root, what)
        parts = resolved.relative_to(root).parts
        top = parts[0]
        if top in _PROTECTED_HOME_DIRS:
            raise ResearchError(
                "validation_error",
                f"{what} path cannot reference protected bacmap directory: {top}",
            )
        if top == "research":
            allowed_sub = {"uploads", session_id} if session_id else {"uploads"}
            if len(parts) < 2 or parts[1] not in allowed_sub:
                raise ResearchError(
                    "validation_error",
                    f"{what} path cannot reference another research session or "
                    "protected research directory",
                )
        name_lower = resolved.name.lower()
        suffix_lower = resolved.suffix.lower()
        if (
            name_lower in _PROTECTED_FILENAMES
            or suffix_lower in _PROTECTED_SUFFIXES
            or ".sqlite" in name_lower
        ):
            raise ResearchError(
                "validation_error",
                f"{what} path cannot reference configuration, database, or "
                "credential files",
            )
        if what == "code" and suffix_lower not in _ALLOWED_CODE_SUFFIXES:
            raise ResearchError(
                "validation_error",
                f"unsupported figure script file extension: {resolved.suffix or '(none)'}",
            )
        return resolved

    def attach_figure(  # noqa: C901
        self,
        session_id: str,
        output: str | Path,
        *,
        code: str | Path | None = None,
        spec_path: str | Path | None = None,
        renderer: Renderer = "agent-script",
        recipe_id: str = "",
        actor: str = "cli",
    ) -> FigureArtifact:
        """Register a rendered custom figure with spec/data/code/output hashes."""
        view = self.get_session(session_id)
        if view.stat is None:
            raise ResearchError("not_found", f"session {session_id} has no statistics")
        safe_output = self._home_path(output, "output", session_id=session_id)
        safe_code = (
            self._home_path(code, "code", session_id=session_id)
            if code is not None
            else None
        )
        if spec_path is not None:
            spec = load_spec(
                self._home_path(spec_path, "spec", session_id=session_id)
            )
            if spec.kind == "forest":
                canonical = build_forest_spec(view.session, view.stat)
            elif spec.kind == "flow":
                from bacmap.store.runs import read_run

                run = read_run(view.session.run_id, self.home / "runs.sqlite")
                if run is None:
                    raise ResearchError(
                        "not_found", f"no such run: {view.session.run_id}"
                    )
                cohort_note = (
                    f"cohort {view.session.cohort_id}" if view.session.cohort_id else ""
                )
                canonical = build_flow_spec(
                    view.session,
                    view.stat,
                    run_strains=len(run.strain_ids),
                    cohort_note=cohort_note,
                )
            else:
                canonical = build_association_spec(view.session, view.stat)
            if spec.source.session_id != session_id:
                raise ResearchError(
                    "validation_error",
                    f"figure spec belongs to session {spec.source.session_id}, not {session_id}",
                )
            if (
                spec.source.run_id != canonical.source.run_id
                or spec.source.stat_sha256 != canonical.source.stat_sha256
                or spec.source.data_class != canonical.source.data_class
            ):
                raise ResearchError(
                    "validation_error",
                    "figure spec source does not match the current session statistics",
                )
            if spec.data != canonical.data:
                raise ResearchError(
                    "validation_error",
                    "figure spec data does not match the authoritative session statistics",
                )
            if spec.recipe_id and spec.recipe_id != "custom":
                try:
                    recipes.get_recipe(spec.recipe_id)
                except KeyError as exc:
                    raise ResearchError(
                        "validation_error", f"unknown figure recipe: {spec.recipe_id}"
                    ) from exc
            spec = spec.model_copy(
                update={"data": canonical.data, "source": canonical.source}
            )
        else:
            spec = build_association_spec(view.session, view.stat)
        if renderer not in {"bacmap-deterministic", "agent-script"}:
            raise ResearchError("validation_error", f"unknown figure renderer: {renderer}")
        try:
            artifact = build_artifact(
                spec,
                safe_output,
                renderer=renderer,
                code=safe_code,
            )
            artifact = artifact.model_copy(
                update={
                    "recipe_id": recipe_id
                    or ("custom" if renderer == "agent-script" else spec.recipe_id)
                }
            )
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        outdir = self._session_outdir(session_id)
        token = f"{artifact.output_sha256[:8]}-{uuid4().hex[:8]}"
        src = Path(artifact.output)
        dest = (
            src
            if src.is_relative_to(outdir)
            else outdir / f"figure_custom_{token}{src.suffix.lower()}"
        )
        created_paths: list[Path] = []
        try:
            if src != dest:
                existed = dest.exists()
                _atomic_copy(src, dest)
                if not existed:
                    created_paths.append(dest)
            updates: dict[str, str] = {"output": str(dest)}
            if artifact.code_path:
                code_src = Path(artifact.code_path)
                code_dest = (
                    code_src
                    if code_src.is_relative_to(outdir)
                    else outdir / f"figure_custom_{token}_code{code_src.suffix.lower()}"
                )
                if code_src != code_dest:
                    existed = code_dest.exists()
                    _atomic_copy(code_src, code_dest)
                    if not existed:
                        created_paths.append(code_dest)
                updates["code_path"] = str(code_dest)
            artifact = artifact.model_copy(update=updates)
            manifest_path = outdir / f"figure_custom_{token}.manifest.json"
            manifest = json.dumps(
                artifact.model_dump(mode="json", by_alias=True), ensure_ascii=False, indent=2
            )
            _atomic_write_bytes(manifest_path, (manifest + "\n").encode("utf-8"))
            created_paths.append(manifest_path)
            with self._bound() as svc, svc._store() as store:
                store.put_artifact(
                    Artifact(
                        session_id=session_id,
                        kind=ArtifactKind.FIGURE_CUSTOM,
                        path=str(dest),
                        sha256=_sha256(dest),
                        created_at=artifact.created_at,
                    )
                )
                store.put_artifact(
                    Artifact(
                        session_id=session_id,
                        kind=ArtifactKind.FIGURE_MANIFEST,
                        path=str(manifest_path),
                        sha256=_sha256(manifest_path),
                        created_at=artifact.created_at,
                    )
                )
                store.ledger(
                    session_id,
                    "figure.attached",
                    actor,
                    artifact.model_dump(mode="json", by_alias=True),
                )
            return artifact
        except BaseException:
            for created in created_paths:
                created.unlink(missing_ok=True)
            raise

    def create_draft(
        self,
        session_id: str,
        output: str | Path,
        *,
        note: str = "",
        actor: str = "cli",
    ) -> FigureDraft:
        """Record an intermediate figure draft with its hash and note."""
        view = self.get_session(session_id)
        source = self._home_path(output, "draft", session_id=session_id)
        if not source.is_file():
            raise ResearchError("validation_error", f"draft not found: {source}")
        problems = [
            p
            for p in figure_checks.validate_output(source, min_dpi=72)
            if not p.startswith("SVG 根元素必须是命名空间")
        ]
        if problems:
            raise ResearchError(
                "validation_error",
                "figure draft failed quality gate: " + "; ".join(problems),
            )
        digest = _sha256(source)
        outdir = self._drafts_outdir(session_id)
        dest = outdir / f"draft-{digest[:8]}{source.suffix.lower()}"
        if dest.is_symlink():
            raise ResearchError("validation_error", f"draft path cannot be a symlink: {dest}")
        existed = dest.exists()
        if source != dest:
            _atomic_copy(source, dest)
        try:
            draft = FigureDraft(
                draft_id=f"fd-{uuid4().hex[:12]}",
                session_id=session_id,
                path=str(dest),
                sha256=digest,
                note=note,
                status=FigureDraftStatus.DRAFT,
                created_by=actor,
                created_at=datetime.now(UTC).isoformat(),
            )
            with self._bound() as svc, svc._store() as store:
                store.create_draft(draft)
                store.ledger(
                    session_id,
                    "figure.draft",
                    actor,
                    {
                        "session_id": session_id,
                        "draft_id": draft.draft_id,
                        "path": str(dest),
                        "sha256": digest,
                        "note": note,
                        "run_id": view.session.run_id,
                    },
                )
            return draft
        except BaseException:
            if source != dest and not existed:
                dest.unlink(missing_ok=True)
            raise

    def attach_draft(
        self,
        session_id: str,
        output: str | Path,
        *,
        note: str = "",
        actor: str = "cli",
    ) -> dict[str, str]:
        """Backward-compatible dict form of :meth:`create_draft`."""
        draft = self.create_draft(session_id, output, note=note, actor=actor)
        return {
            "draft_id": draft.draft_id,
            "session_id": draft.session_id,
            "path": draft.path,
            "sha256": draft.sha256,
            "note": draft.note,
            "status": draft.status.value,
        }

    def get_draft(self, draft_id: str) -> FigureDraft:
        try:
            with self._store() as store:
                return store.get_draft(draft_id)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc

    def list_drafts(self, session_id: str, limit: int = 100) -> list[FigureDraft]:
        with self._store() as store:
            return store.list_drafts(session_id, limit=limit)

    def add_draft_feedback(
        self, draft_id: str, feedback: str, *, actor: str = "cli"
    ) -> FigureDraft:
        try:
            with self._bound() as svc, svc._store() as store:
                return store.update_draft(
                    draft_id, feedback=feedback, actor=actor
                )
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        except ValueError as exc:
            raise ResearchError("conflict", str(exc)) from exc

    def finalize_draft(
        self,
        draft_id: str,
        *,
        recipe_id: str = "custom",
        code_path: str | Path | None = None,
        actor: str = "cli",
    ) -> FigureArtifact:
        with self._bound() as svc:
            try:
                with svc._store() as store:
                    draft = store.get_draft(draft_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if draft.status is not FigureDraftStatus.DRAFT:
                raise ResearchError(
                    "conflict", f"draft {draft_id} is already {draft.status.value}"
                )
            try:
                session_root = safe_entity_root(
                    svc.home / "research",
                    draft.session_id,
                    "session",
                    anchor=svc.home,
                )
                drafts_root = safe_entity_root(
                    session_root, "drafts", "figure drafts", anchor=svc.home
                )
                draft_file = safe_confined_path(
                    drafts_root,
                    draft.path,
                    unres_root=svc.home / "research" / draft.session_id / "drafts",
                    label="draft",
                )
            except ValueError as exc:
                raise ResearchError("validation_error", str(exc)) from exc
            if not draft_file.is_file():
                raise ResearchError("not_found", f"draft file missing: {draft_id}")
            if _sha256(draft_file) != draft.sha256:
                raise ResearchError(
                    "conflict",
                    f"draft {draft_id} failed SHA256 verification",
                )
            outdir = svc.home / "research" / draft.session_id
            before = (
                {p.resolve() for p in outdir.rglob("*") if p.is_file()}
                if outdir.is_dir()
                else set()
            )
            artifact = svc.attach_figure(
                draft.session_id,
                draft_file,
                code=code_path,
                renderer="agent-script",
                recipe_id=recipe_id or "custom",
                actor=actor,
            )
            try:
                with svc._store() as store:
                    store.update_draft(
                        draft_id, status=FigureDraftStatus.FINAL, actor=actor
                    )
            except BaseException:
                if outdir.is_dir():
                    for path in outdir.rglob("*"):
                        if path.is_file() and path.resolve() not in before:
                            path.unlink(missing_ok=True)
                raise
            return artifact

    def reject_draft(
        self, draft_id: str, *, note: str = "", actor: str = "cli"
    ) -> FigureDraft:
        try:
            with self._bound() as svc, svc._store() as store:
                return store.update_draft(
                    draft_id,
                    status=FigureDraftStatus.REJECTED,
                    feedback=note,
                    actor=actor,
                )
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        except ValueError as exc:
            raise ResearchError("conflict", str(exc)) from exc

    def _render_builtin_recipe_svg(
        self, session: AnalysisSession, stat: StatResult, recipe_id: str
    ) -> tuple[FigureSpec, str]:
        if recipe_id == "association_bar":
            spec = build_association_spec(session, stat)
            return spec, render_association_svg(spec)
        if recipe_id == "forest":
            spec = build_forest_spec(session, stat)
            return spec, render_forest_svg(spec)
        if recipe_id == "strobe_flow":
            run = runs.read_run(session.run_id, self.home / "runs.sqlite")
            if run is None:
                raise ResearchError("not_found", f"no such run: {session.run_id}")
            cohort_note = f"cohort {session.cohort_id}" if session.cohort_id else ""
            spec = build_flow_spec(
                session, stat, run_strains=len(run.strain_ids), cohort_note=cohort_note
            )
            return spec, render_flow_svg(spec)
        raise ResearchError(  # pragma: no cover - guarded by registry
            "validation_error", f"recipe {recipe_id} has no builtin renderer"
        )

    def render_figure(
        self,
        session_id: str,
        recipe_id: str = "association_bar",
        *,
        actor: str = "cli",
    ) -> dict[str, str]:
        """Deterministically render a session figure with a builtin recipe.

        Only executable ``builtin`` recipes run here; container/pixi/host recipes
        and agent scripts keep the sandbox + ``attach`` path. The output is
        ``research/<session_id>/figure_<recipe>.svg`` with a ``figure.rendered``
        ledger entry, so the render is auditable like every other artifact.
        """
        try:
            recipe = recipes.get_recipe(recipe_id)
        except KeyError as exc:
            raise ResearchError("validation_error", f"unknown figure recipe: {recipe_id}") from exc
        if not recipe.executable:
            raise ResearchError(
                "validation_error", f"recipe {recipe_id} is planned and not executable"
            )
        if recipe.runtime.kind != "builtin":
            raise ResearchError(
                "validation_error",
                f"recipe {recipe_id} runs outside bacmap ({recipe.runtime.kind}); "
                "use the sandbox path and `figure attach`",
            )
        view = self.get_session(session_id)
        if view.stat is None:
            raise ResearchError("not_found", f"session {session_id} has no statistics")
        spec, svg = self._render_builtin_recipe_svg(view.session, view.stat, recipe_id)

        outdir = self._session_outdir(session_id)
        path = outdir / f"figure_{recipe_id}.svg"
        if path.is_symlink():
            raise ResearchError(
                "validation_error", f"figure output cannot be a symlink: {path}"
            )
        previous_bytes: bytes | None = path.read_bytes() if path.is_file() else None
        tmp_path = outdir / f".figure_{recipe_id}.{uuid4().hex}.tmp"
        svg_bytes = svg.encode("utf-8")
        digest = hashlib.sha256(svg_bytes).hexdigest()
        created_at = datetime.now(UTC).isoformat()
        replaced = False
        try:
            tmp_path.write_bytes(svg_bytes)
            with self._bound() as svc, svc._store() as store:
                store.put_artifact(
                    Artifact(
                        session_id=session_id,
                        kind=ArtifactKind.FIGURE,
                        path=str(path),
                        sha256=digest,
                        created_at=created_at,
                    )
                )
                store.ledger(
                    session_id,
                    "figure.rendered",
                    actor,
                    {
                        "recipe_id": recipe_id,
                        "renderer": "bacmap-deterministic",
                        "path": str(path),
                        "sha256": digest,
                        "spec_sha256": spec_sha256(spec),
                    },
                )
                os.replace(tmp_path, path)
                replaced = True
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            if replaced:
                if previous_bytes is not None:
                    _atomic_write_bytes(path, previous_bytes)
                else:
                    path.unlink(missing_ok=True)
            raise
        return {
            "session_id": session_id,
            "recipe_id": recipe_id,
            "path": str(path),
            "sha256": digest,
            "spec_sha256": spec_sha256(spec),
        }

    def ledger(self, session_id: str) -> list[dict]:
        with self._store() as store:
            return store.list_ledger(session_id)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


class ResearchObjectService:
    """P2 研究语义对象：Study/Cohort/AnalysisPlan/Claim/EvidenceEdge。"""

    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self._conn = conn

    def _object_store(self) -> ResearchObjectStore:
        return ResearchObjectStore(self.home, conn=self._conn)

    @contextmanager
    def _bound(self) -> Iterator[ResearchObjectService]:
        if self._conn is not None:
            yield self
        else:
            with research_transaction(self.home) as conn:
                yield ResearchObjectService(self.home, conn=conn)

    def create_study(
        self, question: str, pathogen_scope: str = "", data_class: int = 2,
        actor: str = "cli",
    ) -> Study:
        with self._bound() as svc, svc._object_store() as store:
            study = store.create_study(question, pathogen_scope, data_class, actor)
            store._ledger("study", study.study_id, "study.created", actor, {})
            return study

    def list_studies(self, limit: int = 50) -> list[Study]:
        with self._object_store() as store:
            return store.list_studies(limit)

    def get_study(self, study_id: str) -> Study:
        with self._object_store() as store:
            return store.get_study(study_id)

    def create_cohort(
        self, study_id: str, members: list[dict], rules: dict | None = None,
        name: str = "", actor: str = "cli",
    ) -> Cohort:
        red_hits = red_cohort_member_ids(self.home, members)
        if red_hits:
            raise ResearchError(
                "validation_error",
                "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                + ", ".join(red_hits),
            )
        with self._bound() as svc, svc._object_store() as store:
            try:
                cohort = store.create_cohort(
                    study_id, name, rules or {}, members, actor
                )
            except ValueError as exc:
                raise ResearchError("validation_error", str(exc)) from exc
            store.ensure_edge(
                "cohort", cohort.cohort_id, "COHORT_OF", "study", study_id,
                "cohort belongs to study", actor,
            )
            store._ledger("cohort", cohort.cohort_id, "cohort.created", actor, {})
            return cohort

    def preview_cohort(
        self, study_id: str, members: list[dict], rules: dict | None = None
    ) -> dict:
        """Cohort 预检：空队列/空 isolate/重复成员/缺失 run/不匹配/红灯；不写库。"""
        from bacmap.research.models import CohortMember
        from bacmap.research.store import _run_identifier_set
        from bacmap.store import runs

        with self._object_store() as store:
            store.get_study(study_id)
        parsed = [CohortMember(**m) for m in members]
        seen_iso: set[str] = set()
        seen_ds: set[str] = set()
        dup_iso: list[str] = []
        dup_ds: list[str] = []
        blank_isolates = 0
        missing_runs: list[str] = []
        mismatched_members: list[str] = []
        checked_runs: dict[str, set[str] | None] = {}
        for m in parsed:
            iso = m.isolate_id.strip()
            ds = m.dataset_id.strip()
            run_id = m.run_id.strip()
            if not iso:
                blank_isolates += 1
            else:
                if iso in seen_iso:
                    dup_iso.append(iso)
                seen_iso.add(iso)
            if ds:
                if ds in seen_ds:
                    dup_ds.append(ds)
                seen_ds.add(ds)
            if run_id:
                if run_id not in checked_runs:
                    run = runs.read_run(run_id, self.home / "runs.sqlite")
                    if run is None:
                        checked_runs[run_id] = None
                    else:
                        run_strains = list(getattr(run, "strain_ids", []) or [])
                        checked_runs[run_id] = _run_identifier_set(
                            self.home, run_strains
                        )
                run_id_set = checked_runs[run_id]
                if run_id_set is None:
                    missing_runs.append(run_id)
                elif iso or ds:
                    member_ids = {value for value in (iso, ds) if value}
                    if not (member_ids & run_id_set):
                        mismatched_members.append(f"{iso or ds} not in run {run_id}")
        red_qc_strains = red_cohort_member_ids(self.home, parsed)
        return {
            "n_members": len(parsed),
            "n_isolates": len(seen_iso),
            "n_datasets": len(seen_ds),
            "duplicate_isolates": dup_iso,
            "duplicate_datasets": dup_ds,
            "blank_isolates": blank_isolates,
            "missing_runs": missing_runs,
            "mismatched_members": mismatched_members,
            "red_qc_strains": red_qc_strains,
            "rules": rules or {},
            "ok": bool(parsed)
            and not (
                dup_iso
                or dup_ds
                or blank_isolates
                or missing_runs
                or mismatched_members
                or red_qc_strains
            ),
        }

    def freeze_cohort(self, cohort_id: str, actor: str = "cli") -> Cohort:
        with self._bound() as svc, svc._object_store() as store:
            try:
                return store.freeze_cohort(cohort_id, actor)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            except ValueError as exc:
                if "already frozen" in str(exc):
                    raise ResearchError("conflict", str(exc)) from exc
                raise ResearchError("validation_error", str(exc)) from exc

    def create_plan(
        self, study_id: str, cohort_id: str, spec: dict, actor: str = "cli"
    ) -> AnalysisPlan:
        with self._bound() as svc, svc._object_store() as store:
            plan = store.create_plan(study_id, cohort_id, spec, actor)
            store.ensure_edge(
                "plan", plan.plan_id, "PLAN_OF", "study", study_id,
                "analysis plan belongs to study", actor,
            )
            store.ensure_edge(
                "plan", plan.plan_id, "PLANS_COHORT", "cohort", cohort_id,
                "analysis plan uses cohort", actor,
            )
            store._ledger("plan", plan.plan_id, "plan.created", actor, {})
            return plan

    def update_plan(self, plan_id: str, spec: dict, actor: str = "cli") -> AnalysisPlan:
        try:
            with self._bound() as svc, svc._object_store() as store:
                return store.update_plan(plan_id, spec, actor)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        except ValueError as exc:
            if "only draft plans" in str(exc):
                raise ResearchError("conflict", str(exc)) from exc
            raise ResearchError("validation_error", str(exc)) from exc

    def freeze_plan(self, plan_id: str, actor: str = "cli") -> AnalysisPlan:
        try:
            with self._bound() as svc, svc._object_store() as store:
                return store.freeze_plan(plan_id, actor)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        except ValueError as exc:
            if "already frozen" in str(exc):
                raise ResearchError("conflict", str(exc)) from exc
            raise ResearchError("validation_error", str(exc)) from exc

    def review_session(
        self, session_id: str, *, actor: str = "cli", note: str = ""
    ) -> SessionView:
        return ResearchService(self.home, conn=self._conn).review_session(
            session_id, actor=actor, note=note
        )

    def create_claim(
        self, study_id: str, claim_type: str, wording: str,
        evidence_level: str = "E0", evidence: dict | None = None, actor: str = "cli",
    ) -> Claim:
        from bacmap.research.models import ClaimType, EvidenceLevel

        try:
            ct = ClaimType(claim_type)
            el = EvidenceLevel(evidence_level)
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        evidence_dict = dict(evidence or {})
        with self._bound() as svc, svc._object_store() as store:
            try:
                study = store.get_study(study_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            try:
                refs = validate_evidence_references(
                    svc.home, study, evidence_dict, conn=store._conn
                )
            except ValueError as exc:
                raise ResearchError("validation_error", str(exc)) from exc
            claim = store.create_claim(
                study_id, ct, wording, el, evidence_dict, actor
            )
            store.ensure_edge(
                "claim", claim.claim_id, "CLAIM_OF", "study", study_id,
                f"{ct.value} claim", actor,
            )
            for session_id in refs.session_ids:
                store.ensure_edge(
                    "claim", claim.claim_id, "SUPPORTED_BY", "session", session_id,
                    "claim evidence session", actor,
                )
            for report_id in refs.report_ids:
                store.ensure_edge(
                    "claim", claim.claim_id, "SUPPORTED_BY", "report", report_id,
                    "claim evidence report", actor,
                )
            for experiment_id in refs.experiment_ids:
                store.ensure_edge(
                    "claim", claim.claim_id, "SUPPORTED_BY", "experiment",
                    experiment_id, "claim evidence experiment", actor,
                )
            for plan_id in refs.plan_ids:
                store.ensure_edge(
                    "claim", claim.claim_id, "DERIVED_FROM", "plan", plan_id,
                    "claim evidence plan", actor,
                )
            store._ledger("claim", claim.claim_id, "claim.created", actor, {})
            return claim

    def claim_from_session(
        self,
        session_id: str,
        wording: str,
        evidence_level: str = "E2",
        actor: str = "cli",
    ) -> Claim:
        """把一个已复核会话转成 association Claim 草案（不自动 support）。"""
        from bacmap.research.models import EvidenceLevel

        with self._bound() as svc:
            service = ResearchService(svc.home, conn=svc._conn)
            try:
                view = service.get_session(session_id)
            except ResearchError:
                raise
            if not view.session.study_id:
                raise ResearchError(
                    "validation_error", "research session is not linked to a study"
                )
            if (
                view.session.status is SessionStatus.COMPLETE_TEST
                or view.session.profile is ResearchProfile.OPEN_TEST
            ):
                raise ResearchError(
                    "validation_error",
                    "cannot create a claim from an open-test/TEST/UNVERIFIED session; "
                    "require a reviewed research session",
                )
            if view.session.status is not SessionStatus.REVIEWED:
                raise ResearchError(
                    "validation_error",
                    f"session {session_id} is {view.session.status.value}; "
                    "review the session before creating a claim",
                )
            try:
                level = EvidenceLevel(evidence_level)
            except ValueError as exc:
                raise ResearchError("validation_error", str(exc)) from exc
            if view.stat is not None:
                stat_n = _finite_nonneg_int(view.stat.n)
                table_total = _table_positive_total(view.stat.table)
                if stat_n is None or stat_n <= 0 or table_total <= 0:
                    raise ResearchError(
                        "validation_error",
                        f"session {session_id} has no analyzable evidence "
                        f"(n={view.stat.n})",
                    )
                evidence = {
                    "session_id": session_id,
                    "run_id": view.session.run_id,
                    "stat": view.stat.model_dump(mode="json"),
                }
            elif view.result is not None and view.result.rows:
                if not any(
                    (_finite_nonneg_int(row.n) or 0) > 0
                    and _table_positive_total(row.table) > 0
                    for row in view.result.rows
                ):
                    raise ResearchError(
                        "validation_error",
                        f"session {session_id} has no analyzable evidence (all n=0)",
                    )
                evidence = {
                    "session_id": session_id,
                    "run_ids": list(view.session.run_ids),
                    "analysis_type": view.session.analysis_type,
                    "result": view.result.model_dump(mode="json"),
                }
            else:
                raise ResearchError(
                    "validation_error", "session has no stat or generic association result"
                )
            return svc.create_claim(
                view.session.study_id,
                "association",
                wording,
                level.value,
                evidence,
                actor,
            )

    def claim_context(self, claim_id: str) -> dict:  # noqa: C901
        """Claim + evidence edges + ledger + linked report/session payloads."""
        from bacmap.research.claims import (
            _load_verified_report,
            claim_max_data_class,
            extract_evidence_refs,
        )

        with self._object_store() as store:
            shared_conn = store._conn
            claim = store.get_claim(claim_id)
            edges = store.list_edges_for_id(claim_id)
            ledger = store.list_ledger("claim", claim_id, limit=None)
            try:
                max_class = claim_max_data_class(
                    self.home, claim, conn=shared_conn
                )
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if max_class > 2:
                raise ResearchError(
                    "validation_error",
                    f"claim {claim_id} evidence data_class=D{max_class} exceeds D2; "
                    "claim evidence export is limited to D0-D2",
                )
            evidence = claim.evidence or {}
            refs = extract_evidence_refs(evidence)
            missing_evidence: list[str] = []
            for cohort_id in refs.cohort_ids:
                try:
                    cohort = store.get_cohort(cohort_id)
                except KeyError:
                    missing_evidence.append(f"cohort:{cohort_id} is missing")
                    continue
                if cohort.study_id != claim.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence cohort {cohort_id} belongs to study "
                        f"{cohort.study_id}, not {claim.study_id}",
                    )
            for plan_id in refs.plan_ids:
                try:
                    plan = store.get_plan(plan_id)
                except KeyError:
                    missing_evidence.append(f"plan:{plan_id} is missing")
                    continue
                if plan.study_id != claim.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence plan {plan_id} belongs to study "
                        f"{plan.study_id}, not {claim.study_id}",
                    )
            for experiment_id in refs.experiment_ids:
                try:
                    experiment = store.get_experiment(experiment_id)
                except KeyError:
                    missing_evidence.append(
                        f"experiment:{experiment_id} is missing"
                    )
                    continue
                if experiment.study_id != claim.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence experiment {experiment_id} "
                        f"belongs to study {experiment.study_id}, "
                        f"not {claim.study_id}",
                    )
            for run_id in refs.run_ids:
                if runs.read_run(run_id, self.home / "runs.sqlite") is None:
                    missing_evidence.append(f"run:{run_id} is missing")
            report_payload = None
            if refs.report_ids:
                from bacmap.research.hotspots import HotspotStore

                with HotspotStore(self.home, conn=shared_conn) as hotspot_store:
                    for report_id in refs.report_ids:
                        try:
                            report, actual = _load_verified_report(
                                self.home, report_id, conn=shared_conn
                            )
                        except KeyError as exc:
                            if "outside" in str(exc):
                                raise ResearchError("validation_error", str(exc)) from exc
                            missing_evidence.append(f"report:{report_id} is missing")
                            continue
                        except ValueError as exc:
                            raise ResearchError("conflict", str(exc)) from exc
                        if refs.hotspot_id and report.hotspot_id != refs.hotspot_id:
                            raise ResearchError(
                                "validation_error",
                                f"claim {claim_id} report {report_id} belongs to hotspot "
                                f"{report.hotspot_id}, not {refs.hotspot_id}",
                            )
                        if refs.report_sha256 and refs.report_sha256 != actual:
                            raise ResearchError(
                                "conflict",
                                f"claim {claim_id} report_sha256 for {report_id} does not "
                                f"match the report ({actual})",
                            )
                        promotion = hotspot_store.latest_promotion(report.hotspot_id)
                        promoted_study = str(promotion.get("study_id") or "")
                        if promoted_study and promoted_study != claim.study_id:
                            raise ResearchError(
                                "validation_error",
                                f"claim {claim_id} hotspot {report.hotspot_id} is promoted to "
                                f"study {promoted_study}, not {claim.study_id}",
                            )
                        if report_payload is None:
                            report_payload = report.model_dump(mode="json")
                            report_payload["download_url"] = (
                                f"/api/v1/research/hotspots/{report.hotspot_id}/report.md"
                                f"?report_id={report_id}"
                            )
            session_payload = None
            session_service = ResearchService(self.home, conn=shared_conn)
            for session_id in refs.session_ids:
                try:
                    view = session_service.get_session(session_id)
                except ResearchError:
                    missing_evidence.append(f"session:{session_id} is missing")
                    continue
                if view.session.study_id != claim.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence session {session_id} belongs to study "
                        f"{view.session.study_id or '(none)'}, not {claim.study_id}",
                    )
                if (
                    view.session.profile is ResearchProfile.OPEN_TEST
                    or view.session.status is SessionStatus.COMPLETE_TEST
                ):
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence session {session_id} is "
                        "open-test/TEST/UNVERIFIED",
                    )
                if view.session.status is not SessionStatus.REVIEWED:
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence session {session_id} is "
                        f"{view.session.status.value}; review it before citing",
                    )
                if view.stat is not None:
                    stat_n = _finite_nonneg_int(view.stat.n)
                    stat_total = _table_positive_total(view.stat.table)
                    if stat_n is None or stat_n <= 0 or stat_total <= 0:
                        raise ResearchError(
                            "validation_error",
                            f"claim {claim_id} evidence session {session_id} has no "
                            "analyzable evidence",
                        )
                elif view.result is None or not any(
                    (_finite_nonneg_int(row.n) or 0) > 0
                    and _table_positive_total(row.table) > 0
                    for row in view.result.rows
                ):
                    raise ResearchError(
                        "validation_error",
                        f"claim {claim_id} evidence session {session_id} has no "
                        "analyzable evidence",
                    )
                if session_payload is None:
                    session_payload = view.model_dump(mode="json")
            ref_rows = store.list_claim_references_with_details(claim_id)

        return {
            "claim": claim.model_dump(mode="json"),
            "edges": [edge.model_dump(mode="json") for edge in edges],
            "ledger": ledger,
            "report": report_payload,
            "session": session_payload,
            "references": ref_rows,
            "missing_evidence": sorted(dict.fromkeys(missing_evidence)),
        }

    def review_claim(
        self, claim_id: str, decision: str, message: str = "", actor: str = "cli"
    ) -> Claim:
        try:
            with self._bound() as svc, svc._object_store() as store:
                return store.review_claim(claim_id, decision, message, actor)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        except ValueError as exc:
            raise ResearchError("conflict", str(exc)) from exc

    def record_experiment(
        self,
        plan_id: str,
        status: str,
        run_ids: list[str] | None = None,
        outcome: dict | None = None,
        deviation: str = "",
        actor: str = "cli",
    ) -> Experiment:
        """记录一次实际执行：成功/失败/阴性/偏离，并绑定冻结计划哈希。"""
        from bacmap.research.models import ExperimentStatus

        try:
            exp_status = ExperimentStatus(status)
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        if exp_status is ExperimentStatus.DEVIATED and not deviation.strip():
            raise ResearchError(
                "validation_error", "deviated experiment requires a deviation note"
            )
        cleaned_runs = [str(item).strip() for item in (run_ids or []) if str(item).strip()]
        with self._bound() as svc, svc._object_store() as store:
            try:
                plan = store.get_plan(plan_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if plan.status.value != "frozen":
                raise ResearchError("conflict", f"plan {plan_id} is not frozen")
            try:
                cohort = store.get_cohort(plan.cohort_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if cohort.status.value != "frozen":
                raise ResearchError(
                    "conflict", f"cohort {plan.cohort_id} is not frozen"
                )
            if compute_cohort_snapshot_hash(
                cohort.study_id, cohort.rules, list(cohort.members)
            ) != cohort.snapshot_hash:
                raise ResearchError(
                    "conflict",
                    f"cohort {cohort.cohort_id} snapshot hash does not match "
                    "its members",
                )
            expected_hash = compute_plan_hash(
                plan.study_id, plan.cohort_id, cohort.snapshot_hash, plan.spec
            )
            if expected_hash != plan.plan_hash:
                raise ResearchError(
                    "conflict",
                    f"plan {plan_id} hash does not match the frozen cohort snapshot",
                )
            red_hits = red_cohort_member_ids(self.home, cohort.members)
            if red_hits:
                raise ResearchError(
                    "conflict",
                    "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                    + ", ".join(red_hits),
                )
            study = store.get_study(plan.study_id)
            required_dc = _required_metadata_data_class(plan.spec)
            if required_dc > int(study.data_class):
                raise ResearchError(
                    "validation_error",
                    f"metadata exposure requires data_class=D{required_dc} but "
                    f"study {study.study_id} is D{study.data_class}",
                )
            for run_id in dict.fromkeys(cleaned_runs):
                run = runs.read_run(run_id, self.home / "runs.sqlite")
                if run is None:
                    raise ResearchError("not_found", f"no such run: {run_id}")
                if not run_belongs_to_cohort(
                    self.home, cohort, run_id, require_all_strains=False
                ):
                    raise ResearchError(
                        "conflict",
                        f"run {run_id} is outside plan cohort {cohort.cohort_id}",
                    )
            experiment = store.create_experiment(
                plan.study_id,
                plan.plan_id,
                expected_hash,
                exp_status,
                cleaned_runs,
                outcome or {},
                deviation.strip(),
                actor,
            )
            store.ensure_edge(
                "experiment", experiment.experiment_id, "TESTS", "plan", plan.plan_id,
                f"experiment status={exp_status.value}", actor,
            )
            store.ensure_edge(
                "experiment", experiment.experiment_id, "EXPERIMENT_OF", "study",
                plan.study_id, "experiment belongs to study", actor,
            )
            store._ledger(
                "experiment", experiment.experiment_id,
                f"experiment.{exp_status.value}",
                actor,
                {
                    "plan_id": plan.plan_id,
                    "plan_hash": expected_hash,
                    "run_ids": experiment.run_ids,
                    "deviation": experiment.deviation,
                },
            )
            return experiment

    def list_experiments(
        self, study_id: str | None = None, plan_id: str | None = None, limit: int = 100
    ) -> list[Experiment]:
        with self._object_store() as store:
            return store.list_experiments(study_id, plan_id, limit)

    def publication_readiness(self, study_id: str) -> dict:
        from bacmap.research.publication import publication_readiness

        return publication_readiness(self.home, study_id, conn=self._conn)

    def run_plan(  # noqa: C901
        self, plan_id: str, actor: str = "cli", profile: ResearchProfile | None = None
    ) -> SessionView:
        """执行已冻结计划：P1 AMR recipe 绑定到 Study/Cohort/Plan。"""
        with self._bound() as svc, svc._object_store() as store:
            try:
                plan = store.get_plan(plan_id)
                cohort = store.get_cohort(plan.cohort_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if plan.status.value != "frozen":
                raise ResearchError("conflict", f"plan {plan_id} is not frozen")
            if cohort.status.value != "frozen":
                raise ResearchError(
                    "conflict", f"cohort {plan.cohort_id} is not frozen"
                )
            if cohort.study_id != plan.study_id:
                raise ResearchError(
                    "conflict",
                    f"cohort {plan.cohort_id} does not belong to plan study "
                    f"{plan.study_id}",
                )
            if compute_cohort_snapshot_hash(
                cohort.study_id, cohort.rules, list(cohort.members)
            ) != cohort.snapshot_hash:
                raise ResearchError(
                    "conflict",
                    f"cohort {cohort.cohort_id} snapshot hash does not match "
                    "its members",
                )
            expected_hash = compute_plan_hash(
                plan.study_id, plan.cohort_id, cohort.snapshot_hash, plan.spec
            )
            if expected_hash != plan.plan_hash:
                raise ResearchError(
                    "conflict",
                    f"plan {plan_id} hash does not match the frozen cohort snapshot",
                )
            red_hits = red_cohort_member_ids(self.home, cohort.members)
            if red_hits:
                raise ResearchError(
                    "conflict",
                    "以下基因组未通过 CheckM2 质控（红色），禁止纳入研究队列："
                    + ", ".join(red_hits),
                )
            study = store.get_study(plan.study_id)
            required_dc = _required_metadata_data_class(plan.spec)
            if required_dc > int(study.data_class):
                raise ResearchError(
                    "validation_error",
                    f"metadata exposure requires data_class=D{required_dc} but "
                    f"study {study.study_id} is D{study.data_class}",
                )
            spec = plan.spec
            generic = bool(spec.get("exposures")) or spec.get("analysis_type") not in (
                None,
                "",
                "association",
            )
            if generic:
                spec_cohort = str(spec.get("cohort_id") or "").strip()
                if spec_cohort and spec_cohort != plan.cohort_id:
                    raise ResearchError(
                        "validation_error",
                        f"plan spec cohort {spec_cohort} does not match plan cohort "
                        f"{plan.cohort_id}",
                    )
                explicit_runs = _string_id_list(spec.get("run_ids"))
                if spec.get("run_id"):
                    explicit_runs.append(str(spec["run_id"]).strip())
                for run_id in dict.fromkeys(explicit_runs):
                    run = runs.read_run(run_id, self.home / "runs.sqlite")
                    if run is None:
                        raise ResearchError("not_found", f"no such run: {run_id}")
                    if not run_belongs_to_cohort(
                        self.home, cohort, run_id, require_all_strains=False
                    ):
                        raise ResearchError(
                            "conflict",
                            f"run {run_id} is outside frozen cohort "
                            f"{cohort.cohort_id}",
                        )
                request = CreateSessionRequest(
                    analysis_type=str(spec.get("analysis_type") or "association"),
                    spec=spec,
                    study_id=plan.study_id,
                    cohort_id=plan.cohort_id,
                    plan_id=plan.plan_id,
                    run_ids=list(explicit_runs),
                )
            else:
                missing = [k for k in ("run_id", "gene", "test_name") if not spec.get(k)]
                if missing:
                    raise ResearchError(
                        "validation_error",
                        f"P1 AMR recipe needs spec fields {missing}",
                    )
                run_id = str(spec["run_id"]).strip()
                run = runs.read_run(run_id, self.home / "runs.sqlite")
                if run is None:
                    raise ResearchError("not_found", f"no such run: {run_id}")
                if not run_belongs_to_cohort(
                    self.home, cohort, run_id, require_all_strains=True
                ):
                    raise ResearchError(
                        "conflict",
                        f"plan {plan_id} run {run_id} strains are outside frozen "
                        f"cohort {cohort.cohort_id} snapshot",
                    )
                request = CreateSessionRequest(
                    run_id=run_id,
                    gene=str(spec["gene"]),
                    test_name=str(spec["test_name"]),
                    study_id=plan.study_id,
                    cohort_id=plan.cohort_id,
                    plan_id=plan.plan_id,
                )
            view = ResearchService(svc.home, conn=svc._conn).create_session(
                request,
                actor=actor,
                profile=profile or ResearchProfile.RESEARCH,
            )
            if view.session.run_id:
                store.ensure_edge(
                    "session", view.session.session_id, "USES_RUN", "run",
                    view.session.run_id, "P1 AMR recipe", actor,
                )
            store.ensure_edge(
                "session", view.session.session_id, "DERIVED_FROM", "plan",
                plan.plan_id, "frozen analysis plan", actor,
            )
            store._ledger(
                "plan", plan.plan_id, "plan.executed", actor,
                {"session_id": view.session.session_id},
            )
            return view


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
        members: list[dict] | None = None,
        plan_spec: dict | None = None,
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
        members: list[dict] | None = None,
        plan_spec: dict | None = None,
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

    def _members_from_runs(self, run_ids: list[str]) -> list[dict]:
        from bacmap.store import runs as runs_store

        members: list[dict] = []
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
