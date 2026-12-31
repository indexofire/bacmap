"""Specimen/isolate identity, run/GOM evidence, and SNV surveillance routes."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from bacmap.application.errors import NotFound
from bacmap.interfaces.gvixb import gom_visualizations, run_visualizations
from bacmap.interfaces.views import (
    compare_run_records,
    count_gom_objects,
    count_isolates,
    count_runs,
    count_specimens,
    gom_object,
    isolate_detail,
    isolate_rows,
    list_gom_objects,
    list_runs,
    run_detail,
    specimen_detail,
    specimen_rows,
)
from bacmap.interfaces.web._api_common import (
    SpecimenAssignBody,
    SpecimenDeleteBody,
    _clamp_int64,
    _limit,
    _offset,
    _require_csrf,
)
from bacmap.interfaces.web.auth import principal_of
from bacmap.interfaces.web.rbac import (
    Permission,
    actor,
    require_permission,
    scoped_owner,
)
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tasks.spec import TaskType


def _identity_routes(  # noqa: C901 — 路由族内聚
    router: APIRouter,
    engine: DbosTaskEngine,
    *,
    specimen_detail_fn: Callable[[Path, str], dict[str, Any] | None] = specimen_detail,
    isolate_detail_fn: Callable[[Path, str], dict[str, Any] | None] = isolate_detail,
) -> None:
    """样本/菌株身份模型只读接口（v1.10.27，P2）。

    现有 ``/samples`` 仍是"测序数据（library）"的分析结果视图（历史路径）；
    本组新接口提供 specimen → isolate → library 的上层实体浏览。
    """

    @router.get("/specimens")
    def specimens(
        request: Request,
        limit: int = 200,
        offset: int = 0,
        q: str = "",
        sort: str = "specimen_id",
        order: str = "asc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        off = _offset(offset)
        return {
            "items": specimen_rows(
                engine.home,
                _limit(limit, 500),
                off,
                query=q,
                owner_user_id=owner,
                sort=sort,
                order=order,
            ),
            "total": count_specimens(engine.home, query=q, owner_user_id=owner),
            "offset": off,
            "limit": _limit(limit, 500),
        }

    @router.get("/specimens/{specimen_id}")
    def specimen(request: Request, specimen_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        from bacmap.interfaces.web.rbac import can_access_owner
        from bacmap.store.wetlab_targets import target_owner

        owner = target_owner(engine.home, "specimen", specimen_id) or None
        if principal_of(request) is not None and not can_access_owner(request, owner):
            raise NotFound(f"no such specimen: {specimen_id}")
        data = specimen_detail_fn(engine.home, specimen_id)
        if data is None:
            raise NotFound(f"no such specimen: {specimen_id}")
        return data

    @router.get("/isolates")
    def isolates(
        request: Request,
        limit: int = 500,
        offset: int = 0,
        q: str = "",
        species: str = "",
        sort: str = "isolate_id",
        order: str = "asc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        off = _offset(offset)
        return {
            "items": isolate_rows(
                engine.home,
                _limit(limit, 2000),
                off,
                query=q,
                owner_user_id=owner,
                species=species,
                sort=sort,
                order=order,
            ),
            "total": count_isolates(
                engine.home, query=q, owner_user_id=owner, species=species
            ),
            "offset": off,
            "limit": _limit(limit, 2000),
        }

    @router.get("/isolates/{isolate_id}")
    def isolate(request: Request, isolate_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        from bacmap.interfaces.web.rbac import can_access_owner
        from bacmap.store.catalog import owner_for_isolate

        owner = owner_for_isolate(engine.home, isolate_id) or None
        if principal_of(request) is not None and not can_access_owner(request, owner):
            raise NotFound(f"no such isolate: {isolate_id}")
        data = isolate_detail_fn(engine.home, isolate_id)
        if data is None:
            raise NotFound(f"no such isolate: {isolate_id}")
        return data

    @router.post("/isolates/{isolate_id}/delete")
    def delete_isolate_route(request: Request, isolate_id: str) -> dict[str, Any]:
        """安全删除空菌株（经 TaskType.RECORD 审计落库；无关联数据；CSRF）。"""
        _require_csrf(request)
        require_permission(request, Permission.DATA_DELETE)
        from bacmap.tasks.engine.dbos_engine import wait_record_task

        record_params: dict[str, Any] = {
            "kind": "isolate_delete",
            "isolate_id": isolate_id,
        }
        actor_name = actor(request)
        try:
            tid = engine.submit(TaskType.RECORD, record_params, actor_name)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        result = wait_record_task(engine, tid, record_params, actor_name)
        if str(result.get("status") or "") == "FAILED":
            raise HTTPException(
                409, str(result.get("message") or "isolate delete failed")
            )
        if not result.get("deleted"):
            raise NotFound(f"no such isolate: {isolate_id}")
        return {
            "deleted": True,
            "isolate_id": str(result.get("isolate_id") or isolate_id),
            "task_id": str(tid),
        }

    @router.post("/specimens/{specimen_id}/delete")
    def delete_specimen_route(
        request: Request,
        specimen_id: str,
        body: SpecimenDeleteBody | None = None,
    ) -> dict[str, Any]:
        """删除样本（可信界面写操作，经 TaskType.RECORD 审计落库，需 CSRF；仅 admin）。"""
        _require_csrf(request)
        require_permission(request, Permission.DATA_DELETE)
        from bacmap.tasks.engine.dbos_engine import wait_record_task

        record_params: dict[str, Any] = {
            "kind": "specimen_delete",
            "specimen_id": specimen_id,
            "force": bool(body and body.force),
        }
        actor_name = actor(request)
        try:
            tid = engine.submit(TaskType.RECORD, record_params, actor_name)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        result = wait_record_task(engine, tid, record_params, actor_name)
        if str(result.get("status") or "") == "FAILED":
            raise HTTPException(
                409, str(result.get("message") or "specimen delete failed")
            )
        if not result.get("deleted"):
            raise NotFound(f"no such specimen: {specimen_id}")
        payload = {
            k: v
            for k, v in result.items()
            if k not in ("status", "kind", "message", "affected_strain_ids")
        }
        payload["task_id"] = str(tid)
        return payload

    @router.post("/specimens/assign")
    def assign_specimen(request: Request, body: SpecimenAssignBody) -> dict[str, Any]:
        """把菌株/测序数据关联到样本（可信界面写操作，经 TaskType.RECORD 审计落库，需 CSRF）。"""
        _require_csrf(request)
        require_permission(request, Permission.SPECIMEN_WRITE)
        from bacmap.tasks.engine.dbos_engine import wait_record_task

        db = Path(engine.home) / "data" / "bacmap.sqlite"
        owner: str | None = None
        if body.owner_user_id is not None:
            # 归属变更等同管理数据：仅管理员（DATA_DELETE 仅 admin 持有），
            # 且必须解析到真实账号并落规范用户名（大小写/空/不存在一律拒绝）。
            require_permission(request, Permission.DATA_DELETE)
            raw_owner = body.owner_user_id.strip()
            if not raw_owner:
                raise HTTPException(400, "owner_user_id must not be empty")
            from bacmap.store.users import UserService

            with UserService(db) as users:
                account = users.get_by_username(raw_owner)
            if account is None:
                raise HTTPException(400, f"unknown account: {body.owner_user_id}")
            owner = account.username

        specimen_id = body.specimen_id.strip()
        if not specimen_id:
            raise HTTPException(400, "specimen_id must not be empty")
        if not body.datasets and not body.isolates:
            raise HTTPException(400, "give at least one isolate or dataset")

        record_params: dict[str, Any] = {
            "kind": "specimen_assign",
            "specimen_id": specimen_id,
            "isolates": list(body.isolates),
            "datasets": list(body.datasets),
            "owner_user_id": owner or "",
        }
        actor_name = actor(request)
        try:
            tid = engine.submit(TaskType.RECORD, record_params, actor_name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        result = wait_record_task(engine, tid, record_params, actor_name)
        if str(result.get("status") or "") == "FAILED":
            raise HTTPException(
                400, str(result.get("message") or "specimen assign failed")
            )

        if owner is not None:
            from bacmap.store.specimens import SpecimenService
            from bacmap.store.strain_index import StrainGenotypeIndex

            with SpecimenService(db) as specimens:
                if not specimens.set_owner(specimen_id, owner):
                    raise NotFound(f"no such specimen: {specimen_id}")
            gom_db = Path(engine.home) / "gom.sqlite"
            if gom_db.is_file():
                with StrainGenotypeIndex(gom_db) as index:
                    index.set_owner(owner, specimen_id=specimen_id)
        return {
            "specimen_id": specimen_id,
            "updated": int(result.get("updated", 0)),
            "missing": sorted(str(m) for m in (result.get("missing") or [])),
            "task_id": str(tid),
        }

    @router.get("/search/identity")
    def identity_search_route(
        request: Request,
        q: str = "",
        specimen_offset: int = 0,
        specimen_limit: int = 50,
        isolate_offset: int = 0,
        isolate_limit: int = 50,
    ) -> dict[str, Any]:
        """统一检索：样本与菌株分页（SQL 文本检索，不再全表扫描）。"""
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        so = _offset(specimen_offset)
        io = _offset(isolate_offset)
        sl = _limit(specimen_limit, 100)
        il = _limit(isolate_limit, 100)
        return {
            "specimens": specimen_rows(
                engine.home, sl, so, query=q, owner_user_id=owner
            ),
            "isolates": isolate_rows(
                engine.home, il, io, query=q, owner_user_id=owner
            ),
            "specimen_total": count_specimens(
                engine.home, query=q, owner_user_id=owner
            ),
            "isolate_total": count_isolates(
                engine.home, query=q, owner_user_id=owner
            ),
            "specimen_offset": so,
            "isolate_offset": io,
            "specimen_limit": sl,
            "isolate_limit": il,
        }


def _evidence_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """运行记录与 GOM 的只读接口（v1.7.1，ADR-18/13）。"""

    @router.get("/runs")
    def runs(
        request: Request,
        limit: int = 20,
        offset: int = 0,
        sort: str = "started_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        off = _offset(offset)
        return {
            "items": list_runs(
                engine.home, _limit(limit), offset=off, sort=sort, order=order
            ),
            "total": count_runs(engine.home),
            "offset": off,
            "limit": _limit(limit),
        }

    @router.get("/runs/{run_id}")
    def run(request: Request, run_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        data = run_detail(engine.home, run_id)
        if data is None:
            raise NotFound(f"no such run: {run_id}")
        # gvixb 入口只列真实存在的产物；任务未成功/结果目录缺失时为空列表。
        data["gvixb_views"] = run_visualizations(engine, run_id)
        return data

    @router.post("/runs/{run_id}/purge")
    def purge_run_artifacts_route(
        request: Request, run_id: str, dry_run: bool = False
    ) -> dict[str, Any]:
        """清理运行物理产物（CSRF）：保留运行记录与 GOM；最新 run 拒绝。"""
        _require_csrf(request)
        require_permission(request, Permission.DATA_DELETE)
        from bacmap.store.runs import purge_run_artifacts

        try:
            return purge_run_artifacts(
                engine.home, run_id, actor=actor(request, "api"), dry_run=dry_run
            )
        except KeyError as exc:
            raise NotFound(f"no such run: {run_id}") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/runs/{run_id}/compare")
    def run_compare(request: Request, run_id: str, other: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        data = compare_run_records(engine.home, run_id, other)
        if data is None:
            raise NotFound("one of the runs does not exist")
        return data

    @router.get("/gom/objects")
    def gom_objects(
        request: Request,
        type: str | None = None,
        limit: int = 100,
        offset: int = 0,
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        off = _offset(offset)
        return {
            "items": list_gom_objects(
                engine.home, type, _limit(limit, 500), off, sort=sort, order=order
            ),
            "total": count_gom_objects(engine.home, type),
            "offset": off,
            "limit": _limit(limit, 500),
        }

    @router.get("/gom/objects/{object_id}")
    def gom_one(
        request: Request, object_id: str, version: int | None = None
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        data = gom_object(engine.home, object_id, _clamp_int64(version))
        if data is None:
            raise NotFound(f"no such GOM object: {object_id}")
        # 仅当对象载荷指向本次运行且产物存在时非空（sample_analysis / cohort 类）。
        data["gvixb_views"] = gom_visualizations(engine, data)
        return data


def _snv_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """CheckM2 + gside 门控 SKA2 增量 SNV 溯源与预警的只读接口。"""

    @router.get("/snv/alerts")
    def snv_alerts(
        request: Request,
        species: str | None = None,
        sample_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """查询 CheckM2+gside 门控 SKA2 增量 SNV 近缘聚集预警（只读）。"""
        require_permission(request, Permission.DATA_READ_ALL)
        from bacmap.store.snv_index import SnvIndexStore

        db = engine.home / "data" / "snv.sqlite"
        if not db.is_file():
            return {"items": [], "total": 0}
        items = SnvIndexStore(db).list_alerts(
            species_code=species,
            sample_id=sample_id,
            status=status,
            limit=_limit(limit, 500),
        )
        return {"items": items, "total": len(items)}

    @router.get("/snv/neighbors/{sample_id}")
    def snv_neighbors(
        request: Request,
        sample_id: str,
        max_snps: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """查询单株的 CheckM2/gside 门控状态、SNP Address 与同物种近缘 SNV 邻居（只读）。"""
        require_permission(request, Permission.DATA_READ_ALL)
        from bacmap.store.snv_index import SnvIndexStore

        db = engine.home / "data" / "snv.sqlite"
        if not db.is_file():
            raise NotFound(f"no SNV profile for sample: {sample_id}")
        store = SnvIndexStore(db)
        profile = store.get_profile(sample_id)
        if profile is None:
            raise NotFound(f"no SNV profile for sample: {sample_id}")
        neighbors = store.neighbors_of(
            sample_id, max_snps=_clamp_int64(max_snps), limit=_limit(limit, 500)
        )
        return {"profile": profile, "neighbors": neighbors}
