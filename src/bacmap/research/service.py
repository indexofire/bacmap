"""Research Workbench P1 服务：session → stat → figure/report/manuscript。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from bacmap.research import recipes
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
    AnalysisSession,
    Artifact,
    ArtifactKind,
    AssociationResult,
    CreateSessionRequest,
    FigureDraft,
    FigureDraftStatus,
    ResearchCapabilities,
    ResearchError,
    ResearchProfile,
    ResearchRequest,
    ResearchRequestStatus,
    SessionStatus,
    SessionView,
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
    ResearchObjectStore,
    ResearchStore,
    compute_plan_hash,
    research_transaction,
)
from bacmap.store import runs
from bacmap.tools.spec import DataClass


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

    def _resolve_session_data_class(self, request: CreateSessionRequest) -> int:
        """Validate Study/Cohort/Plan binding and derive the session data class.

        Legacy P1 sessions hardcoded D2 even when linked to a D3/D4 Study; now
        the Study's declared data class is inherited and mismatched links are
        rejected instead of writing dangling evidence edges.
        """
        with self._objects() as objects:
            if not request.study_id:
                if request.cohort_id and request.plan_id:
                    try:
                        plan = objects.get_plan(request.plan_id)
                    except KeyError as exc:
                        raise ResearchError("not_found", str(exc)) from exc
                    if plan.cohort_id != request.cohort_id:
                        raise ResearchError(
                            "validation_error",
                            f"plan {request.plan_id} references cohort {plan.cohort_id}, "
                            f"not {request.cohort_id}",
                        )
                return int(DataClass.D2)
            try:
                study = objects.get_study(request.study_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if request.cohort_id:
                try:
                    cohort = objects.get_cohort(request.cohort_id)
                except KeyError as exc:
                    raise ResearchError("not_found", str(exc)) from exc
                if cohort.study_id != study.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"cohort {request.cohort_id} does not belong to study {study.study_id}",
                    )
            if request.plan_id:
                try:
                    plan = objects.get_plan(request.plan_id)
                except KeyError as exc:
                    raise ResearchError("not_found", str(exc)) from exc
                if plan.study_id != study.study_id:
                    raise ResearchError(
                        "validation_error",
                        f"plan {request.plan_id} does not belong to study {study.study_id}",
                    )
                if request.cohort_id and plan.cohort_id != request.cohort_id:
                    raise ResearchError(
                        "validation_error",
                        f"plan {request.plan_id} references cohort {plan.cohort_id}, "
                        f"not {request.cohort_id}",
                    )
            return int(study.data_class)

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
        data_class = self._resolve_session_data_class(request)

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
        outdir = self.home / "research" / session_id
        outdir.mkdir(parents=True, exist_ok=True)

        fig_path = outdir / "figure.svg"
        fig_path.write_text(render_association_svg(
            build_association_spec(
                AnalysisSession(
                    session_id=session_id,
                    run_id=run_id,
                    gene=gene,
                    test_name=test_name,
                    profile=p,
                    status=status,
                    data_class=data_class,
                    created_by=actor,
                    created_at=stat.created_at,
                    updated_at=stat.created_at,
                    label=label,
                    study_id=request.study_id,
                    cohort_id=request.cohort_id,
                    plan_id=request.plan_id,
                ),
                stat,
            )
        ), encoding="utf-8")
        report_path = outdir / "report.md"
        manuscript_path = outdir / "manuscript.md"
        spec_path = outdir / "figure_spec.json"

        with self._store() as store:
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
                study_id=request.study_id,
                cohort_id=request.cohort_id,
                plan_id=request.plan_id,
                payload={"p1": True, "note": request.note},
            )
            report_path.write_text(render_report_markdown(session, stat), encoding="utf-8")
            manuscript_path.write_text(
                render_manuscript_markdown(session, stat), encoding="utf-8"
            )
            write_spec(build_association_spec(session, stat), spec_path)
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
                    "study_id": request.study_id,
                    "cohort_id": request.cohort_id,
                    "plan_id": request.plan_id,
                },
            )
            if request.study_id:
                with self._objects() as objects:
                    objects.ensure_edge(
                        "session", session_id, "PART_OF", "study",
                        request.study_id, "research session belongs to study", actor,
                    )
                    if request.cohort_id:
                        objects.ensure_edge(
                            "session", session_id, "USES_COHORT", "cohort",
                            request.cohort_id, "session uses cohort", actor,
                        )
                    if request.plan_id:
                        objects.ensure_edge(
                            "session", session_id, "GENERATED_BY", "plan",
                            request.plan_id, "session executes analysis plan", actor,
                        )
            return SessionView(
                session=session,
                stat=stat,
                artifacts=store.list_artifacts(session_id),
            )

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
        if request.cohort_id:
            spec_cohort = str(spec.get("cohort_id") or "").strip()
            if spec_cohort and spec_cohort != request.cohort_id:
                raise ResearchError(
                    "validation_error",
                    f"spec cohort {spec_cohort} does not match request cohort "
                    f"{request.cohort_id}",
                )
            spec.setdefault("cohort_id", request.cohort_id)
        if request.run_ids:
            spec.setdefault("run_ids", list(request.run_ids))
        result = analyze_association(self.home, spec, request, conn=self._conn)
        session_id = f"rs-{uuid4().hex[:12]}"
        created_at = datetime.now(UTC).isoformat()
        run_ids = [str(item) for item in result.scope.get("run_ids", [])]
        if not run_ids:
            run_ids = [str(item) for item in request.run_ids if str(item)]
        if not run_ids and request.run_id:
            run_ids = [request.run_id]
        exposures = [row.exposure for row in result.rows]
        outcomes = [row.outcome for row in result.rows]
        gene = exposures[0] if exposures else "通用关联"
        test_name = outcomes[0] if outcomes else "多表型"
        data_class = self._resolve_session_data_class(request)
        status = (
            SessionStatus.COMPLETE_TEST
            if profile is ResearchProfile.OPEN_TEST
            else SessionStatus.REVIEW_REQUIRED
        )
        label = "TEST/UNVERIFIED" if status is SessionStatus.COMPLETE_TEST else "REVIEW REQUIRED"
        outdir = self.home / "research" / session_id
        outdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "analysis_type": spec.get("analysis_type", "association"),
            "spec": spec,
            "run_ids": run_ids,
            "result": result.model_dump(mode="json"),
            "note": request.note,
            "p1": False,
        }
        with self._store() as store:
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
                study_id=request.study_id,
                cohort_id=request.cohort_id,
                plan_id=request.plan_id,
                payload=payload,
            )
            report_path = outdir / "report.md"
            manuscript_path = outdir / "manuscript.md"
            report_path.write_text(
                render_generic_report_markdown(session, result), encoding="utf-8"
            )
            manuscript_path.write_text(
                render_generic_manuscript_markdown(session, result), encoding="utf-8"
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
                    "study_id": request.study_id,
                    "cohort_id": request.cohort_id,
                    "plan_id": request.plan_id,
                },
            )
            if request.study_id:
                with self._objects() as objects:
                    objects.ensure_edge(
                        "session", session_id, "PART_OF", "study",
                        request.study_id, "generic research session belongs to study", actor,
                    )
                    if request.cohort_id:
                        objects.ensure_edge(
                            "session", session_id, "USES_COHORT", "cohort",
                            request.cohort_id, "session uses cohort", actor,
                        )
                    if request.plan_id:
                        objects.ensure_edge(
                            "session", session_id, "GENERATED_BY", "plan",
                            request.plan_id, "session executes analysis plan", actor,
                        )
                    for run_id in run_ids:
                        objects.ensure_edge(
                            "session", session_id, "USES_RUN", "run",
                            run_id, "generic research session input run", actor,
                        )
            return SessionView(
                session=session,
                stat=None,
                result=result,
                artifacts=store.list_artifacts(session_id),
            )

    def get_session(self, session_id: str) -> SessionView:
        with ResearchStore(self.home) as store:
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

    def list_sessions(self, limit: int = 50) -> list[AnalysisSession]:
        with ResearchStore(self.home) as store:
            return store.list_sessions(limit)

    def read_artifact(self, session_id: str, kind: str) -> Path:
        try:
            k = ArtifactKind(kind)
        except ValueError as exc:
            raise ResearchError("validation_error", f"unknown artifact kind: {kind}") from exc
        with ResearchStore(self.home) as store:
            try:
                session = store.get_session(session_id)
            except KeyError as exc:
                raise ResearchError("not_found", f"no such research session: {session_id}") from exc
            for art in store.list_artifacts(session_id):
                if art.kind is k:
                    path = Path(art.path)
                    if path.is_file() and path.is_relative_to(self.home / "research"):
                        return path
            raise ResearchError(
                "not_found", f"artifact {kind!r} not found for session {session.session_id}"
            )

    def figure_spec(self, session_id: str) -> FigureSpec:
        """Return the stored figure contract (or rebuild it for legacy sessions)."""
        with ResearchStore(self.home) as store:
            try:
                session = store.get_session(session_id)
            except KeyError as exc:
                raise ResearchError("not_found", f"no such research session: {session_id}") from exc
            stat = store.get_stat(session_id)
            for art in store.list_artifacts(session_id):
                if art.kind is ArtifactKind.FIGURE_SPEC:
                    path = Path(art.path)
                    if path.is_file():
                        return load_spec(path)
        if stat is None:
            raise ResearchError("not_found", f"session {session_id} has no statistics")
        return build_association_spec(session, stat)

    def attach_figure(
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
        spec = (
            load_spec(spec_path)
            if spec_path is not None
            else build_association_spec(view.session, view.stat)
        )
        if spec.source.session_id != session_id:
            raise ResearchError(
                "validation_error",
                f"figure spec belongs to session {spec.source.session_id}, not {session_id}",
            )
        if renderer not in {"bacmap-deterministic", "agent-script"}:
            raise ResearchError("validation_error", f"unknown figure renderer: {renderer}")
        try:
            artifact = build_artifact(
                spec,
                output,
                renderer=renderer,
                code=code,
            )
            artifact = artifact.model_copy(
                update={
                    "recipe_id": recipe_id
                    or ("custom" if renderer == "agent-script" else spec.recipe_id)
                }
            )
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        outdir = self.home / "research" / session_id
        outdir.mkdir(parents=True, exist_ok=True)
        token = f"{artifact.output_sha256[:8]}-{uuid4().hex[:8]}"
        src = Path(artifact.output)
        dest = (
            src
            if src.is_relative_to(outdir)
            else outdir / f"figure_custom_{token}{src.suffix.lower()}"
        )
        if src != dest:
            shutil.copy2(src, dest)
        updates: dict[str, str] = {"output": str(dest)}
        if artifact.code_path:
            code_src = Path(artifact.code_path)
            code_dest = (
                code_src
                if code_src.is_relative_to(outdir)
                else outdir / f"figure_custom_{token}_code{code_src.suffix.lower()}"
            )
            if code_src != code_dest:
                shutil.copy2(code_src, code_dest)
            updates["code_path"] = str(code_dest)
        artifact = artifact.model_copy(update=updates)
        manifest_path = outdir / f"figure_custom_{token}.manifest.json"
        manifest = json.dumps(
            artifact.model_dump(mode="json", by_alias=True), ensure_ascii=False, indent=2
        )
        manifest_path.write_text(manifest + "\n", encoding="utf-8")
        with ResearchStore(self.home) as store:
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
        source = Path(output).expanduser().resolve()
        if not source.is_file():
            raise ResearchError("validation_error", f"draft not found: {source}")
        digest = _sha256(source)
        outdir = self.home / "research" / session_id / "drafts"
        outdir.mkdir(parents=True, exist_ok=True)
        dest = outdir / f"draft-{digest[:8]}{source.suffix.lower()}"
        if source != dest:
            shutil.copy2(source, dest)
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
        with ResearchStore(self.home) as store:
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
            with ResearchStore(self.home) as store:
                return store.get_draft(draft_id)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc

    def list_drafts(self, session_id: str, limit: int = 100) -> list[FigureDraft]:
        with ResearchStore(self.home) as store:
            return store.list_drafts(session_id, limit=limit)

    def add_draft_feedback(
        self, draft_id: str, feedback: str, *, actor: str = "cli"
    ) -> FigureDraft:
        try:
            with ResearchStore(self.home) as store:
                return store.update_draft(draft_id, feedback=feedback, actor=actor)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc

    def finalize_draft(
        self,
        draft_id: str,
        *,
        recipe_id: str = "custom",
        code_path: str | Path | None = None,
        actor: str = "cli",
    ) -> FigureArtifact:
        try:
            with ResearchStore(self.home) as store:
                draft = store.get_draft(draft_id)
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc
        if draft.status is not FigureDraftStatus.DRAFT:
            raise ResearchError(
                "conflict", f"draft {draft_id} is already {draft.status.value}"
            )
        artifact = self.attach_figure(
            draft.session_id,
            draft.path,
            code=code_path,
            renderer="agent-script",
            recipe_id=recipe_id or "custom",
            actor=actor,
        )
        with ResearchStore(self.home) as store:
            store.update_draft(
                draft_id, status=FigureDraftStatus.FINAL, actor=actor
            )
        return artifact

    def reject_draft(
        self, draft_id: str, *, note: str = "", actor: str = "cli"
    ) -> FigureDraft:
        try:
            with ResearchStore(self.home) as store:
                return store.update_draft(
                    draft_id,
                    status=FigureDraftStatus.REJECTED,
                    feedback=note,
                    actor=actor,
                )
        except KeyError as exc:
            raise ResearchError("not_found", str(exc)) from exc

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
        session, stat = view.session, view.stat
        if recipe_id == "association_bar":
            spec = build_association_spec(session, stat)
            svg = render_association_svg(spec)
        elif recipe_id == "forest":
            spec = build_forest_spec(session, stat)
            svg = render_forest_svg(spec)
        elif recipe_id == "strobe_flow":
            run = runs.read_run(session.run_id, self.home / "runs.sqlite")
            if run is None:
                raise ResearchError("not_found", f"no such run: {session.run_id}")
            cohort_note = ""
            if session.cohort_id:
                cohort_note = f"cohort {session.cohort_id}"
            spec = build_flow_spec(
                session, stat, run_strains=len(run.strain_ids), cohort_note=cohort_note
            )
            svg = render_flow_svg(spec)
        else:  # pragma: no cover - guarded by the registry above
            raise ResearchError("validation_error", f"recipe {recipe_id} has no builtin renderer")

        outdir = self.home / "research" / session_id
        outdir.mkdir(parents=True, exist_ok=True)
        path = outdir / f"figure_{recipe_id}.svg"
        path.write_text(svg, encoding="utf-8")
        digest = _sha256(path)
        created_at = datetime.now(UTC).isoformat()
        with ResearchStore(self.home) as store:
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
        return {
            "session_id": session_id,
            "recipe_id": recipe_id,
            "path": str(path),
            "sha256": digest,
            "spec_sha256": spec_sha256(spec),
        }

    def ledger(self, session_id: str) -> list[dict]:
        with ResearchStore(self.home) as store:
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

    def create_study(
        self, question: str, pathogen_scope: str = "", data_class: int = 2,
        actor: str = "cli",
    ):
        with self._object_store() as store:
            study = store.create_study(question, pathogen_scope, data_class, actor)
            store._ledger("study", study.study_id, "study.created", actor, {})
            return study

    def list_studies(self, limit: int = 50):
        with self._object_store() as store:
            return store.list_studies(limit)

    def get_study(self, study_id: str):
        with self._object_store() as store:
            return store.get_study(study_id)

    def create_cohort(
        self, study_id: str, members: list[dict], rules: dict | None = None,
        name: str = "", actor: str = "cli",
    ):
        with self._object_store() as store:
            try:
                cohort = store.create_cohort(study_id, name, rules or {}, members, actor)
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
        """Cohort 预检：重复成员、缺失 run、孤立数据集；不写库。"""
        from bacmap.research.models import CohortMember
        from bacmap.store import runs

        with self._object_store() as store:
            store.get_study(study_id)
        parsed = [CohortMember(**m) for m in members]
        seen_iso: set[str] = set()
        seen_ds: set[str] = set()
        dup_iso: list[str] = []
        dup_ds: list[str] = []
        missing_runs: list[str] = []
        for m in parsed:
            if m.isolate_id in seen_iso:
                dup_iso.append(m.isolate_id)
            seen_iso.add(m.isolate_id)
            if m.dataset_id:
                if m.dataset_id in seen_ds:
                    dup_ds.append(m.dataset_id)
                seen_ds.add(m.dataset_id)
            if m.run_id and runs.read_run(m.run_id, self.home / "runs.sqlite") is None:
                missing_runs.append(m.run_id)
        return {
            "n_members": len(parsed),
            "n_isolates": len(seen_iso),
            "n_datasets": len(seen_ds),
            "duplicate_isolates": dup_iso,
            "duplicate_datasets": dup_ds,
            "missing_runs": missing_runs,
            "rules": rules or {},
            "ok": not (dup_iso or dup_ds or missing_runs),
        }

    def freeze_cohort(self, cohort_id: str, actor: str = "cli"):
        with self._object_store() as store:
            try:
                return store.freeze_cohort(cohort_id, actor)
            except ValueError as exc:
                if "already frozen" in str(exc):
                    raise
                raise ResearchError("validation_error", str(exc)) from exc

    def create_plan(
        self, study_id: str, cohort_id: str, spec: dict, actor: str = "cli"
    ):

        with self._object_store() as store:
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

    def update_plan(self, plan_id: str, spec: dict, actor: str = "cli"):

        with self._object_store() as store:
            return store.update_plan(plan_id, spec, actor)

    def freeze_plan(self, plan_id: str, actor: str = "cli"):

        with self._object_store() as store:
            return store.freeze_plan(plan_id, actor)

    def create_claim(
        self, study_id: str, claim_type: str, wording: str,
        evidence_level: str = "E0", evidence: dict | None = None, actor: str = "cli",
    ):
        from bacmap.research.models import ClaimType, EvidenceLevel

        try:
            ct = ClaimType(claim_type)
            el = EvidenceLevel(evidence_level)
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        with self._object_store() as store:
            claim = store.create_claim(study_id, ct, wording, el, evidence or {}, actor)
            store.ensure_edge(
                "claim", claim.claim_id, "CLAIM_OF", "study", study_id,
                f"{ct.value} claim", actor,
            )
            session_id = str((evidence or {}).get("session_id") or "")
            if session_id:
                store.ensure_edge(
                    "claim", claim.claim_id, "SUPPORTED_BY", "session", session_id,
                    "claim evidence session", actor,
                )
            store._ledger("claim", claim.claim_id, "claim.created", actor, {})
            return claim

    def claim_from_session(
        self,
        session_id: str,
        wording: str,
        evidence_level: str = "E2",
        actor: str = "cli",
    ):
        """把一个 P1 AMR 会话转成 association Claim 草案（不自动 support）。"""
        from bacmap.research.models import EvidenceLevel

        view = ResearchService(self.home).get_session(session_id)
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
        try:
            level = EvidenceLevel(evidence_level)
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        if view.stat is not None:
            evidence = {
                "session_id": session_id,
                "run_id": view.session.run_id,
                "stat": view.stat.model_dump(mode="json"),
            }
        elif view.result is not None and view.result.rows:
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
        return self.create_claim(
            view.session.study_id,
            "association",
            wording,
            level.value,
            evidence,
            actor,
        )

    def claim_context(self, claim_id: str) -> dict:
        """Claim + evidence edges + ledger + linked report/session payloads."""

        with self._object_store() as store:
            claim = store.get_claim(claim_id)
            edges = store.list_edges_for_id(claim_id)
            ledger = store.list_ledger("claim", claim_id, limit=50)
        evidence = claim.evidence or {}
        report_payload = None
        hotspot_id = str(evidence.get("hotspot_id") or "")
        report_id = str(evidence.get("report_id") or "")
        if hotspot_id and report_id:
            try:
                from bacmap.research.hotspot_report import read_hotspot_report

                report, _path, _text = read_hotspot_report(
                    self.home, hotspot_id, report_id
                )
                report_payload = report.model_dump(mode="json")
                report_payload["download_url"] = (
                    f"/api/v1/research/hotspots/{hotspot_id}/report.md"
                    f"?report_id={report_id}"
                )
            except KeyError:
                report_payload = None
        session_payload = None
        session_id = str(evidence.get("session_id") or "")
        if session_id:
            try:
                session_payload = ResearchService(self.home).get_session(
                    session_id
                ).model_dump(mode="json")
            except ResearchError:
                session_payload = None
        from bacmap.research.references import ReferenceService

        return {
            "claim": claim.model_dump(mode="json"),
            "edges": [edge.model_dump(mode="json") for edge in edges],
            "ledger": ledger,
            "report": report_payload,
            "session": session_payload,
            "references": ReferenceService(self.home).claim_references(claim_id),
        }

    def review_claim(
        self, claim_id: str, decision: str, message: str = "", actor: str = "cli"
    ):
        from bacmap.research.claims import validate_claim

        try:
            with self._object_store() as store:
                validate_claim(store.get_claim(claim_id), decision)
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
    ):
        """记录一次实际执行：成功/失败/阴性/偏离，并绑定冻结计划哈希。"""
        from bacmap.research.models import ExperimentStatus

        try:
            exp_status = ExperimentStatus(status)
        except ValueError as exc:
            raise ResearchError("validation_error", str(exc)) from exc
        if exp_status is ExperimentStatus.DEVIATED and not deviation.strip():
            raise ResearchError("validation_error", "deviated experiment requires a deviation note")
        with self._object_store() as store:
            try:
                plan = store.get_plan(plan_id)
            except KeyError as exc:
                raise ResearchError("not_found", str(exc)) from exc
            if plan.status.value != "frozen":
                raise ResearchError("conflict", f"plan {plan_id} is not frozen")
            experiment = store.create_experiment(
                plan.study_id,
                plan.plan_id,
                plan.plan_hash,
                exp_status,
                list(run_ids or []),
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
                "experiment", experiment.experiment_id, f"experiment.{exp_status.value}",
                actor,
                {
                    "plan_id": plan.plan_id,
                    "plan_hash": plan.plan_hash,
                    "run_ids": experiment.run_ids,
                    "deviation": experiment.deviation,
                },
            )
            return experiment

    def list_experiments(
        self, study_id: str | None = None, plan_id: str | None = None, limit: int = 100
    ):

        with self._object_store() as store:
            return store.list_experiments(study_id, plan_id, limit)

    def publication_readiness(self, study_id: str) -> dict:
        from bacmap.research.publication import publication_readiness

        return publication_readiness(self.home, study_id)

    def run_plan(self, plan_id: str, actor: str = "cli", profile: ResearchProfile | None = None):
        """执行已冻结计划：P1 AMR recipe 绑定到 Study/Cohort/Plan。"""

        with self._object_store() as store:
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
            expected_hash = compute_plan_hash(
                plan.study_id, plan.cohort_id, cohort.snapshot_hash, plan.spec
            )
            if expected_hash != plan.plan_hash:
                raise ResearchError(
                    "conflict",
                    f"plan {plan_id} hash does not match the frozen cohort snapshot",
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
                request = CreateSessionRequest(
                    analysis_type=str(spec.get("analysis_type") or "association"),
                    spec=spec,
                    study_id=plan.study_id,
                    cohort_id=plan.cohort_id,
                    plan_id=plan.plan_id,
                )
            else:
                missing = [k for k in ("run_id", "gene", "test_name") if not spec.get(k)]
                if missing:
                    raise ResearchError(
                        "validation_error",
                        f"P1 AMR recipe needs spec fields {missing}",
                    )
                request = CreateSessionRequest(
                    run_id=str(spec["run_id"]),
                    gene=str(spec["gene"]),
                    test_name=str(spec["test_name"]),
                    study_id=plan.study_id,
                    cohort_id=plan.cohort_id,
                    plan_id=plan.plan_id,
                )
            view = ResearchService(self.home).create_session(
                request,
                actor=actor,
                profile=profile or ResearchProfile.RESEARCH,
            )
            store.add_edge(
                "session", view.session.session_id, "USES_RUN", "run", view.session.run_id,
                "P1 AMR recipe", actor,
            )
            store.add_edge(
                "session", view.session.session_id, "DERIVED_FROM", "plan", plan.plan_id,
                "frozen analysis plan", actor,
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
        with self._object_store() as store:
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
            with research_transaction(self.home) as conn:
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
                if (
                    request.analysis in {"association", "logistic"}
                    and not generic
                    and not (request.gene and request.test_name)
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
                elif request.gene and request.test_name and request.run_ids:
                    view = service.create_session(
                        CreateSessionRequest(
                            run_id=request.run_ids[0],
                            gene=request.gene,
                            test_name=request.test_name,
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
        with research_transaction(self.home) as conn:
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
        for run_id in run_ids:
            run = runs_store.read_run(run_id, self.home / "runs.sqlite")
            if run is None:
                raise ResearchError("not_found", f"no such run: {run_id}")
            for strain_id in run.strain_ids:
                members.append({"isolate_id": str(strain_id), "run_id": run_id})
        return members
