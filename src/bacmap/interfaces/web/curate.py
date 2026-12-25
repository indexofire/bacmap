"""Web curate 候选预览与审批视图（v1.10.101）。

两个只读端点共用同一个 :func:`candidate_view`，保证"预览看到的就是审批时看到的"：

- ``POST /curate/preview`` —— 提交前预览。直接调用 ``baseline.build_candidate`` 与
  ``gates.evaluate_baseline_release``（纯读：不建任务、不写 ``baseline_candidates``），
  让用户在提交前看到会纳入哪些菌株、哪些被排除及原因、每个 isolate 的代表运行，
  并可在面板内补录缺失的元数据后重新预览。
- ``GET /tasks/{task_id}/baseline-candidate`` —— ``baseline_candidates`` 中持久化的
  候选（审批页展示）。候选已冻结，这里不附带元数据提示。

预览**不绕过门**：发布仍然只经 ``curate`` 任务 → 特征库发布门 → 人工签名（ADR-07/19）。
两端点都不暴露本机绝对路径；特征字段只透出白名单子集（D4 在构造时已剥离，这里再收一次口）。

v1.10.102 增加已发布版本的只读端点（「特征库」页 / CLI ``baseline`` 同源）：

- ``GET /baselines`` —— 发布历史摘要（版本、时间、发布人、纳入/排除数、范围、父版本、来源任务）；
- ``GET /baselines/{version}`` —— 单个版本：摘要 + 同一 ``candidate_view`` + 聚合统计快照。

两者都**不返回 ``signature``**（审批签名是凭证）。特征库聚合全库菌株，被门控在 ``DATA_READ_ALL``。
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

from bacmap.application.errors import NotFound
from bacmap.interfaces.views import candidate_view
from bacmap.interfaces.web.auth import principal_of, require_csrf
from bacmap.interfaces.web.payloads import _scope_from
from bacmap.interfaces.web.rbac import Permission, require_permission
from bacmap.store import baseline
from bacmap.store.users import Role
from bacmap.tasks import gates
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tasks.params import CurateParams
from bacmap.tasks.spec import TaskId, TaskType

logger = logging.getLogger(__name__)


class CuratePreviewBody(BaseModel):
    scope: dict[str, Any] | str | None = None


def _task_or_404(engine: DbosTaskEngine, task_id: str) -> dict[str, Any]:
    try:
        return engine.get_task(TaskId(task_id))
    except KeyError as exc:
        raise NotFound(f"no such task: {task_id}") from exc


def _ensure_task_access(request: Request, task: dict[str, Any]) -> None:
    """与 api.py 的任务可见性规则一致：Role.USER 只看自己提交的任务。"""
    principal = principal_of(request)
    if principal is None or principal.role is not Role.USER:
        return
    if str(task.get("submitted_by") or "") != principal.username:
        raise NotFound(f"no such task: {task.get('task_id', '')}")


def _curate_scope(raw: dict[str, Any] | str | None) -> dict[str, Any]:
    """scope → 经 ``CurateParams`` 校验的字典；非法值 400（与 CLI 提交同一模型）。"""
    try:
        params = CurateParams.model_validate({"scope": _scope_from(raw) or {}})
    except ValidationError as exc:
        errors = exc.errors()
        detail = str(errors[0].get("msg", "")) if errors else str(exc)
        raise HTTPException(400, f"scope 非法: {detail}") from exc
    return params.scope.model_dump(mode="json", exclude_none=True)


@contextmanager
def _metadata_lookup(
    engine: DbosTaskEngine,
) -> Iterator[Callable[[str], dict[str, Any] | None]]:
    """预览用的元数据读取（只读已存在的库；退出上下文自动关闭连接）。"""
    from bacmap.store.strain_metadata import StrainMetadataService

    meta_path = baseline.metadata_db_path(Path(engine.home))
    if not meta_path.is_file():
        yield lambda _isolate: None
        return
    with StrainMetadataService(meta_path) as service:

        def lookup(isolate: str) -> dict[str, Any] | None:
            try:
                record = service.get(isolate)
            except sqlite3.Error:
                # 提示是尽力而为：元数据库读失败只影响 missing 提示，不影响候选本身。
                logger.warning(
                    "curate preview: metadata lookup failed for %s", isolate, exc_info=True
                )
                return None
            return record.to_dict() if record is not None else None

        yield lookup


def build_curate_routes(app: APIRouter, engine: DbosTaskEngine) -> None:
    @app.post("/curate/preview")
    def preview_curate(request: Request, body: CuratePreviewBody) -> dict[str, Any]:
        """提交前预览候选清单（只读计算；角色门与提交 curate 任务一致）。"""
        require_csrf(request)
        principal = require_permission(request, Permission.TASK_SUBMIT)
        if principal is not None and principal.role is Role.USER:
            raise HTTPException(403, "role user cannot preview curate tasks")
        scope = _curate_scope(body.scope)
        started = time.perf_counter()
        manifest = baseline.build_candidate(Path(engine.home), scope)
        gate = gates.evaluate_baseline_release(manifest).model_dump(mode="json")
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        with _metadata_lookup(engine) as lookup:
            return candidate_view(
                manifest, gate, computed_in_ms=elapsed_ms, meta_lookup=lookup
            )

    @app.get("/tasks/{task_id}/baseline-candidate")
    def task_baseline_candidate(request: Request, task_id: str) -> dict[str, Any]:
        """持久化的 curate 候选（审批页展示）；非 curate 任务或无候选 → 404。"""
        require_permission(request, Permission.DATA_READ)
        task = _task_or_404(engine, task_id)
        _ensure_task_access(request, task)
        if task.get("task_type") != TaskType.CURATE.value:
            raise NotFound(f"no baseline candidate for task: {task_id}")
        stored = baseline.load_candidate(Path(engine.home) / "baseline.sqlite", task_id)
        if stored is None:
            raise NotFound(f"no baseline candidate for task: {task_id}")
        manifest = stored.get("manifest")
        gate = stored.get("gate")
        if not isinstance(manifest, dict) or not isinstance(gate, dict):
            raise NotFound(f"no baseline candidate for task: {task_id}")
        return candidate_view(manifest, gate)

    def _baseline_db() -> Path:
        return Path(engine.home) / "baseline.sqlite"

    @app.get("/baselines")
    def list_baselines(request: Request) -> dict[str, Any]:
        """发布历史（新→旧）；从未发布时 items 为空、latest 为 null。"""
        require_permission(request, Permission.DATA_READ_ALL)
        db = _baseline_db()
        items = baseline.list_releases(db) if db.is_file() else []
        items.reverse()
        return {
            "items": items,
            "latest": items[0]["version"] if items else None,
        }

    @app.get("/baselines/{version}")
    def get_baseline(request: Request, version: int) -> dict[str, Any]:
        """单个已发布版本：摘要 + 候选视图（与预览/审批页同形）+ 聚合统计。"""
        require_permission(request, Permission.DATA_READ_ALL)
        if version < 1 or version > (1 << 63) - 1:
            raise NotFound(f"no baseline release: v{version}")
        db = _baseline_db()
        stored = baseline.get_release_view(db, version) if db.is_file() else None
        if stored is None:
            raise NotFound(f"no baseline release: v{version}")
        # 已发布即表示发布门当时通过；哈希按存储的 manifest 重新计算（与发布时绑定值一致）。
        gate = {
            "gate": "baseline_release",
            "verdict": gates.GateVerdict.PASS.value,
            "problems": [],
            "manifest_sha256": stored["manifest_sha256"],
        }
        return {
            "release": stored["release"],
            "view": candidate_view(stored["manifest"], gate),
            "stats": stored["stats"],
        }
