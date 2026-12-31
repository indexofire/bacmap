"""Figure contract, draft review, custom attachment, and builtin SVG rendering mixin."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from bacmap.research import figure_checks, recipes
from bacmap.research._service_common import (
    _ALLOWED_CODE_SUFFIXES,
    _PROTECTED_FILENAMES,
    _PROTECTED_HOME_DIRS,
    _PROTECTED_SUFFIXES,
    _atomic_copy,
    _atomic_write_bytes,
    _sha256,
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
)
from bacmap.research.models import (
    AnalysisSession,
    Artifact,
    ArtifactKind,
    FigureDraft,
    FigureDraftStatus,
    ResearchError,
    SessionView,
    StatResult,
)
from bacmap.research.render import (
    render_association_svg,
    render_flow_svg,
    render_forest_svg,
)
from bacmap.research.store import (
    ResearchStore,
    safe_confined_path,
    safe_entity_root,
)
from bacmap.store import runs


class _ResearchServiceBase:
    """Typed base contract shared by ``ResearchService`` and its mixins."""

    home: Path
    _conn: sqlite3.Connection | None

    def _store(self) -> ResearchStore:
        raise NotImplementedError

    def _bound(self) -> AbstractContextManager[Any]:
        raise NotImplementedError

    def get_session(self, session_id: str) -> SessionView:
        raise NotImplementedError


class _ResearchFiguresMixin(_ResearchServiceBase):
    """Figure specs, drafts, custom figure attachment, and deterministic builtin rendering."""

    def figure_spec(self, session_id: str) -> FigureSpec:
        """Return the stored figure contract (or rebuild it for legacy sessions)."""
        with self._store() as store:
            try:
                session = store.get_session(session_id)
            except KeyError as exc:
                raise ResearchError(
                    "not_found", f"no such research session: {session_id}"
                ) from exc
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
            raise ResearchError("validation_error", f"{what} path cannot be a symlink")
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
            spec = load_spec(self._home_path(spec_path, "spec", session_id=session_id))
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
            raise ResearchError(
                "validation_error", f"unknown figure renderer: {renderer}"
            )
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
                artifact.model_dump(mode="json", by_alias=True),
                ensure_ascii=False,
                indent=2,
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
            raise ResearchError(
                "validation_error", f"draft path cannot be a symlink: {dest}"
            )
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
                return store.update_draft(draft_id, feedback=feedback, actor=actor)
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
            raise ResearchError(
                "validation_error", f"unknown figure recipe: {recipe_id}"
            ) from exc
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


__all__ = ["_ResearchFiguresMixin", "_ResearchServiceBase"]
