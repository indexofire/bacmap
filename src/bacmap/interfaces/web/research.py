"""Web Research Workbench（P1）：从既有 run 生成 AMR 关联草案。"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from bacmap.interfaces._security import consteq
from bacmap.interfaces.web.auth import verify_csrf
from bacmap.interfaces.web.markdown import render_markdown
from bacmap.interfaces.web.rbac import Permission, actor, require_permission
from bacmap.research import phylo, regression, reporting
from bacmap.research.analyses import ResearchAnalysisService
from bacmap.research.checklist import ChecklistService
from bacmap.research.models import (
    ArtifactKind,
    ChecklistOverride,
    CreateSessionRequest,
    ResearchError,
    ResearchProfile,
)
from bacmap.research.packages import ResearchPackageService
from bacmap.research.service import (
    ResearchObjectService,
    ResearchRequestService,
    ResearchService,
    default_profile,
)
from bacmap.research.store import ResearchStore
from bacmap.store import runs as runs_store
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

_TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
_EMPTY_MEMBER_FORM = Form(default=[])
_STUDY_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_PHYLO_XML_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.xml$")
_DRAFT_FILE_FORM = File(...)
MAX_DRAFT_BYTES = 10 * 1024 * 1024
_SVG_SANDBOX_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
_MAX_INPUT_BYTES = 100 * 1024 * 1024
_MAX_CODE_BYTES = 2 * 1024 * 1024
_PROTECTED_INPUT_DIRS = frozenset(
    {
        "data",
        "config",
        "imports",
        "uploads",
        "research",
        "workflows",
        "artifacts",
        "workspaces",
    }
)
_PROTECTED_ROOT_FILES = frozenset(
    {
        "personal.json",
        "config.toml",
        "runs.sqlite",
        "tasks.sqlite",
        "gom.sqlite",
        "dbos.sqlite",
        "baseline.sqlite",
    }
)
_PROTECTED_FILE_PATTERNS = (
    ".sqlite",
    ".sqlite3",
    ".db",
    "config.local",
    ".env",
)


def _research_read(request: Request) -> None:
    require_permission(request, Permission.RESEARCH_READ)


def _research_write(request: Request) -> None:
    require_permission(request, Permission.RESEARCH_WRITE)


def _status(code: str) -> int:
    return {"validation_error": 400, "not_found": 404, "conflict": 409}.get(code, 400)


def _raise(exc: ResearchError) -> None:
    raise HTTPException(_status(exc.code), exc.message)


def _safe_input_path(engine: DbosTaskEngine, raw: str, what: str) -> Path:
    """把表单路径限制在 bacmap home 的受控输入范围（跟随 symlink 后复核）。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError(f"{what} path is required")
    root = Path(engine.home).resolve()
    raw_path = Path(text).expanduser()
    if not raw_path.is_absolute():
        raw_path = root / raw_path
    try:
        target = raw_path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"invalid {what} path") from exc
    if target != root and root not in target.parents:
        raise ValueError(f"{what} path must be inside the bacmap home directory")
    if raw_path.is_symlink():
        raise ValueError(f"{what} path must not be a symlink")
    try:
        lexical = Path(os.path.abspath(raw_path)).relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{what} path must not traverse a symlink") from exc
    probe = root
    for part in lexical.parts:
        probe = probe / part
        if probe.is_symlink():
            raise ValueError(f"{what} path must not traverse a symlink")
    relative = target.relative_to(root) if target != root else Path(".")
    if relative.parts and relative.parts[0] in _PROTECTED_INPUT_DIRS:
        raise ValueError(f"{what} path is in a protected bacmap directory")
    name_lower = target.name.lower()
    if (
        target.name in _PROTECTED_ROOT_FILES
        or target.suffix.lower() in {".sqlite", ".sqlite3", ".db"}
        or any(
            name_lower.startswith(pat) or pat in name_lower
            for pat in (".sqlite", ".db-wal", ".db-shm", ".db-journal", "config.local", ".env")
        )
    ):
        raise ValueError(f"{what} path is a protected bacmap file")
    if target.is_file() and target.stat().st_size > _MAX_INPUT_BYTES:
        raise ValueError(f"{what} file is too large")
    return target


def _safe_code_path(engine: DbosTaskEngine, raw: str) -> Path:
    target = _safe_input_path(engine, raw, "code_path")
    if not target.is_file():
        raise ValueError("code_path file not found")
    if target.suffix.lower() not in {".py", ".r", ".sh", ".rmd", ".ipynb"}:
        raise ValueError("code_path must be a script file")
    if target.stat().st_size > _MAX_CODE_BYTES:
        raise ValueError("code_path script is too large")
    return target


def _safe_research_error(exc: Exception) -> str:
    """渲染到页面前去掉可能来自文件内容的原始行/病原路径细节。"""
    message = str(exc)
    replacements = (
        (
            "dates line needs exactly taxon and date:",
            "dates line needs exactly taxon and date (line redacted)",
        ),
        ("dates line needs taxon and date:", "dates line needs taxon and date (line redacted)"),
        ("dates line has an empty taxon:", "dates line has an empty taxon (line redacted)"),
        ("dates line has an empty date:", "dates line has an empty date (line redacted)"),
        (
            "invalid calendar date in dates file:",
            "invalid calendar date in dates file (line redacted)",
        ),
        ("duplicate dates taxon:", "duplicate dates taxon (name redacted)"),
        ("duplicate FASTA taxon:", "duplicate FASTA taxon (name redacted)"),
        ("dates reference unknown taxa:", "dates reference unknown taxa (names redacted)"),
        (
            "dates value must be ISO YYYY-MM-DD:",
            "dates value must be ISO YYYY-MM-DD (line redacted)",
        ),
        ("alignment is not rectangular:", "alignment is not rectangular (taxon redacted)"),
        (
            "dates file must cover all alignment taxa; missing:",
            "dates file must cover all alignment taxa (missing taxa redacted)",
        ),
        ("empty alignment:", "empty alignment"),
        ("alignment not found:", "alignment not found"),
        ("dates file not found:", "dates file not found"),
        ("table not found:", "table not found"),
    )
    for prefix, replacement in replacements:
        if message.startswith(prefix):
            return replacement
    return message


def _study_context(
    engine: DbosTaskEngine, objects: ResearchObjectService, study_id: str
) -> dict[str, Any]:
    from bacmap.research.store import ResearchObjectStore

    try:
        study = objects.get_study(study_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    with ResearchObjectStore(engine.home) as store:
        cohorts = store.list_cohorts(study_id)
        plans = store.list_plans(study_id)
        claims = store.list_claims(study_id)
        experiments = store.list_experiments(study_id=study_id)
        sessions = store.list_sessions_by_study(study_id)
        edges = store.list_edges_for_id(study_id)
    session_rows = []
    with ResearchStore(engine.home) as research:
        for session in sessions:
            artifacts = {
                artifact.kind.value: artifact
                for artifact in research.list_artifacts(session.session_id)
            }
            session_rows.append(
                {
                    "session": session,
                    "figure": artifacts.get(ArtifactKind.FIGURE.value),
                    "custom": artifacts.get(ArtifactKind.FIGURE_CUSTOM.value),
                }
            )
    analysis_service = ResearchAnalysisService(engine.home)
    checklist_service = ChecklistService(engine.home)
    try:
        checklist = checklist_service.merged(study_id)
        checklist_review = checklist_service.get_review(study_id)
    except ValueError:
        checklist = None
        checklist_review = None
    return {
        "study": study,
        "cohorts": cohorts,
        "plans": plans,
        "claims": claims,
        "experiments": experiments,
        "sessions": session_rows,
        "checklist": checklist,
        "checklist_review": checklist_review,
        "edges": edges,
        "analyses": analysis_service.list_analyses(study_id, limit=20),
        "readiness": objects.publication_readiness(study_id),
    }


def _session_context(
    service: ResearchService, objects: ResearchObjectService, session_id: str
) -> dict[str, Any]:
    try:
        view = service.get_session(session_id)
    except ResearchError as exc:
        _raise(exc)
        raise  # pragma: no cover
    artifacts = {artifact.kind.value: artifact for artifact in view.artifacts}
    spec = None
    manifest = None
    if view.stat is not None:
        try:
            spec = service.figure_spec(session_id)
        except ResearchError:
            spec = None
    manifest_artifact = artifacts.get(ArtifactKind.FIGURE_MANIFEST.value)
    if manifest_artifact is not None:
        try:
            manifest_path = service.read_artifact(
                session_id, ArtifactKind.FIGURE_MANIFEST.value
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (ResearchError, OSError, ValueError):
            manifest = None
    report_html = ""
    manuscript_html = ""
    for kind, target in (
        (ArtifactKind.REPORT.value, "report_html"),
        (ArtifactKind.MANUSCRIPT.value, "manuscript_html"),
    ):
        artifact = artifacts.get(kind)
        if artifact is not None:
            try:
                path = service.read_artifact(session_id, kind)
                rendered = render_markdown(path.read_text(encoding="utf-8"))
            except (ResearchError, OSError, ValueError):
                continue
            if target == "report_html":
                report_html = rendered
            else:
                manuscript_html = rendered
    from bacmap.research.store import ResearchObjectStore

    with ResearchObjectStore(service.home) as store:
        edges = store.list_edges_for_id(session_id)
    study = None
    if view.session.study_id:
        try:
            study = objects.get_study(view.session.study_id)
        except KeyError:
            study = None
    return {
        "view": view,
        "session": view.session,
        "artifacts": artifacts,
        "spec": spec,
        "manifest": manifest,
        "study": study,
        "drafts": service.list_drafts(session_id),
        "edges": edges,
        "report_html": report_html,
        "manuscript_html": manuscript_html,
        "note": str(view.session.payload.get("note") or ""),
    }


def build_research_routes(
    app: FastAPI,
    engine: DbosTaskEngine,
    templates: Jinja2Templates | None = None,
) -> None:
    global _TEMPLATES
    if templates is not None:
        _TEMPLATES = templates
    service = ResearchService(engine.home)
    objects = ResearchObjectService(engine.home)
    requests = ResearchRequestService(engine.home)
    packages = ResearchPackageService(engine.home)

    # v1.10.20：控制台内嵌（LegacyEmbedView）需要同源 framing。这些 Jinja
    # 工具页是应用自有页面（与 SPA 同信任级、模板零脚本），放宽为
    # frame-ancestors 'self'（外站仍不可嵌，与样本报告策略一致）。
    # 由 SecurityHeadersMiddleware 的 sameorigin_prefixes=("/research",)
    # 统一下发——不再用 BaseHTTPMiddleware 包裹全部请求（含 SSE 流）。

    @app.get("/research", response_class=HTMLResponse, dependencies=[Depends(_research_read)])
    def research_page(request: Request) -> HTMLResponse:
        return _TEMPLATES.TemplateResponse(
            request,
            "research.html",
            {
                "sessions": service.list_sessions(50),
                "studies": objects.list_studies(20),
                "claims": _claims(objects),
                "requests": _request_rows(
                    requests.list_requests(status="proposed", limit=20)
                ),
                "runs": runs_store.list_runs(engine.home / "runs.sqlite", 50),
                "default_profile": default_profile().value,
                "profiles": [p.value for p in ResearchProfile],
            },
        )

    @app.get(
        "/research/studies/{study_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(_research_read)],
    )
    def study_detail(request: Request, study_id: str) -> HTMLResponse:
        context = _study_context(engine, objects, study_id)
        context["packages"] = packages.list_packages(study_id, limit=20)
        return _TEMPLATES.TemplateResponse(request, "research_study.html", context)

    @app.post("/research/sessions", dependencies=[Depends(_research_write)])
    def research_create(
        request: Request,
        run_id: str = Form(...),
        gene: str = Form(...),
        test_name: str = Form(...),
        profile: str = Form(""),
        study_id: str = Form(""),
        cohort_id: str = Form(""),
        plan_id: str = Form(""),
        note: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            p = ResearchProfile(profile) if profile else default_profile()
        except ValueError as exc:
            raise HTTPException(400, f"unknown research profile: {profile}") from exc
        try:
            view = service.create_session(
                CreateSessionRequest(
                    run_id=run_id,
                    gene=gene,
                    test_name=test_name,
                    profile=p,
                    study_id=study_id,
                    cohort_id=cohort_id,
                    plan_id=plan_id,
                    note=note,
                ),
                actor=actor(request),
                profile=p,
            )
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        return RedirectResponse(f"/research/{view.session.session_id}", status_code=303)

    _phylo_routes(app, engine)
    _stats_routes(app, engine)

    @app.get(
        "/research/{session_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(_research_read)],
    )
    def research_detail(request: Request, session_id: str) -> HTMLResponse:
        return _TEMPLATES.TemplateResponse(
            request,
            "research_detail.html",
            _session_context(service, objects, session_id),
        )

    _object_form_routes(app, objects)
    _artifact_routes(app, service)
    _package_routes(app, engine, objects)
    _package_history_routes(app, packages, objects)
    _checklist_routes(app, engine, objects)
    _analysis_routes(app, engine, objects)
    _request_routes(app, requests)
    _cohort_builder_routes(app, engine, objects)
    _draft_upload_routes(app, engine, service)
    _draft_routes(app, engine, service)


def _reject_nonfinite_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant is not allowed: {token}")


def _ensure_confined_research_dir(
    home: Path, *parts: str, label: str
) -> Path:
    """Ensure ``home / 'research' / *parts`` has no symlink segments inside ``home``."""
    home_raw = Path(home)
    home_resolved = home_raw.resolve()
    cur = home_raw
    for part in ("research", *parts):
        cur = cur / part
        if cur.is_symlink():
            raise HTTPException(409, f"{label} directory must not be a symlink")
    if cur.exists():
        try:
            resolved = cur.resolve()
        except (OSError, RuntimeError) as exc:
            raise HTTPException(409, f"invalid {label} directory") from exc
        if not resolved.is_relative_to(home_resolved):
            raise HTTPException(409, f"{label} directory escapes bacmap home")
    return cur


def _json_field(
    raw: str,
    what: str,
    *,
    expected: type[dict[str, Any]] | type[list[Any]] | None = None,
) -> Any:
    try:
        parsed = json.loads(raw or "{}", parse_constant=_reject_nonfinite_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(400, f"{what} must be valid JSON: {exc}") from exc
    if expected is not None and not isinstance(parsed, expected):
        kind = "array" if expected is list else "object"
        raise HTTPException(400, f"{what} must be a JSON {kind}")
    return parsed


def _object_form_routes(app: FastAPI, objects: ResearchObjectService) -> None:
    _study_cohort_form_routes(app, objects)
    _plan_experiment_form_routes(app, objects)
    _claim_form_routes(app, objects)


def _study_cohort_form_routes(app: FastAPI, objects: ResearchObjectService) -> None:
    @app.post("/research/studies", dependencies=[Depends(_research_write)])
    def create_study_form(
        request: Request,
        question: str = Form(...),
        pathogen_scope: str = Form(""),
        data_class: int = Form(2),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        if data_class < 0 or data_class > 4:
            raise HTTPException(400, "data_class must be between 0 and 4")
        try:
            study = objects.create_study(
                question, pathogen_scope, data_class, actor(request)
            )
        except (ResearchError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/research/studies/{study.study_id}", status_code=303)

    @app.post("/research/studies/{study_id}/cohorts", dependencies=[Depends(_research_write)])
    def create_cohort_form(
        request: Request,
        study_id: str,
        name: str = Form(""),
        members: str = Form("[]"),
        rules: str = Form("{}"),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            objects.create_cohort(
                study_id,
                _json_field(members, "members", expected=list),
                _json_field(rules, "rules", expected=dict),
                name,
                actor(request),
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/research/studies/{study_id}", status_code=303)

    @app.post("/research/cohorts/{cohort_id}/freeze", dependencies=[Depends(_research_write)])
    def freeze_cohort_form(
        request: Request, cohort_id: str, csrf: str = Form("")
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            cohort = objects.freeze_cohort(cohort_id, actor(request))
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/research/studies/{cohort.study_id}", status_code=303)

def _plan_experiment_form_routes(  # noqa: C901
    app: FastAPI, objects: ResearchObjectService
) -> None:
    @app.post("/research/studies/{study_id}/plans", dependencies=[Depends(_research_write)])
    def create_plan_form(
        request: Request,
        study_id: str,
        cohort_id: str = Form(...),
        spec: str = Form("{}"),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            objects.create_plan(
                study_id,
                cohort_id,
                _json_field(spec, "spec", expected=dict),
                actor(request),
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/research/studies/{study_id}", status_code=303)

    @app.post("/research/plans/{plan_id}/freeze", dependencies=[Depends(_research_write)])
    def freeze_plan_form(request: Request, plan_id: str, csrf: str = Form("")) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            plan = objects.freeze_plan(plan_id, actor(request))
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/research/studies/{plan.study_id}", status_code=303)

    @app.post("/research/experiments", dependencies=[Depends(_research_write)])
    def create_experiment_form(
        request: Request,
        plan_id: str = Form(...),
        status: str = Form(...),
        run_ids: str = Form(""),
        outcome: str = Form("{}"),
        deviation: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            exp = objects.record_experiment(
                plan_id,
                status,
                [x.strip() for x in run_ids.split(",") if x.strip()],
                _json_field(outcome, "outcome", expected=dict),
                deviation,
                actor(request),
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/research/studies/{exp.study_id}", status_code=303)

def _claim_form_routes(app: FastAPI, objects: ResearchObjectService) -> None:
    @app.post("/research/studies/{study_id}/claims", dependencies=[Depends(_research_write)])
    def create_claim_form(
        request: Request,
        study_id: str,
        claim_type: str = Form(...),
        wording: str = Form(...),
        evidence_level: str = Form("E0"),
        evidence: str = Form("{}"),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            objects.create_claim(
                study_id,
                claim_type,
                wording,
                evidence_level,
                _json_field(evidence, "evidence", expected=dict),
                actor(request),
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/research/studies/{study_id}", status_code=303)

    @app.post("/research/claims/{claim_id}/review", dependencies=[Depends(_research_write)])
    def review_claim_form(
        request: Request,
        claim_id: str,
        decision: str = Form(...),
        message: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            claim = objects.review_claim(claim_id, decision, message, actor(request))
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/research/studies/{claim.study_id}", status_code=303)

def _artifact_routes(app: FastAPI, service: ResearchService) -> None:
    @app.get("/research/{session_id}/figure.svg", dependencies=[Depends(_research_read)])
    def research_figure(session_id: str, request: Request) -> FileResponse:
        try:
            path = service.read_artifact(session_id, "figure")
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        return FileResponse(
            path,
            media_type="image/svg+xml",
            headers={"Content-Security-Policy": _SVG_SANDBOX_CSP},
        )

    @app.get("/research/{session_id}/report.md", dependencies=[Depends(_research_read)])
    def research_report(session_id: str, request: Request) -> PlainTextResponse:
        try:
            path = service.read_artifact(session_id, "report")
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/markdown")

    @app.get("/research/{session_id}/manuscript.md", dependencies=[Depends(_research_read)])
    def research_manuscript(session_id: str, request: Request) -> PlainTextResponse:
        try:
            path = service.read_artifact(session_id, "manuscript")
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/markdown")

    @app.get("/research/{session_id}/artifact/{kind}", dependencies=[Depends(_research_read)])
    def research_artifact(session_id: str, kind: str, request: Request) -> FileResponse:
        allowed = {item.value for item in ArtifactKind}
        if kind not in allowed:
            raise HTTPException(404, f"unknown artifact kind: {kind}")
        try:
            path = service.read_artifact(session_id, kind)
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        headers = (
            {"Content-Security-Policy": _SVG_SANDBOX_CSP}
            if media_type == "image/svg+xml" or path.suffix.lower() == ".svg"
            else None
        )
        return FileResponse(path, media_type=media_type, filename=path.name, headers=headers)


def _package_routes(
    app: FastAPI, engine: DbosTaskEngine, objects: ResearchObjectService
) -> None:
    def _package_dir(study_id: str) -> Path:
        if not _STUDY_ID_RE.fullmatch(study_id):
            raise HTTPException(400, "invalid study id")
        root = (engine.home / "research" / "packages").resolve()
        target = (root / study_id).resolve()
        if target.parent != root:
            raise HTTPException(400, "invalid study id")
        return target

    def _cleanup_temp(path: Path) -> None:
        shutil.rmtree(path, ignore_errors=True)

    def _check_study(study_id: str) -> Any:
        try:
            study = objects.get_study(study_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        if study.data_class > 2:
            raise HTTPException(
                403,
                f"study data_class=D{study.data_class} exceeds D2; "
                "submission packages are limited to D0-D2",
            )
        return study

    @app.get(
        "/research/studies/{study_id}/package",
        response_class=HTMLResponse,
        dependencies=[Depends(_research_read)],
    )
    def research_package_page(request: Request, study_id: str) -> HTMLResponse:
        _package_dir(study_id)  # validate id without touching package history
        study = _check_study(study_id)
        with tempfile.TemporaryDirectory(prefix="bacmap-legacy-package-") as tmp:
            try:
                package = reporting.build_submission_package(engine.home, study_id, tmp)
            except ValueError as exc:
                status = 403 if "exceeds D2" in str(exc) else 404
                raise HTTPException(status, str(exc)) from exc
        return _TEMPLATES.TemplateResponse(
            request,
            "research_package.html",
            {"study": study, "package": package, "checklist": package.checklist},
        )

    @app.get("/research/studies/{study_id}/package.zip", dependencies=[Depends(_research_read)])
    def research_package_zip(study_id: str, request: Request) -> FileResponse:
        _package_dir(study_id)  # validate id without touching package history
        _check_study(study_id)
        temp_root = Path(tempfile.mkdtemp(prefix="bacmap-legacy-package-"))
        build_dir = temp_root / "build"
        try:
            reporting.build_submission_package(engine.home, study_id, build_dir)
            archive = Path(
                shutil.make_archive(str(temp_root / "submission"), "zip", root_dir=build_dir)
            )
        except ValueError as exc:
            _cleanup_temp(temp_root)
            status = 403 if "exceeds D2" in str(exc) else 404
            raise HTTPException(status, str(exc)) from exc
        except Exception:
            _cleanup_temp(temp_root)
            raise
        return FileResponse(
            archive,
            media_type="application/zip",
            filename=f"{study_id}_submission.zip",
            background=BackgroundTask(_cleanup_temp, temp_root),
        )


def _validated_phylo_profile(
    engine: DbosTaskEngine, alignment_path: Path, profile_json: str
) -> phylo.AlignmentProfile:
    profile = phylo.AlignmentProfile.model_validate(json.loads(profile_json))
    profile_alignment_path = _safe_input_path(engine, profile.alignment, "alignment")
    if profile_alignment_path != alignment_path:
        raise ValueError("profile alignment does not match alignment path")
    return profile


def _resolve_phylo_xml_path(
    engine: DbosTaskEngine, output_dir: Path, name: str
) -> Path:
    """Confine phylo XML downloads to ``research/phylo`` and reject symlinks."""
    if not _PHYLO_XML_NAME_RE.fullmatch(name) or ".." in name:
        raise HTTPException(400, "invalid XML name")
    research_dir = engine.home / "research"
    if research_dir.is_symlink() or output_dir.is_symlink():
        raise HTTPException(403, "phylo output directory must not be a symlink")
    if not output_dir.is_dir():
        raise HTTPException(404, "XML not found")
    path = output_dir / name
    if path.is_symlink():
        raise HTTPException(403, "XML file must not be a symlink")
    try:
        root = output_dir.resolve()
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(404, "XML not found") from exc
    if resolved.parent != root:
        raise HTTPException(403, "XML path is outside phylo directory")
    if not resolved.is_file():
        raise HTTPException(404, "XML not found")
    return resolved


def _phylo_routes(app: FastAPI, engine: DbosTaskEngine) -> None:
    output_dir = engine.home / "research" / "phylo"

    @app.get("/research/phylo", response_class=HTMLResponse, dependencies=[Depends(_research_read)])
    def phylo_page(request: Request) -> HTMLResponse:
        return _TEMPLATES.TemplateResponse(
            request,
            "research_phylo.html",
            {"alignment": "", "dates": "", "partitions": "", "goal": "bayesian"},
        )

    @app.post(
        "/research/phylo",
        response_class=HTMLResponse,
        dependencies=[Depends(_research_write)],
    )
    def phylo_submit(
        request: Request,
        alignment: str = Form(""),
        dates: str = Form(""),
        partitions: str = Form(""),
        goal: str = Form("bayesian"),
        profile_json: str = Form(""),
        plan_json: str = Form(""),
        action: str = Form("profile"),
        run_validation: str = Form(""),
        study_id: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        context: dict[str, Any] = {
            "alignment": alignment,
            "dates": dates,
            "partitions": partitions,
            "goal": goal,
            "profile_json": profile_json,
            "plan_json": plan_json,
            "study_id": study_id,
            "error": "",
        }
        try:
            alignment_path = _safe_input_path(engine, alignment, "alignment")
            dates_path = (
                _safe_input_path(engine, dates, "dates") if dates.strip() else None
            )
            if action == "profile" or not profile_json:
                profile = phylo.profile_alignment(
                    str(alignment_path),
                    dates=str(dates_path) if dates_path is not None else None,
                    partitions=[
                        item.strip() for item in partitions.split(",") if item.strip()
                    ],
                )
                context["profile"] = profile
                context["profile_json"] = json.dumps(
                    profile.model_dump(mode="json", by_alias=True)
                )
            else:
                profile = _validated_phylo_profile(engine, alignment_path, profile_json)
                context["profile"] = profile

            if action in {"plan", "xml", "iqtree", "save"}:
                if plan_json:
                    plan = phylo.PhyloPlan.model_validate(json.loads(plan_json))
                else:
                    plan = phylo.recommend_plan(
                        profile, "ml" if goal == "ml" else "bayesian"
                    )
                context["plan"] = plan
                context["plan_json"] = json.dumps(
                    plan.model_dump(mode="json", by_alias=True)
                )
                context["issues"] = phylo.validate_plan(plan, profile)

            if action == "xml":
                _ensure_confined_research_dir(
                    Path(engine.home), "phylo", label="phylo output"
                )
                output_dir.mkdir(parents=True, exist_ok=True)
                xml_path = output_dir / f"{uuid4().hex[:12]}.xml"
                context["xml_result"] = phylo.render_beast2_xml(
                    plan, profile, xml_path, validate=bool(run_validation)
                )
                context["xml_name"] = xml_path.name

            if action == "iqtree":
                prefix = str(output_dir / f"iqtree-{uuid4().hex[:8]}")
                context["iqtree_command"] = phylo.render_iqtree_command(
                    plan, str(alignment_path), prefix
                )

            if action == "save":
                if not study_id:
                    raise ValueError("study_id is required to save a phylo analysis")
                context["saved_analysis"] = ResearchAnalysisService(
                    engine.home
                ).save(
                    study_id,
                    "phylo",
                    {
                        "profile": profile.model_dump(mode="json", by_alias=True),
                        "plan": plan.model_dump(mode="json", by_alias=True),
                        "xml": context.get("xml_result", {}),
                    },
                    title="phylogenetic planning",
                    params={
                        "goal": goal,
                        "partitions": partitions,
                        "dates": str(dates_path) if dates_path is not None else "",
                    },
                    input_paths=[str(alignment_path)],
                    actor=actor(request),
                )
        except (phylo.PhyloError, ValueError, OSError) as exc:
            context["error"] = _safe_research_error(exc)
        return _TEMPLATES.TemplateResponse(request, "research_phylo.html", context)

    @app.get("/research/phylo/download/{name}", dependencies=[Depends(_research_read)])
    def phylo_download(name: str, request: Request) -> FileResponse:
        resolved = _resolve_phylo_xml_path(engine, output_dir, name)
        return FileResponse(
            resolved,
            media_type="application/xml",
            filename=name,
            headers={"Content-Security-Policy": _SVG_SANDBOX_CSP},
        )


def _stats_routes(app: FastAPI, engine: DbosTaskEngine) -> None:
    analyses = ResearchAnalysisService(engine.home)
    @app.get("/research/stats", response_class=HTMLResponse, dependencies=[Depends(_research_read)])
    def stats_page(request: Request) -> HTMLResponse:
        return _TEMPLATES.TemplateResponse(
            request,
            "research_stats.html",
            {"data_path": "", "outcome": "", "predictors": "", "error": ""},
        )

    @app.post(
        "/research/stats",
        response_class=HTMLResponse,
        dependencies=[Depends(_research_write)],
    )
    def stats_submit(
        request: Request,
        data_path: str = Form(""),
        outcome: str = Form(""),
        predictors: str = Form(""),
        study_id: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        context: dict[str, Any] = {
            "data_path": data_path,
            "outcome": outcome,
            "predictors": predictors,
            "study_id": study_id,
            "error": "",
        }
        names = [name.strip() for name in predictors.split(",") if name.strip()]
        try:
            data_path_obj = _safe_input_path(engine, data_path, "data_path")
            rows, outcomes, dropped = regression.load_table(
                str(data_path_obj), outcome, names
            )
            result = regression.fit_logistic(rows, outcomes, names)
            context["result"] = result
            context["dropped"] = dropped
            context["terms"] = [
                {
                    "name": name,
                    "beta": beta,
                    "odds_ratio": odds,
                    "ci_low": low,
                    "ci_high": high,
                    "p_value": p_value,
                }
                for name, beta, odds, low, high, p_value in zip(
                    result.feature_names,
                    result.coefficients,
                    result.odds_ratios,
                    result.ci_low,
                    result.ci_high,
                    result.p_values,
                    strict=True,
                )
            ]
            context["result_json"] = json.dumps(
                result.model_dump(mode="json"), ensure_ascii=False, indent=2
            )
            if study_id:
                context["saved_analysis"] = analyses.save(
                    study_id,
                    "logistic",
                    result.model_dump(mode="json"),
                    title="logistic",
                    params={"outcome": outcome, "predictors": names},
                    input_paths=[str(data_path_obj)],
                    actor=actor(request),
                )
        except (ValueError, OSError) as exc:
            context["error"] = _safe_research_error(exc)
        return _TEMPLATES.TemplateResponse(request, "research_stats.html", context)


def _draft_upload_routes(
    app: FastAPI, engine: DbosTaskEngine, service: ResearchService
) -> None:
    upload_dir = engine.home / "research" / "uploads"

    @app.post("/research/{session_id}/drafts", dependencies=[Depends(_research_write)])
    async def upload_draft(
        request: Request,
        session_id: str,
        file: UploadFile = _DRAFT_FILE_FORM,
        note: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in {".svg", ".png", ".pdf"}:
            raise HTTPException(400, "draft must be SVG, PNG or PDF")
        data = await file.read(MAX_DRAFT_BYTES + 1)
        if len(data) > MAX_DRAFT_BYTES:
            raise HTTPException(413, "draft exceeds 10 MiB")
        head = data.lstrip()[:512]
        if suffix == ".svg":
            lowered = head.lower()
            if not (
                lowered.startswith(b"<svg")
                or (lowered.startswith(b"<?xml") and b"<svg" in lowered)
            ):
                raise HTTPException(400, "draft is not a valid SVG file")
        elif suffix == ".png":
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise HTTPException(400, "draft is not a valid PNG file")
        elif suffix == ".pdf" and not data.startswith(b"%PDF"):
            raise HTTPException(400, "draft is not a valid PDF file")
        _ensure_confined_research_dir(
            Path(engine.home), "uploads", label="draft uploads"
        )
        actor_name = actor(request)

        def _save_draft() -> None:
            upload_dir.mkdir(parents=True, exist_ok=True)
            temp = upload_dir / f"{uuid4().hex}{suffix}"
            temp.write_bytes(data)
            try:
                service.create_draft(session_id, temp, note=note, actor=actor_name)
            finally:
                temp.unlink(missing_ok=True)

        try:
            await run_in_threadpool(_save_draft)
        except ResearchError as exc:
            _raise(exc)
        return RedirectResponse(f"/research/{session_id}", status_code=303)


def _resolve_draft_file_path(engine: DbosTaskEngine, draft: Any) -> Path:  # noqa: C901 — 路径限域 + O_NOFOLLOW + 流式校验内聚
    home_raw = Path(engine.home)
    research_raw = home_raw / "research"
    if research_raw.is_symlink():
        raise HTTPException(403, "research directory must not be a symlink")
    home_resolved = home_raw.resolve()
    research_root = research_raw.resolve()
    if not research_root.is_relative_to(home_resolved):
        raise HTTPException(403, "research directory escapes bacmap home")
    raw_path = Path(draft.path)
    if raw_path.is_symlink():
        raise HTTPException(403, "draft file must not be a symlink")
    try:
        path = raw_path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(404, "draft file not found") from exc
    if path == research_root or research_root not in path.parents:
        raise HTTPException(403, "draft file path is outside research directory")
    abs_raw = Path(os.path.abspath(raw_path))
    rel: Path | None = None
    for base in (Path(os.path.abspath(research_raw)), research_root):
        try:
            rel = abs_raw.relative_to(base)
            break
        except ValueError:
            continue
    if rel is None or not rel.parts:
        raise HTTPException(403, "draft file path is outside research directory")
    probe = research_raw
    for part in rel.parts:
        probe = probe / part
        if probe.is_symlink():
            raise HTTPException(403, "draft file path must not traverse a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HTTPException(404, "draft file not found")
        if st.st_size > MAX_DRAFT_BYTES:
            raise HTTPException(409, "draft file exceeds size limit")
        if draft.sha256:
            digest = hashlib.sha256()
            total = 0
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DRAFT_BYTES:
                        raise HTTPException(409, "draft file exceeds size limit")
                    digest.update(chunk)
            if not consteq(digest.hexdigest(), draft.sha256):
                raise HTTPException(409, "draft file checksum mismatch")
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(404, "draft file not found") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    return path


def _draft_routes(
    app: FastAPI, engine: DbosTaskEngine, service: ResearchService
) -> None:
    @app.get("/research/drafts/{draft_id}/file", dependencies=[Depends(_research_read)])
    def draft_file(draft_id: str, request: Request) -> FileResponse:
        try:
            draft = service.get_draft(draft_id)
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        path = _resolve_draft_file_path(engine, draft)
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        headers = (
            {"Content-Security-Policy": _SVG_SANDBOX_CSP}
            if media_type == "image/svg+xml" or path.suffix.lower() == ".svg"
            else None
        )
        return FileResponse(
            path, media_type=media_type, filename=path.name, headers=headers
        )

    @app.post("/research/drafts/{draft_id}/feedback", dependencies=[Depends(_research_write)])
    def draft_feedback(
        request: Request,
        draft_id: str,
        feedback: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            draft = service.add_draft_feedback(
                draft_id, feedback, actor=actor(request)
            )
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        return RedirectResponse(f"/research/{draft.session_id}", status_code=303)

    @app.post("/research/drafts/{draft_id}/finalize", dependencies=[Depends(_research_write)])
    def draft_finalize(
        request: Request,
        draft_id: str,
        recipe_id: str = Form("custom"),
        code_path: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        safe_code: str | None = None
        if code_path.strip():
            try:
                safe_code = str(_safe_code_path(engine, code_path.strip()))
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        try:
            draft = service.get_draft(draft_id)
            service.finalize_draft(
                draft_id,
                recipe_id=recipe_id or "custom",
                code_path=safe_code,
                actor=actor(request),
            )
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        return RedirectResponse(f"/research/{draft.session_id}", status_code=303)

    @app.post("/research/drafts/{draft_id}/reject", dependencies=[Depends(_research_write)])
    def draft_reject(
        request: Request,
        draft_id: str,
        note: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            draft = service.reject_draft(draft_id, note=note, actor=actor(request))
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        return RedirectResponse(f"/research/{draft.session_id}", status_code=303)


def _members_from_form(values: list[str]) -> list[dict[str, str]]:
    members: list[dict[str, str]] = []
    for value in values:
        if "|" not in value:
            continue
        run_id, isolate_id = value.split("|", 1)
        if run_id and isolate_id:
            members.append({"isolate_id": isolate_id, "run_id": run_id})
    return members


def _cohort_builder_routes(
    app: FastAPI, engine: DbosTaskEngine, objects: ResearchObjectService
) -> None:
    def _render(
        request: Request,
        study_id: str,
        *,
        members: list[dict[str, str]] | None = None,
        name: str = "",
        rules_raw: str = "{}",
        preview: dict[str, Any] | None = None,
        error: str = "",
    ) -> HTMLResponse:
        study = objects.get_study(study_id)
        selected = {
            f"{member.get('run_id', '')}|{member.get('isolate_id', '')}"
            for member in (members or [])
        }
        return _TEMPLATES.TemplateResponse(
            request,
            "research_cohort_builder.html",
            {
                "study": study,
                "runs": runs_store.list_runs(engine.home / "runs.sqlite", 50),
                "selected": selected,
                "name": name,
                "rules_raw": rules_raw,
                "preview": preview,
                "error": error,
            },
        )

    @app.get(
        "/research/studies/{study_id}/cohorts/builder", response_class=HTMLResponse
    , dependencies=[Depends(_research_read)])
    def cohort_builder(request: Request, study_id: str) -> HTMLResponse:
        try:
            return _render(request, study_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post(
        "/research/studies/{study_id}/cohorts/builder", response_class=HTMLResponse
    , dependencies=[Depends(_research_write)])
    def cohort_builder_submit(
        request: Request,
        study_id: str,
        name: str = Form(""),
        rules: str = Form("{}"),
        member: list[str] = _EMPTY_MEMBER_FORM,
        action: str = Form("preview"),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        members = _members_from_form(member)
        try:
            try:
                rules_obj = _json_field(rules, "rules", expected=dict)
            except HTTPException as exc:
                return _render(
                    request,
                    study_id,
                    members=members,
                    name=name,
                    rules_raw=rules,
                    error=str(exc.detail),
                )
            if not members:
                return _render(
                    request,
                    study_id,
                    members=members,
                    name=name,
                    rules_raw=rules,
                    error="至少选择一个样本",
                )
            preview = objects.preview_cohort(study_id, members, rules_obj)
            if action == "create":
                if not preview["ok"]:
                    return _render(
                        request,
                        study_id,
                        members=members,
                        name=name,
                        rules_raw=rules,
                        preview=preview,
                        error="预检未通过：请先处理重复成员或缺失 run",
                    )
                objects.create_cohort(study_id, members, rules_obj, name, actor(request))
                return RedirectResponse(
                    f"/research/studies/{study_id}", status_code=303
                )
            return _render(
                request,
                study_id,
                members=members,
                name=name,
                rules_raw=rules,
                preview=preview,
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ResearchError, ValueError) as exc:
            return _render(
                request,
                study_id,
                members=members,
                name=name,
                rules_raw=rules,
                error=str(exc),
            )


def _request_routes(app: FastAPI, requests: ResearchRequestService) -> None:
    @app.post("/research/requests/{request_id}/approve", dependencies=[Depends(_research_write)])
    def approve_request_form(
        request: Request,
        request_id: str,
        members: str = Form(""),
        plan_spec: str = Form(""),
        note: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            reviewed = requests.approve_request(
                request_id,
                members=(
                    _json_field(members, "members", expected=list)
                    if members.strip()
                    else None
                ),
                plan_spec=(
                    _json_field(plan_spec, "plan_spec", expected=dict)
                    if plan_spec.strip()
                    else None
                ),
                actor=actor(request),
                note=note,
            )
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if reviewed.study_id:
            return RedirectResponse(
                f"/research/studies/{reviewed.study_id}", status_code=303
            )
        return RedirectResponse("/research", status_code=303)

    @app.post("/research/requests/{request_id}/reject", dependencies=[Depends(_research_write)])
    def reject_request_form(
        request: Request,
        request_id: str,
        note: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            requests.reject_request(request_id, actor=actor(request), note=note)
        except ResearchError as exc:
            _raise(exc)
            raise  # pragma: no cover
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse("/research", status_code=303)


def _request_rows(items: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "request": item,
            "members_json": json.dumps(item.members, ensure_ascii=False),
            "plan_spec_json": json.dumps(item.plan_spec, ensure_ascii=False),
        }
        for item in items
    ]


def _package_value_status(exc: ValueError) -> int:
    msg = str(exc)
    if "exceeds D2" in msg or "data_class" in msg:
        return 403
    markers = (
        "sha256",
        "checksum",
        "symlink",
        "mismatch",
        "outside",
        "missing",
        "invalid package",
    )
    if any(marker in msg for marker in markers):
        return 409
    return 404


def _package_history_routes(
    app: FastAPI,
    packages: ResearchPackageService,
    objects: ResearchObjectService,
) -> None:
    @app.get(
        "/research/studies/{study_id}/packages",
        response_class=HTMLResponse,
        dependencies=[Depends(_research_read)],
    )
    def package_history(request: Request, study_id: str) -> HTMLResponse:
        try:
            study = objects.get_study(study_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        return _TEMPLATES.TemplateResponse(
            request,
            "research_packages.html",
            {"study": study, "packages": packages.list_packages(study_id, 50)},
        )

    @app.post("/research/studies/{study_id}/packages", dependencies=[Depends(_research_write)])
    def package_build(
        request: Request,
        study_id: str,
        label: str = Form(""),
        csrf: str = Form(""),
    ) -> Any:
        if not verify_csrf(request, csrf):
            raise HTTPException(403, "CSRF 校验失败")
        try:
            record = packages.build(study_id, actor=actor(request), label=label)
        except ValueError as exc:
            status = 403 if "exceeds D2" in str(exc) else 404
            raise HTTPException(status, str(exc)) from exc
        return RedirectResponse(
            f"/research/packages/{record.package_id}", status_code=303
        )

    @app.get(
        "/research/packages/{package_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(_research_read)],
    )
    def package_detail(request: Request, package_id: str) -> HTMLResponse:
        from bacmap.research.packages import validate_study_export_allowed

        try:
            record = packages.get_package(package_id)
            study = objects.get_study(record.study_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(_package_value_status(exc), str(exc)) from exc
        try:
            validate_study_export_allowed(packages.home, record.study_id)
            manifest = packages.load_manifest(record)
        except ValueError as exc:
            raise HTTPException(_package_value_status(exc), str(exc)) from exc
        return _TEMPLATES.TemplateResponse(
            request,
            "research_package.html",
            {
                "study": study,
                "package": manifest,
                "checklist": manifest.get("checklist", {}),
                "record": record,
            },
        )

    @app.get("/research/packages/{package_id}/download.zip", dependencies=[Depends(_research_read)])
    def package_zip(package_id: str, request: Request) -> FileResponse:
        try:
            record = packages.get_package(package_id)
            archive = packages.zip_path(record)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(_package_value_status(exc), str(exc)) from exc
        return FileResponse(
            archive,
            media_type="application/zip",
            filename=f"{package_id}.zip",
        )


def _checklist_routes(
    app: FastAPI, engine: DbosTaskEngine, objects: ResearchObjectService
) -> None:
    service = ChecklistService(engine.home)

    def _context(study_id: str, error: str = "") -> dict[str, Any]:
        study = objects.get_study(study_id)
        return {
            "study": study,
            "checklist": service.merged(study_id),
            "review": service.get_review(study_id),
            "error": error,
        }

    @app.get(
        "/research/studies/{study_id}/checklist", response_class=HTMLResponse
    , dependencies=[Depends(_research_read)])
    def checklist_page(request: Request, study_id: str) -> HTMLResponse:
        try:
            context = _context(study_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        return _TEMPLATES.TemplateResponse(request, "research_checklist.html", context)

    @app.post(
        "/research/studies/{study_id}/checklist", response_class=HTMLResponse
    , dependencies=[Depends(_research_write)])
    async def checklist_submit(request: Request, study_id: str) -> Any:
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf", ""))):
            raise HTTPException(403, "CSRF 校验失败")
        action = str(form.get("action", "save"))
        actor_name = actor(request)
        form_note = str(form.get("note", ""))
        try:
            base = await run_in_threadpool(service.base, study_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        statuses: dict[str, Literal["met", "partial", "missing", "not_applicable"]] = {
            "met": "met",
            "partial": "partial",
            "missing": "missing",
            "not_applicable": "not_applicable",
        }
        overrides: list[ChecklistOverride] = []
        for item in base.items:
            raw_status = str(form.get(f"status:{item.item_id}", item.status))
            status = statuses.get(raw_status, item.status)
            evidence = str(form.get(f"evidence:{item.item_id}", "; ".join(item.evidence)))
            note = str(form.get(f"note:{item.item_id}", item.note))
            overrides.append(
                ChecklistOverride(
                    item_id=item.item_id,
                    status=status,
                    evidence=[part.strip() for part in evidence.split(";") if part.strip()],
                    note=note,
                )
            )

        def _apply_action() -> None:
            if action == "reset":
                service.reset(study_id, actor=actor_name)
            elif action == "sign":
                service.sign(
                    study_id,
                    overrides,
                    actor=actor_name,
                    note=form_note,
                )
            else:
                service.save(
                    study_id,
                    overrides,
                    actor=actor_name,
                    note=form_note,
                )

        try:
            # 同步 SQLite/文件写入全部放到 worker 线程，不阻塞事件循环。
            await run_in_threadpool(_apply_action)
        except ValueError as exc:
            context = await run_in_threadpool(_context, study_id)
            return _TEMPLATES.TemplateResponse(
                request,
                "research_checklist.html",
                {**context, "error": str(exc)},
            )
        return RedirectResponse(
            f"/research/studies/{study_id}/checklist", status_code=303
        )


def _analysis_routes(
    app: FastAPI, engine: DbosTaskEngine, objects: ResearchObjectService
) -> None:
    service = ResearchAnalysisService(engine.home)

    @app.get(
        "/research/studies/{study_id}/analyses", response_class=HTMLResponse
    , dependencies=[Depends(_research_read)])
    def analyses_page(request: Request, study_id: str) -> HTMLResponse:
        try:
            study = objects.get_study(study_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        return _TEMPLATES.TemplateResponse(
            request,
            "research_analyses.html",
            {"study": study, "analyses": service.list_analyses(study_id, limit=100)},
        )

    @app.get(
        "/research/analyses/{analysis_id}",
        response_class=HTMLResponse,
        dependencies=[Depends(_research_read)],
    )
    def analysis_detail(request: Request, analysis_id: str) -> HTMLResponse:
        try:
            record = service.get_analysis(analysis_id)
            study = objects.get_study(record.study_id)
        except (ValueError, KeyError) as exc:
            raise HTTPException(404, str(exc)) from exc
        return _TEMPLATES.TemplateResponse(
            request,
            "research_analysis.html",
            {
                "study": study,
                "analysis": record,
                "result_json": json.dumps(
                    record.result, ensure_ascii=False, indent=2
                ),
                "params_json": json.dumps(
                    record.params, ensure_ascii=False, indent=2
                ),
            },
        )


def _claims(objects: ResearchObjectService) -> list[Any]:
    from bacmap.research.store import ResearchObjectStore

    with ResearchObjectStore(objects.home) as store:
        return store.list_claims(limit=20)
