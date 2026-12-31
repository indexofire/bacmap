"""研究工作台版本化 JSON API（``/api/v1/research/*``）。

从 ``bacmap.interfaces.web.api`` 拆分出来的独立路由模块：覆盖研究会话、产物、
研究对象（Study/Cohort/Plan/Experiment/Claim）、热点/查询器/报告、文献库、
DAG 只读视图、工作清单与基准接口。
"""

from __future__ import annotations

import math
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from bacmap.application.errors import Conflict, NotFound
from bacmap.interfaces.web.auth import require_csrf
from bacmap.interfaces.web.rbac import Permission, actor, require_permission
from bacmap.research.discovery import ExploreRequest
from bacmap.research.hotspots import (
    HotspotService,
    HotspotStatus,
    QueryDSL,
    QueryValidationError,
)
from bacmap.research.models import (
    ClaimCreate,
    ClaimReview,
    CohortCreate,
    CreateSessionRequest,
    ExperimentCreate,
    PlanCreate,
    ResearchError,
    ResearchProfile,
    StudyCreate,
)
from bacmap.research.outbreak import OutbreakAnalyzeRequest
from bacmap.research.service import (
    ResearchObjectService,
    ResearchService,
    default_profile,
)
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

_MAX_JSON_DEPTH = 32


def _reject_bool_int(value: Any, name: str) -> Any:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not a boolean")
    return value


def _ensure_finite_json(
    value: Any, *, field: str = "payload", depth: int = 0
) -> None:
    """Reject non-finite floats (NaN/Infinity) and excessive nesting in JSON dicts."""
    if depth > _MAX_JSON_DEPTH:
        raise HTTPException(400, f"{field} is nested too deeply")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise HTTPException(
                400, f"non-finite float value is not allowed in {field}"
            )
        return
    if isinstance(value, dict):
        for item in value.values():
            _ensure_finite_json(item, field=field, depth=depth + 1)
        return
    if isinstance(value, list):
        for item in value:
            _ensure_finite_json(item, field=field, depth=depth + 1)


def _ensure_confined_research_subdir(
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


class _ResearchBody(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class HotspotCreateBody(_ResearchBody):
    title: str = Field(min_length=1, max_length=200)
    question: str = Field(default="", max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=20)


class HotspotUpdateBody(_ResearchBody):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    question: str | None = Field(default=None, max_length=2000)
    tags: list[str] | None = Field(default=None, max_length=20)
    status: HotspotStatus | None = None


class QueryerCreateBody(_ResearchBody):
    name: str = Field(default="", max_length=200)
    dsl: dict[str, Any]


class QueryerUpdateBody(_ResearchBody):
    name: str | None = Field(default=None, max_length=200)
    dsl: dict[str, Any] | None = None
    active: bool | None = None


class QueryPreviewBody(_ResearchBody):
    dsl: dict[str, Any]


class QueryTranslateBody(_ResearchBody):
    question: str = Field(min_length=1, max_length=2000)


class HotspotSeenBody(_ResearchBody):
    match_ids: list[str] | None = None


class HotspotPromoteBody(_ResearchBody):
    match_ids: list[str] | None = None
    question: str = Field(default="", max_length=2000)
    create_plan: bool = True


class PlanUpdateBody(_ResearchBody):
    spec: dict[str, Any]


class ReferenceCreateBody(_ResearchBody):
    title: str = Field(min_length=1, max_length=2000)
    doi: str = Field(default="", max_length=256)
    pmid: str = Field(default="", max_length=64)
    authors: str = Field(default="", max_length=2000)
    journal: str = Field(default="", max_length=512)
    year: int | None = Field(default=None, ge=0, le=3000)
    abstract: str = Field(default="", max_length=10000)
    url: str = Field(default="", max_length=1000)
    source: str = Field(default="manual", max_length=32)

    @field_validator("year", mode="before")
    @classmethod
    def _reject_bool_year(cls, value: Any) -> Any:
        return _reject_bool_int(value, "year")


class ReferenceLookupBody(_ResearchBody):
    doi: str = Field(default="", max_length=256)
    pmid: str = Field(default="", max_length=32)


class ReferenceImportBody(_ResearchBody):
    text: str = Field(min_length=1, max_length=2 * 1024 * 1024)
    format: str = Field(default="auto", max_length=16)


class ClaimReferenceLinkBody(_ResearchBody):
    reference_id: str = Field(min_length=1, max_length=128)
    role: str = Field(default="supporting", max_length=32)


class ClaimFromSessionBody(_ResearchBody):
    session_id: str = Field(min_length=1, max_length=128)
    wording: str = Field(min_length=1, max_length=2000)
    evidence_level: str = "E2"


class HotspotReportBody(_ResearchBody):
    queryer_id: str | None = None
    background: str = "all"
    min_matches: int = Field(default=2, ge=1, le=1000)

    @field_validator("min_matches", mode="before")
    @classmethod
    def _reject_bool_min_matches(cls, value: Any) -> Any:
        return _reject_bool_int(value, "min_matches")


class HotspotClaimBody(_ResearchBody):
    study_id: str = Field(min_length=1, max_length=128)
    claim_type: str = "observation"
    wording: str = Field(min_length=1, max_length=2000)
    evidence_level: str = "E0"
    report_id: str | None = None


def _require_csrf(request: Request) -> None:
    require_csrf(request)


def _limit(raw: int, ceiling: int = 200) -> int:
    return max(1, min(raw, ceiling))


def register_research_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """P1 Research Workbench API（trusted operator surface）。"""

    @router.get("/research/dag/{task_id}")
    def research_dag(request: Request, task_id: str) -> dict[str, Any]:
        """研究 DAG 的只读视图：run + 节点状态 + 产物（P6）。"""
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.dagstore import DagStore

        with DagStore(Path(engine.home)) as store:
            run = store.get_run(task_id)
            nodes = store.node_rows(task_id)
            artifacts = store.list_artifacts(task_id)
        if run is None and not nodes:
            raise HTTPException(status_code=404, detail=f"no such dag task: {task_id}")
        return {"run": run, "nodes": nodes, "artifacts": artifacts}

    @router.get("/research/dag/{task_id}/artifacts/{artifact_id}")
    def research_dag_artifact(
        request: Request, task_id: str, artifact_id: str
    ) -> dict[str, Any]:
        """单个产物的内容（只读；仅限该任务可见的产物）。"""
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.dagstore import ArtifactCorruptionError, DagStore

        with DagStore(Path(engine.home)) as store:
            visible = {row["artifact_id"] for row in store.list_artifacts(task_id)}
            if artifact_id not in visible:
                raise HTTPException(status_code=404, detail="artifact not found for this task")
            try:
                payload = store.load_artifact(artifact_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="artifact not found") from exc
            except ArtifactCorruptionError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "artifact_id": artifact_id,
            "type": payload.get("type"),
            "value": payload.get("value"),
        }

    @router.get("/research/worklist")
    def research_worklist(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        return _research_worklist(engine, actor(request))

    _research_session_routes(router, engine)
    _research_artifact_routes(router, engine)
    _research_object_routes(router, engine)
    _research_hotspot_routes(router, engine)
    _research_reference_routes(router, engine)


def _research_status(code: str) -> int:
    return {"validation_error": 400, "not_found": 404, "conflict": 409}.get(code, 400)


def _research_session_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    def _err(exc: ResearchError) -> JSONResponse:
        return JSONResponse(
            {"code": exc.code, "error": exc.message},
            status_code=_research_status(exc.code),
        )

    @router.get("/research/capabilities")
    def research_capabilities(
        request: Request, profile: str | None = None
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        try:
            p = ResearchProfile(profile) if profile else default_profile()
        except ValueError as exc:
            raise HTTPException(400, f"unknown research profile: {profile}") from exc
        return ResearchService(engine.home).capabilities(p).model_dump(mode="json")

    @router.get("/research/sessions")
    def research_sessions(request: Request, limit: int = 50) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        items = ResearchService(engine.home).list_sessions(_limit(limit))
        return {"items": [s.model_dump(mode="json") for s in items]}

    @router.post("/research/sessions")
    def research_create(request: Request, body: CreateSessionRequest) -> Any:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        _ensure_finite_json(body.spec, field="spec")
        try:
            view = ResearchService(engine.home).create_session(
                body, actor=actor(request, "api")
            )
        except ResearchError as exc:
            return _err(exc)
        return view.model_dump(mode="json")

    @router.get("/research/sessions/{session_id}")
    def research_get(request: Request, session_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        try:
            return ResearchService(engine.home).get_session(session_id).model_dump(mode="json")
        except ResearchError as exc:
            raise HTTPException(_research_status(exc.code), exc.message) from exc

    @router.get("/research/sessions/{session_id}/ledger")
    def research_ledger(request: Request, session_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        svc = ResearchService(engine.home)
        try:
            svc.get_session(session_id)
        except ResearchError as exc:
            raise HTTPException(_research_status(exc.code), exc.message) from exc
        return {"items": svc.ledger(session_id)}


def _research_artifact_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    def _artifact_response(session_id: str, kind: str) -> Path:
        _ensure_confined_research_subdir(Path(engine.home), label="research")
        try:
            return ResearchService(engine.home).read_artifact(session_id, kind)
        except ResearchError as exc:
            raise HTTPException(_research_status(exc.code), exc.message) from exc

    @router.get("/research/sessions/{session_id}/figure.svg")
    def research_figure(request: Request, session_id: str) -> FileResponse:
        require_permission(request, Permission.RESEARCH_READ)
        return FileResponse(
            _artifact_response(session_id, "figure"),
            media_type="image/svg+xml",
            headers={
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; sandbox"
                )
            },
        )

    @router.get("/research/sessions/{session_id}/report.md")
    def research_report(request: Request, session_id: str) -> PlainTextResponse:
        require_permission(request, Permission.RESEARCH_READ)
        path = _artifact_response(session_id, "report")
        return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/markdown")

    @router.get("/research/sessions/{session_id}/manuscript.md")
    def research_manuscript(request: Request, session_id: str) -> PlainTextResponse:
        require_permission(request, Permission.RESEARCH_READ)
        path = _artifact_response(session_id, "manuscript")
        return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/markdown")


def _research_worklist(engine: DbosTaskEngine, actor_name: str) -> dict[str, Any]:
    from bacmap.research.models import ClaimStatus, PlanStatus
    from bacmap.research.store import ResearchObjectStore
    from bacmap.store.import_jobs import ImportJobService

    pending_claim_statuses = {ClaimStatus.PROPOSED, ClaimStatus.SUPPORTED}
    with ResearchObjectStore(engine.home) as store:
        claims = [
            claim
            for claim in store.list_claims(None, 200)
            if claim.status in pending_claim_statuses
        ]
        plans = [
            plan
            for plan in store.list_plans(None, 200)
            if plan.status is PlanStatus.DRAFT
        ]
    hotspots = [
        hotspot
        for hotspot in HotspotService(engine.home).list_hotspots(
            200, user_id=actor_name
        )
        if hotspot.unread_count > 0
    ]
    with ImportJobService(Path(engine.home) / "data" / "bacmap.sqlite") as jobs:
        imports = list(jobs.list(status="pending_review", limit=100))
    task_rows: list[dict[str, Any]] = []
    tasks_db = Path(engine.home) / "tasks.sqlite"
    if tasks_db.is_file():
        try:
            from bacmap.store._sqlite import sqlite_session

            with sqlite_session(tasks_db, read_only=True, timeout=10.0) as conn:
                task_rows = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT task_id, task_type, state, submitted_by, created_at"
                        " FROM tasks WHERE state = 'awaiting_approval'"
                        " ORDER BY created_at DESC LIMIT 100"
                    )
                ]
        except sqlite3.Error:
            task_rows = []
    totals = {
        "claims": len(claims),
        "plans": len(plans),
        "hotspots": len(hotspots),
        "imports": len(imports),
        "task_approvals": len(task_rows),
    }
    totals["total"] = sum(totals.values())
    return {
        "claims": [claim.model_dump(mode="json") for claim in claims],
        "plans": [plan.model_dump(mode="json") for plan in plans],
        "hotspots": [hotspot.model_dump(mode="json") for hotspot in hotspots],
        "imports": imports,
        "task_approvals": task_rows,
        "totals": totals,
    }


ResearchObjectFactory = Callable[[], ResearchObjectService]


def _research_http_error(exc: Exception) -> HTTPException:
    """Map only typed research domain failures to HTTP; other exceptions stay 5xx."""
    if isinstance(exc, KeyError):
        detail = str(exc.args[0]) if exc.args else "not found"
        return HTTPException(404, detail)
    if isinstance(exc, NotFound):
        return HTTPException(404, exc.message)
    if isinstance(exc, Conflict):
        return HTTPException(409, exc.message)
    if isinstance(exc, ResearchError):
        return HTTPException(_research_status(exc.code), exc.message)
    if isinstance(exc, QueryValidationError):
        return HTTPException(400, str(exc))
    if isinstance(exc, ValidationError):
        return HTTPException(400, "invalid research input")
    if isinstance(exc, ValueError):
        return HTTPException(409, str(exc))
    raise RuntimeError(
        f"unhandled research error type: {type(exc).__name__}"
    ) from exc


def _research_object_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """P2 research objects: Study/Cohort/Plan/Claim (trusted operator surface)."""

    def _svc() -> ResearchObjectService:
        return ResearchObjectService(engine.home)

    @router.get("/research/studies")
    def list_studies(request: Request, limit: int = 50) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        return {"items": [s.model_dump(mode="json") for s in _svc().list_studies(_limit(limit))]}

    @router.post("/research/studies")
    def create_study(request: Request, body: StudyCreate) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        try:
            s = _svc().create_study(
                body.question,
                body.pathogen_scope,
                body.data_class,
                actor(request, "api"),
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return s.model_dump(mode="json")

    @router.get("/research/studies/{study_id}")
    def get_study(request: Request, study_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        try:
            return _svc().get_study(study_id).model_dump(mode="json")
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc

    @router.get("/research/studies/{study_id}/publication-readiness")
    def publication_readiness(request: Request, study_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        try:
            return _svc().publication_readiness(study_id)
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc

    @router.post("/research/outbreak/analyze")
    def analyze_outbreak(request: Request, body: OutbreakAnalyzeRequest) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        from bacmap.research.outbreak import summarize_outbreak

        return summarize_outbreak(body.events, body.min_count)

    @router.post("/research/explore")
    def explore(request: Request, body: ExploreRequest) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        from bacmap.research.discovery import explore_candidates

        try:
            return explore_candidates(body.study_id, body.cases, body.budget, body.role)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    _research_cohort_routes(router, _svc)
    _research_plan_routes(router, _svc)
    _research_claim_routes(router, _svc)
    _research_ledger_route(router, _svc)
    _research_benchmark_routes(router, engine)


def _research_hotspot_routes(  # noqa: C901 — 路由族内聚
    router: APIRouter, engine: DbosTaskEngine
) -> None:
    """研究热点 / 查询器 / 命中（v1.10.75）。

    读：``research.read``；热点与查询器写：``research.hotspot_manage``；
    扫描与命中转化：``research.mine``（researcher/admin）。
    """

    def _svc() -> HotspotService:
        return HotspotService(engine.home)

    def _bad(exc: Exception) -> HTTPException:
        return _research_http_error(exc)

    @router.get("/research/hotspots")
    def list_hotspots(
        request: Request, limit: int = 100, include_archived: bool = False
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        items = _svc().list_hotspots(
            limit, include_archived=include_archived, user_id=actor(request)
        )
        return {"items": [item.model_dump(mode="json") for item in items]}

    @router.get("/research/hotspots/unread")
    def hotspot_unread(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        return _svc().unread_counts(user_id=actor(request))

    @router.get("/research/hotspots/fields")
    def hotspot_fields(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.hotspots import field_catalog

        return {"items": field_catalog()}

    @router.post("/research/hotspots")
    def create_hotspot(request: Request, body: HotspotCreateBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_HOTSPOT_MANAGE)
        try:
            hotspot = _svc().create_hotspot(
                body.title, body.question, body.tags, actor=actor(request)
            )
        except QueryValidationError as exc:
            raise _bad(exc) from exc
        return hotspot.model_dump(mode="json")

    @router.post("/research/hotspots/preview")
    def preview_hotspot_query(
        request: Request, body: QueryPreviewBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_HOTSPOT_MANAGE)
        _ensure_finite_json(body.dsl, field="dsl")
        try:
            return _svc().preview(QueryDSL.model_validate(body.dsl))
        except (QueryValidationError, ValueError) as exc:
            raise _bad(exc) from exc

    @router.post("/research/hotspots/translate")
    def translate_hotspot_query(
        request: Request, body: QueryTranslateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_HOTSPOT_MANAGE)
        from bacmap.agent.llm.endpoints import load_llm_config
        from bacmap.agent.llm.gateway import (
            DataClassViolationError,
            LlmGateway,
            LlmUnavailableError,
        )
        from bacmap.agent.llm.hotspot_query import translate_query
        from bacmap.config import config_path

        cfg = load_llm_config(config_path(engine.home))
        try:
            return translate_query(body.question, LlmGateway(cfg))
        except QueryValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        except DataClassViolationError as exc:
            raise HTTPException(403, str(exc)) from exc
        except LlmUnavailableError as exc:
            raise HTTPException(
                503, f"LLM unavailable; use the structured editor ({exc})"
            ) from exc

    @router.get("/research/hotspots/{hotspot_id}")
    def get_hotspot(
        request: Request, hotspot_id: str, match_limit: int = 50
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        try:
            return _svc().get_hotspot(
                hotspot_id, match_limit=_limit(match_limit), user_id=actor(request)
            )
        except (KeyError, QueryValidationError, ValueError) as exc:
            raise _bad(exc) from exc

    @router.patch("/research/hotspots/{hotspot_id}")
    def update_hotspot(
        request: Request, hotspot_id: str, body: HotspotUpdateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_HOTSPOT_MANAGE)
        try:
            hotspot = _svc().update_hotspot(
                hotspot_id,
                title=body.title,
                question=body.question,
                tags=body.tags,
                status=body.status,
                actor=actor(request),
            )
        except (KeyError, QueryValidationError, ValueError) as exc:
            raise _bad(exc) from exc
        return hotspot.model_dump(mode="json")

    @router.post("/research/hotspots/{hotspot_id}/scan")
    def scan_hotspot(request: Request, hotspot_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_MINE)
        try:
            return _svc().scan_hotspot(hotspot_id, actor=actor(request))
        except (
            KeyError,
            QueryValidationError,
            ResearchError,
            ValueError,
            NotFound,
            Conflict,
        ) as exc:
            raise _bad(exc) from exc

    @router.get("/research/hotspots/{hotspot_id}/matches")
    def list_hotspot_matches(
        request: Request,
        hotspot_id: str,
        queryer_id: str | None = None,
        unseen_only: bool = False,
        include_dismissed: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        return _svc().list_matches(
            hotspot_id,
            queryer_id=queryer_id,
            unseen_only=unseen_only,
            include_dismissed=include_dismissed,
            limit=_limit(limit),
            offset=max(0, min(int(offset), (1 << 63) - 1)),
            user_id=actor(request),
        )

    @router.post("/research/hotspots/{hotspot_id}/seen")
    def mark_hotspot_seen(
        request: Request, hotspot_id: str, body: HotspotSeenBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_READ)
        return {
            "updated": _svc().mark_seen(
                hotspot_id, body.match_ids, user_id=actor(request)
            )
        }

    @router.post("/research/hotspots/{hotspot_id}/promote")
    def promote_hotspot(
        request: Request, hotspot_id: str, body: HotspotPromoteBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_MINE)
        try:
            return _svc().promote(
                hotspot_id,
                match_ids=body.match_ids,
                question=body.question,
                create_plan=body.create_plan,
                actor=actor(request),
            )
        except (
            KeyError,
            QueryValidationError,
            ResearchError,
            ValueError,
            NotFound,
            Conflict,
        ) as exc:
            raise _bad(exc) from exc

    @router.post("/research/hotspots/{hotspot_id}/queryers")
    def create_queryer(
        request: Request, hotspot_id: str, body: QueryerCreateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_HOTSPOT_MANAGE)
        _ensure_finite_json(body.dsl, field="dsl")
        try:
            queryer = _svc().create_queryer(
                hotspot_id,
                body.name,
                body.dsl,
                actor=actor(request),
            )
        except (KeyError, QueryValidationError, ValueError) as exc:
            raise _bad(exc) from exc
        return queryer.model_dump(mode="json")

    @router.patch("/research/queryers/{queryer_id}")
    def update_queryer(
        request: Request, queryer_id: str, body: QueryerUpdateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_HOTSPOT_MANAGE)
        if body.dsl is not None:
            _ensure_finite_json(body.dsl, field="dsl")
        try:
            queryer = _svc().update_queryer(
                queryer_id,
                name=body.name,
                dsl=body.dsl,
                active=body.active,
                actor=actor(request),
            )
        except (KeyError, QueryValidationError, ValueError) as exc:
            raise _bad(exc) from exc
        return queryer.model_dump(mode="json")

    @router.delete("/research/queryers/{queryer_id}")
    def delete_queryer(request: Request, queryer_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_HOTSPOT_MANAGE)
        try:
            _svc().delete_queryer(queryer_id, actor=actor(request))
        except (KeyError, QueryValidationError, ValueError) as exc:
            raise _bad(exc) from exc
        return {"ok": True}

    @router.post("/research/queryers/{queryer_id}/scan")
    def scan_queryer(request: Request, queryer_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_MINE)
        try:
            return _svc().scan_queryer(queryer_id, actor=actor(request))
        except (
            KeyError,
            QueryValidationError,
            ResearchError,
            ValueError,
            NotFound,
            Conflict,
        ) as exc:
            raise _bad(exc) from exc

    @router.post("/research/matches/{match_id}/dismiss")
    def dismiss_match(request: Request, match_id: str) -> dict[str, Any]:
        _require_csrf(request)
        # dismissed_at is a global column on the shared match row (not per-user):
        # a read-scoped analyst must not hide hotspot results for everyone.
        require_permission(request, Permission.RESEARCH_HOTSPOT_MANAGE)
        return {"ok": _svc().dismiss_match(match_id, user_id=actor(request))}

    @router.post("/research/hotspots/{hotspot_id}/claim")
    def create_hotspot_claim(
        request: Request, hotspot_id: str, body: HotspotClaimBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_MINE)
        try:
            claim = _svc().create_claim_draft(
                hotspot_id,
                study_id=body.study_id,
                claim_type=body.claim_type,
                wording=body.wording,
                evidence_level=body.evidence_level,
                report_id=body.report_id,
                actor=actor(request),
            )
        except (
            KeyError,
            QueryValidationError,
            ResearchError,
            ValueError,
            NotFound,
            Conflict,
        ) as exc:
            raise _bad(exc) from exc
        return claim.model_dump(mode="json")

    @router.post("/research/hotspots/{hotspot_id}/report")
    def generate_hotspot_report_route(
        request: Request, hotspot_id: str, body: HotspotReportBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_MINE)
        _ensure_confined_research_subdir(
            Path(engine.home), "hotspots", label="hotspot reports"
        )
        from bacmap.research.hotspot_report import generate_hotspot_report

        try:
            report = generate_hotspot_report(
                engine.home,
                hotspot_id,
                queryer_id=body.queryer_id,
                background=body.background,
                min_matches=body.min_matches,
                actor=actor(request),
            )
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        report["download_url"] = (
            f"/api/v1/research/hotspots/{hotspot_id}/report.md"
            f"?report_id={report['report_id']}"
        )
        return report

    @router.get("/research/hotspots/{hotspot_id}/reports")
    def list_hotspot_reports_route(
        request: Request, hotspot_id: str, limit: int = 20
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.hotspot_report import list_hotspot_reports

        try:
            items = list_hotspot_reports(engine.home, hotspot_id, limit=_limit(limit))
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc
        return {"items": items}

    @router.get("/research/hotspots/{hotspot_id}/report.md")
    def read_hotspot_report_route(
        request: Request, hotspot_id: str, report_id: str | None = None
    ) -> PlainTextResponse:
        require_permission(request, Permission.RESEARCH_READ)
        _ensure_confined_research_subdir(
            Path(engine.home), "hotspots", label="hotspot reports"
        )
        from bacmap.research.hotspot_report import read_hotspot_report

        try:
            report, _path, text = read_hotspot_report(engine.home, hotspot_id, report_id)
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return PlainTextResponse(
            text,
            media_type="text/markdown",
            headers={
                "Content-Disposition": f'attachment; filename="{report.report_id}.md"'
            },
        )

    @router.get("/research/hotspots/{hotspot_id}/mining")
    def hotspot_mining(
        request: Request,
        hotspot_id: str,
        queryer_id: str | None = None,
        background: str = "all",
        min_matches: int = 2,
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.hotspot_mining import summarize_hotspot

        try:
            return summarize_hotspot(
                engine.home,
                hotspot_id,
                queryer_id=queryer_id,
                background=background,
                min_matches=min_matches,
            )
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc


def _research_reference_routes(  # noqa: C901 — 路由族内聚
    router: APIRouter, engine: DbosTaskEngine
) -> None:
    """本地文献库与 Claim 引用（P5 第一片，v1.10.86）。"""

    @router.get("/research/references")
    def list_references(
        request: Request, q: str = "", limit: int = 100
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.references import ReferenceService

        items = ReferenceService(engine.home).list_references(q, _limit(limit))
        return {"items": [item.model_dump(mode="json") for item in items]}

    @router.post("/research/references")
    def create_reference(
        request: Request, body: ReferenceCreateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        from bacmap.research.references import ReferenceService

        try:
            return ReferenceService(engine.home).add_reference(
                title=body.title,
                doi=body.doi,
                pmid=body.pmid,
                authors=body.authors,
                journal=body.journal,
                year=body.year,
                abstract=body.abstract,
                url=body.url,
                source=body.source,
                actor=actor(request),
            )
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/research/references/export")
    def export_references(
        request: Request,
        format: str = "markdown",
        claim_id: str | None = None,
        q: str = "",
    ) -> PlainTextResponse:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.reference_format import render_bibliography
        from bacmap.research.references import ReferenceService

        try:
            service = ReferenceService(engine.home)
            refs = (
                service.claim_references(claim_id)
                if claim_id
                else [item.model_dump(mode="json") for item in service.list_references(q, 500)]
            )
            text = render_bibliography(refs, format)
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        ext = {
            "bibtex": "bib",
            "ris": "ris",
            "markdown": "md",
            "vancouver": "txt",
            "apa": "txt",
        }.get(format.lower(), "txt")
        media = {
            "bibtex": "application/x-bibtex",
            "ris": "application/x-research-info-systems",
        }.get(format.lower(), "text/plain; charset=utf-8")
        return PlainTextResponse(
            text,
            media_type=media,
            headers={
                "Content-Disposition": f'attachment; filename="references.{ext}"'
            },
        )

    @router.post("/research/references/lookup")
    def lookup_reference(
        request: Request, body: ReferenceLookupBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        from bacmap.research.reference_lookup import (
            LiteratureDisabledError,
            LiteratureLookupError,
            import_reference_lookup,
        )

        try:
            return import_reference_lookup(
                engine.home,
                doi=body.doi,
                pmid=body.pmid,
                actor=actor(request),
            )
        except LiteratureDisabledError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except LiteratureLookupError as exc:
            raise HTTPException(502, str(exc)) from exc

    @router.post("/research/references/import")
    def import_references(
        request: Request, body: ReferenceImportBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        from bacmap.research.reference_import import import_references

        try:
            return import_references(
                engine.home,
                body.text,
                fmt=body.format,
                actor=actor(request),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/research/references/{reference_id}")
    def get_reference(request: Request, reference_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.references import ReferenceService

        try:
            return ReferenceService(engine.home).get_reference(
                reference_id
            ).model_dump(mode="json")
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc

    @router.get("/research/claims/{claim_id}/references")
    def list_claim_references(
        request: Request, claim_id: str
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.references import ReferenceService

        try:
            return {"items": ReferenceService(engine.home).claim_references(claim_id)}
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc

    @router.post("/research/claims/{claim_id}/references")
    def link_claim_reference(
        request: Request, claim_id: str, body: ClaimReferenceLinkBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        from bacmap.research.references import ReferenceService

        try:
            link = ReferenceService(engine.home).link_to_claim(
                claim_id,
                body.reference_id,
                role=body.role,
                actor=actor(request),
            )
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return link.model_dump(mode="json")

    @router.delete("/research/claims/{claim_id}/references/{reference_id}")
    def unlink_claim_reference(
        request: Request, claim_id: str, reference_id: str
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        from bacmap.research.references import ReferenceService

        try:
            removed = ReferenceService(engine.home).unlink_from_claim(
                claim_id, reference_id, actor=actor(request)
            )
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(404, detail) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": removed}


def _research_cohort_routes(router: APIRouter, svc: ResearchObjectFactory) -> None:
    @router.get("/research/cohorts")
    def list_cohorts(
        request: Request, study_id: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(svc().home) as store:
            items = store.list_cohorts(study_id, _limit(limit))
        return {"items": [c.model_dump(mode="json") for c in items]}

    @router.get("/research/cohorts/{cohort_id}")
    def get_cohort(request: Request, cohort_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.store import ResearchObjectStore

        try:
            with ResearchObjectStore(svc().home) as store:
                return store.get_cohort(cohort_id).model_dump(mode="json")
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc

    @router.post("/research/cohorts/preview")
    def preview_cohort(request: Request, body: CohortCreate) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        _ensure_finite_json(body.rules, field="rules")
        try:
            return svc().preview_cohort(
                body.study_id, [m.model_dump(mode="json") for m in body.members], body.rules
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc

    @router.post("/research/cohorts")
    def create_cohort(request: Request, body: CohortCreate) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        _ensure_finite_json(body.rules, field="rules")
        try:
            c = svc().create_cohort(
                body.study_id, [m.model_dump(mode="json") for m in body.members],
                body.rules, body.name, actor(request, "api"),
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return c.model_dump(mode="json")

    @router.post("/research/cohorts/{cohort_id}/freeze")
    def freeze_cohort(request: Request, cohort_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        try:
            return svc().freeze_cohort(
                cohort_id, actor(request, "api")
            ).model_dump(mode="json")
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc


def _research_plan_routes(router: APIRouter, svc: ResearchObjectFactory) -> None:
    @router.get("/research/plans")
    def list_plans(
        request: Request, study_id: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(svc().home) as store:
            items = store.list_plans(study_id, _limit(limit))
        return {"items": [p.model_dump(mode="json") for p in items]}

    @router.get("/research/plans/{plan_id}")
    def get_plan(request: Request, plan_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.store import ResearchObjectStore

        try:
            with ResearchObjectStore(svc().home) as store:
                return store.get_plan(plan_id).model_dump(mode="json")
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc

    @router.post("/research/plans")
    def create_plan(request: Request, body: PlanCreate) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        _ensure_finite_json(body.spec, field="spec")
        try:
            p = svc().create_plan(
                body.study_id, body.cohort_id, body.spec, actor(request, "api")
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return p.model_dump(mode="json")

    @router.patch("/research/plans/{plan_id}")
    def update_plan(
        request: Request, plan_id: str, body: PlanUpdateBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        _ensure_finite_json(body.spec, field="spec")
        try:
            plan = svc().update_plan(plan_id, body.spec, actor(request))
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return plan.model_dump(mode="json")

    @router.post("/research/plans/{plan_id}/freeze")
    def freeze_plan(request: Request, plan_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        try:
            return svc().freeze_plan(
                plan_id, actor(request, "api")
            ).model_dump(mode="json")
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc

    @router.post("/research/plans/{plan_id}/run")
    def run_plan(request: Request, plan_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        try:
            view = svc().run_plan(plan_id, actor(request, "api"))
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return view.model_dump(mode="json")

    @router.get("/research/experiments")
    def list_experiments(
        request: Request,
        study_id: str | None = None,
        plan_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        items = svc().list_experiments(study_id, plan_id, _limit(limit))
        return {"items": [e.model_dump(mode="json") for e in items]}

    @router.post("/research/experiments")
    def create_experiment(request: Request, body: ExperimentCreate) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        _ensure_finite_json(body.outcome, field="outcome")
        try:
            exp = svc().record_experiment(
                body.plan_id,
                body.status.value,
                body.run_ids,
                body.outcome,
                body.deviation,
                actor(request, "api"),
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return exp.model_dump(mode="json")


def _research_claim_routes(  # noqa: C901 — 路由族内聚
    router: APIRouter, svc: ResearchObjectFactory
) -> None:
    @router.get("/research/claims")
    def list_claims(
        request: Request, study_id: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(svc().home) as store:
            items = store.list_claims(study_id, _limit(limit))
        return {"items": [c.model_dump(mode="json") for c in items]}

    @router.get("/research/claims/{claim_id}")
    def get_claim(request: Request, claim_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.store import ResearchObjectStore

        try:
            with ResearchObjectStore(svc().home) as store:
                return store.get_claim(claim_id).model_dump(mode="json")
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc

    @router.get("/research/claims/{claim_id}/context")
    def claim_context(request: Request, claim_id: str) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        try:
            return svc().claim_context(claim_id)
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc

    @router.post("/research/claims/{claim_id}/export")
    def export_claim(request: Request, claim_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.DATA_EXPORT)
        _ensure_confined_research_subdir(
            Path(svc().home), "claims", label="claim exports"
        )
        from bacmap.research.claim_export import export_claim_evidence

        try:
            payload = export_claim_evidence(
                svc().home, claim_id, actor=actor(request)
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        payload["download_url"] = (
            f"/api/v1/research/claims/{claim_id}/evidence.md"
            f"?export_id={payload['export_id']}"
        )
        return payload

    @router.get("/research/claims/{claim_id}/exports")
    def list_claim_exports(
        request: Request, claim_id: str, limit: int = 20
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.claim_export import list_claim_exports

        try:
            items = list_claim_exports(svc().home, claim_id, limit=_limit(limit))
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return {"items": items}

    @router.get("/research/claims/{claim_id}/evidence.md")
    def read_claim_export(
        request: Request, claim_id: str, export_id: str | None = None
    ) -> PlainTextResponse:
        require_permission(request, Permission.RESEARCH_READ)
        _ensure_confined_research_subdir(
            Path(svc().home), "claims", label="claim exports"
        )
        from bacmap.research.claim_export import read_claim_export

        try:
            export, _path, text = read_claim_export(svc().home, claim_id, export_id)
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return PlainTextResponse(
            text,
            media_type="text/markdown",
            headers={
                "Content-Disposition": f'attachment; filename="{export.export_id}.md"'
            },
        )

    @router.post("/research/claims")
    def create_claim(request: Request, body: ClaimCreate) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        _ensure_finite_json(body.evidence, field="evidence")
        try:
            c = svc().create_claim(
                body.study_id, body.claim_type.value, body.wording,
                body.evidence_level.value, body.evidence, actor(request, "api"),
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return c.model_dump(mode="json")

    @router.post("/research/claims/from-session")
    def claim_from_session(
        request: Request, body: ClaimFromSessionBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        try:
            c = svc().claim_from_session(
                body.session_id,
                body.wording,
                body.evidence_level,
                actor(request),
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return c.model_dump(mode="json")

    @router.post("/research/claims/{claim_id}/review")
    def review_claim(request: Request, claim_id: str, body: ClaimReview) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RESEARCH_WRITE)
        try:
            c = svc().review_claim(
                claim_id, body.decision, body.message, actor(request, "api")
            )
        except (KeyError, ValueError, ResearchError, NotFound, Conflict) as exc:
            raise _research_http_error(exc) from exc
        return c.model_dump(mode="json")


def _research_ledger_route(router: APIRouter, svc: ResearchObjectFactory) -> None:
    @router.get("/research/ledger")
    def research_object_ledger(
        request: Request,
        object_type: str | None = None,
        object_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(svc().home) as store:
            return {"items": store.list_ledger(object_type, object_id, _limit(limit, 500))}


def _research_benchmark_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    @router.get("/research/benchmarks/amr")
    def amr_benchmark(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.benchmarks import run_amr_benchmark

        return run_amr_benchmark()

    def _benchmark_root(dataset: str) -> Path:
        env = os.environ.get("BACMAP_BENCHMARK_DATA")
        if env:
            candidate = Path(env)
            nested = candidate / dataset
            if nested.is_dir():
                return nested
            if candidate.is_dir():
                return candidate
        return engine.home / "benchmarks" / dataset

    @router.get("/research/benchmarks/bvbrc-amr")
    def bvbrc_amr_benchmark(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.benchmarks import run_bvbrc_amr_benchmark

        return run_bvbrc_amr_benchmark(_benchmark_root("bvbrc_kpn_meropenem"))

    @router.get("/research/benchmarks/osf-cohort")
    def osf_cohort_benchmark(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.benchmarks import summarize_osf_cohort

        return summarize_osf_cohort(_benchmark_root("osf_n78q3"))

    @router.get("/research/benchmarks/verify")
    def verify_benchmark(
        request: Request, dataset: str = "bvbrc_kpn_meropenem"
    ) -> dict[str, Any]:
        require_permission(request, Permission.RESEARCH_READ)
        from bacmap.research.benchmarks import verify_benchmark_dir

        if dataset not in {"bvbrc_kpn_meropenem", "osf_n78q3"}:
            raise HTTPException(404, f"unknown benchmark dataset: {dataset}")
        return verify_benchmark_dir(_benchmark_root(dataset))
