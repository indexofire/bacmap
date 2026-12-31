"""Task lifecycle, record submission, versioned plan, and event/SSE routes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from bacmap.application.errors import Conflict, NotFound
from bacmap.application.plans import PlanService
from bacmap.interfaces.web._api_common import (
    _SQLITE_INT64_MAX,
    _SSE_MAX_S,
    ApprovalBody,
    ConfirmBody,
    RecordBody,
    RejectBody,
    TaskSubmitBody,
    _clamp_int64,
    _clamp_int64_req,
    _limit,
    _offset,
    _require_csrf,
)
from bacmap.interfaces.web.auth import (
    Principal,
    make_stream_revalidator,
    principal_of,
)
from bacmap.interfaces.web.payloads import (
    approval_payload,
    ensure_safe_species_db_selectors,
    fields_from_text,
    submit_task_payload,
)
from bacmap.interfaces.web.rbac import (
    Permission,
    actor,
    has_permission,
    require_any,
    require_permission,
    scoped_owner,
)
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.spec import TaskId, TaskType
from bacmap.tools.spec import DataClass


def _task_routes(router: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901 — 路由族内聚
    def _task_or_404(task_id: str) -> dict[str, Any]:
        try:
            return engine.get_task(TaskId(task_id))
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc

    def _ensure_task_access(request: Request, task: dict[str, Any]) -> None:
        from bacmap.store.users import Role

        principal = principal_of(request)
        if principal is None or principal.role is not Role.USER:
            return
        if str(task.get("submitted_by") or "") != principal.username:
            raise NotFound(f"no such task: {task.get('task_id', '')}")

    @router.get("/tasks")
    def list_tasks(
        request: Request,
        limit: int = 50,
        offset: int = 0,
        task_type: str = "",
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        off = _offset(offset)
        try:
            items = engine.list_tasks(
                _limit(limit, 500),
                offset=off,
                task_type=task_type,
                submitted_by=owner,
                sort=sort,
                order=order,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "items": items,
            "total": engine.count_tasks(task_type=task_type, submitted_by=owner),
            "offset": off,
            "limit": _limit(limit, 500),
        }

    @router.post("/tasks")
    def create_task(request: Request, body: TaskSubmitBody) -> dict[str, Any]:
        _require_csrf(request)
        principal = require_permission(request, Permission.TASK_SUBMIT)
        tt, params = submit_task_payload(
            body.task_type,
            body.samples,
            body.scope,
            body.panel_databases,
            species_mode=body.species_mode,
            species_escalation=body.species_escalation,
            species_mode_max=body.species_mode_max,
            species_db=body.species_db,
            taxonomy_validation=body.taxonomy_validation,
            pipeline=body.pipeline,
            skip_steps=body.skip_steps,
            tool_params=body.tool_params,
            input_assumptions=body.input_assumptions,
        )
        allow_species_db_paths = principal is None or has_permission(
            principal, Permission.DATA_READ_ALL
        )
        ensure_safe_species_db_selectors(
            params.get("species_db") or (), allow_paths=allow_species_db_paths
        )
        if params.get("pipeline"):
            from bacmap.store.pipelines import resolve_pipeline

            try:
                _pdef, pval = resolve_pipeline(
                    engine.home, str(params["pipeline"]), allow_file_path=False
                )
            except (FileNotFoundError, ValueError) as exc:
                raise HTTPException(400, f"未知或无效分析流程模板: {exc}") from exc
            if not pval.valid:
                raise HTTPException(
                    400, f"分析流程模板校验失败: {'; '.join(pval.errors)}"
                )
            params["pipeline"] = _pdef.name
        if principal is not None:
            from bacmap.store.catalog import sample_owners
            from bacmap.store.users import Role

            if principal.role is Role.USER and tt not in (
                TaskType.ANALYZE,
                TaskType.REANALYZE,
            ):
                raise HTTPException(403, f"role user cannot submit {tt.value} tasks")
            if principal.role is Role.USER:
                canonical_samples = params.get("samples")
                if isinstance(canonical_samples, list):
                    requested = [
                        str(s).strip() for s in canonical_samples if str(s).strip()
                    ]
                else:
                    samples = body.samples
                    requested = (
                        [str(s).strip() for s in samples if str(s).strip()]
                        if isinstance(samples, list)
                        else [s for s in str(samples).replace(",", " ").split() if s]
                    )
                owners = sample_owners(engine.home, requested) if requested else {}
                denied = [
                    s for s in requested if owners.get(s, "") != principal.username
                ]
                if denied:
                    raise HTTPException(
                        403,
                        "samples are not assigned to you: " + ", ".join(denied[:5]),
                    )
            # 目录直入时新建的样本/菌株归提交者；已存在数据的 owner 不会被覆盖。
            params["owner_user_id"] = principal.username
        actor_name = actor(request, "web")
        try:
            tid = engine.submit(tt, params, actor_name)
        except (ValueError, NotImplementedError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return engine.get_task(tid)

    @router.get("/tasks/{task_id}")
    def get_task(request: Request, task_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        task = _task_or_404(task_id)
        _ensure_task_access(request, task)
        return task

    @router.post("/tasks/{task_id}/approve")
    def approve_task(
        request: Request, task_id: str, body: ApprovalBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.TASK_APPROVE)
        principal = principal_of(request)
        task = _task_or_404(task_id)
        _ensure_task_access(request, task)
        approver = principal.username if principal is not None else body.approver
        try:
            engine.approve(
                TaskId(task_id),
                approval_payload(approver, body.decision, body.signature, body.comment),
            )
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        return engine.get_task(TaskId(task_id))

    @router.post("/tasks/{task_id}/cancel")
    def cancel_task(request: Request, task_id: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.TASK_CONTROL)
        _ensure_task_access(request, _task_or_404(task_id))
        try:
            engine.cancel(TaskId(task_id))
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        return engine.get_task(TaskId(task_id))

    @router.post("/tasks/{task_id}/pause")
    def pause_task(request: Request, task_id: str) -> dict[str, Any]:
        """v1.10.22：用户暂停（工作流在下一边界收场，snakemake 跑完当前规则）。"""
        _require_csrf(request)
        require_permission(request, Permission.TASK_CONTROL)
        _ensure_task_access(request, _task_or_404(task_id))
        try:
            engine.pause(TaskId(task_id))
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        return engine.get_task(TaskId(task_id))

    @router.post("/tasks/{task_id}/resume")
    def resume_task(request: Request, task_id: str) -> dict[str, Any]:
        """v1.10.22：恢复 paused/failed(interrupted) 任务（同 run 目录续跑）。"""
        _require_csrf(request)
        require_permission(request, Permission.TASK_CONTROL)
        _ensure_task_access(request, _task_or_404(task_id))
        try:
            engine.resume(TaskId(task_id))
        except KeyError as exc:
            raise NotFound(f"no such task: {task_id}") from exc
        except ValueError as exc:
            raise Conflict(str(exc)) from exc
        return engine.get_task(TaskId(task_id))


def _record_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """记录类任务（metadata/lab/knowledge）的 JSON 入口。"""

    @router.get("/records")
    def list_records(
        request: Request,
        limit: int = 50,
        offset: int = 0,
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        """记录任务列表（数据记录页分页；任务层只读视图）。"""
        require_permission(request, Permission.RECORD_WRITE)
        off = _offset(offset)
        return {
            "items": engine.list_tasks(
                _limit(limit, 500),
                offset=off,
                task_type="record",
                sort=sort,
                order=order,
            ),
            "total": engine.count_tasks(task_type="record"),
            "offset": off,
            "limit": _limit(limit, 500),
        }

    @router.get("/records/schema")
    def record_schema(request: Request) -> dict[str, Any]:
        """记录表单的可写字段清单（前端就地校验，避免提交后才报 unknown field）。"""
        require_permission(request, Permission.RECORD_WRITE)
        from bacmap.store.strain_metadata import METADATA_FIELDS
        from bacmap.tasks.records import LabResultRecord

        # 化验结果的业务字段 = 模型字段去掉控制字段（kind/归属/审计）
        control = {"kind", "subject_type", "subject_id", "extra", "owner_user_id"}
        lab_fields = [
            name for name in LabResultRecord.model_fields if name not in control
        ]
        return {
            "metadata": list(METADATA_FIELDS),
            "lab_result": lab_fields,
        }

    @router.post("/records/{kind}")
    def create_record(request: Request, kind: str, body: RecordBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.RECORD_WRITE)
        params: dict[str, Any]
        if kind == "metadata":
            params = {
                "kind": "metadata",
                "strain_id": body.strain_id.strip(),
                "sample_id": (body.sample_id.strip() or body.strain_id.strip()),
                "fields": fields_from_text(body.fields),
            }
        elif kind == "lab":
            params = {
                "kind": "lab_result",
                "strain_id": body.strain_id.strip(),
                "category": body.category.strip(),
                "test_name": body.test_name.strip(),
                "result": body.result.strip(),
                "unit": body.unit.strip(),
            }
        elif kind == "knowledge-import":
            params = {
                "kind": "knowledge_import",
                "title": body.title.strip(),
                "identifier": body.identifier.strip(),
                "content": body.content.strip(),
            }
        elif kind == "knowledge-approve":
            if isinstance(body.entry_id, bool):
                raise HTTPException(400, "entry_id 必须是整数")
            try:
                raw_eid = (
                    body.entry_id
                    if isinstance(body.entry_id, int)
                    else str(body.entry_id).strip()
                )
                eid = int(raw_eid)
            except ValueError as exc:
                raise HTTPException(400, "entry_id 必须是整数") from exc
            if eid < 1 or eid > _SQLITE_INT64_MAX:
                raise HTTPException(
                    400, f"entry_id 必须是 1 至 {_SQLITE_INT64_MAX} 之间的整数"
                )
            params = {"kind": "knowledge_approve", "entry_id": eid}
        else:
            raise HTTPException(404, "未知的记录类型")
        try:
            tid = engine.submit(TaskType.RECORD, params, actor(request, "web"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return engine.get_task(tid)


def _plan_routes(router: APIRouter, plans: PlanService) -> None:
    def _ensure_plan_access(request: Request, record: Any) -> None:
        from bacmap.store.users import Role

        principal = principal_of(request)
        if principal is None or principal.role is not Role.USER:
            return
        if str(record.created_by or "") != principal.username:
            raise NotFound("no such plan")

    @router.get("/plans")
    def list_plans(request: Request, limit: int = 20) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        return {
            "items": [
                p.model_dump(mode="json")
                for p in plans.list_plans(_limit(limit), created_by=owner)
            ]
        }

    @router.get("/plans/{plan_id}")
    def get_plan(
        request: Request, plan_id: str, version: int | None = None
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        record = plans.get(plan_id, _clamp_int64(version))
        _ensure_plan_access(request, record)
        return record.model_dump(mode="json")

    @router.post("/plans/{plan_id}/confirm")
    def confirm_plan(
        request: Request, plan_id: str, body: ConfirmBody
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.PLAN_CONFIRM)
        confirmer_label = body.confirmer.strip() or "web"
        actor_name = actor(request, f"api:{confirmer_label}")
        ver = _clamp_int64_req(body.version)
        return plans.confirm(plan_id, ver, body.plan_hash, actor_name).model_dump(
            mode="json"
        )

    @router.post("/plans/{plan_id}/reject")
    def reject_plan(request: Request, plan_id: str, body: RejectBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.PLAN_CONFIRM)
        actor_name = actor(request, "api")
        ver = _clamp_int64_req(body.version)
        return plans.reject(plan_id, ver, body.reason, actor_name).model_dump(
            mode="json"
        )


def _chat_message_visible(
    payload: Mapping[str, Any], principal: Principal | None
) -> bool:
    """``chat.message`` 事件仅对会话属主可见（严格每用户隔离，管理员亦不可越权）。"""
    owner = str(payload.get("owner_user_id") or "").strip()
    if principal is None:
        return owner in ("", "local")
    allowed = {principal.username, principal.user_id} - {""}
    if principal.auth_method == "legacy_admin":
        allowed |= {"", "local"}
    return owner in allowed


def _row_to_event_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_type = str(row["type"])
    event_type = (
        "chat.message" if raw_type == "chat.message" else EventType(raw_type).value
    )
    return {
        "seq": int(row["seq"]),
        "event_id": str(row["event_id"]),
        "type": event_type,
        "occurred_at": str(row["occurred_at"]),
        "actor": str(row["actor"]),
        "task_id": str(row["task_id"]) if row["task_id"] is not None else None,
        "plan_id": str(row["plan_id"]) if row["plan_id"] is not None else None,
        "data_class": int(DataClass(int(row["data_class"]))),
        "payload": json.loads(str(row["payload_json"] or "{}")),
    }


def _event_routes(  # noqa: C901 — 路由族内聚
    router: APIRouter,
    engine: DbosTaskEngine,
    events: EventLog,
    *,
    sse_poll_s_fn: Callable[[], float] = lambda: 1.0,
) -> None:
    """领域事件读取/SSE。

    多用户可见性（步级实时推送配套）：analyst/admin 与旧令牌模式可见全部非对话事件；
    ``Role.USER`` 只看到**自己提交的任务**的事件以及**归属自己会话的 ``chat.message``**；
    所有角色的 ``chat.message`` 事件均严格按会话属主隔离（管理员亦不可看到他人对话事件）。
    """

    def _scope_user(request: Request) -> tuple[str | None, Principal | None]:
        """返回 ``(按提交者过滤的用户名或 None, 当前主体)``。"""
        from bacmap.store.users import Role

        principal = require_any(request, Permission.DATA_READ_ALL, Permission.DATA_READ)
        if principal is not None and principal.role is Role.USER:
            return principal.username, principal
        return None, principal

    def _visible_events(
        after: int,
        limit: int,
        task_id: str | None,
        plan_id: str | None,
        username: str | None,
        principal: Principal | None,
    ) -> tuple[list[dict[str, Any]], int]:
        bounded = max(1, min(limit, 500))
        visible: list[dict[str, Any]] = []
        scan_cursor = after
        last_scanned = after
        batch_size = max(bounded, 100)
        # 在 SQL 层 LEFT JOIN tasks 过滤归属（避免 >500 任务截断），并放行
        # chat.message 进入属主二次过滤，确保 Role.USER 收到自身自动解读通知且
        # 绝不向任何其他用户（含管理员）泄露他人会话事件。
        with contextlib.closing(sqlite3.connect(str(engine.db), timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            while len(visible) < bounded:
                clauses = ["e.seq > ?", "e.data_class <= ?"]
                params: list[Any] = [scan_cursor, int(DataClass.D4)]
                if username is not None:
                    clauses.append(
                        "((e.type != 'chat.message' AND t.submitted_by = ?)"
                        " OR e.type = 'chat.message')"
                    )
                    params.append(username)
                if task_id is not None:
                    clauses.append("e.task_id = ?")
                    params.append(task_id)
                if plan_id is not None:
                    clauses.append("e.plan_id = ?")
                    params.append(plan_id)
                params.append(batch_size)
                join_sql = (
                    " LEFT JOIN tasks t ON t.task_id = e.task_id"
                    if username is not None
                    else ""
                )
                rows = conn.execute(
                    f"SELECT e.* FROM events e{join_sql}"  # noqa: S608 — placeholders only
                    " WHERE " + " AND ".join(clauses) + " ORDER BY e.seq LIMIT ?",
                    params,
                ).fetchall()
                if not rows:
                    break
                for row in rows:
                    seq = int(row["seq"])
                    scan_cursor = seq
                    last_scanned = seq
                    item = _row_to_event_dict(row)
                    if item["type"] == "chat.message":
                        payload = item["payload"]
                        if not isinstance(payload, dict) or not _chat_message_visible(
                            payload, principal
                        ):
                            continue
                    visible.append(item)
                    if len(visible) >= bounded:
                        break
                if len(rows) < batch_size:
                    break
        return visible, last_scanned

    def _clamp_seq(raw: int) -> int:
        if raw < 0:
            return 0
        if raw > _SQLITE_INT64_MAX:
            return _SQLITE_INT64_MAX
        return raw

    def _parse_event_id(raw: str, fallback: int) -> int:
        if not raw or not (raw.isascii() and raw.isdigit()):
            return _clamp_seq(fallback)
        digits = raw.lstrip("0")
        if not digits:
            return 0
        if len(digits) > 19:
            return _SQLITE_INT64_MAX
        return _clamp_seq(int(digits))

    @router.get("/events")
    def list_events(
        request: Request,
        after: int = 0,
        limit: int = 100,
        task_id: str | None = None,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        after = _clamp_seq(after)
        scope_user, principal = _scope_user(request)
        max_seq = events.last_seq()
        items, last_scanned = _visible_events(
            after, limit, task_id, plan_id, scope_user, principal
        )
        if items:
            last_seq = int(items[-1]["seq"])
        elif last_scanned > after:
            last_seq = last_scanned
        elif scope_user is not None and max_seq > after:
            # 本页没有可见事件：把游标推到当前最新 seq，避免轮询反复重扫
            # 同一个被过滤的区间（after 保持不变会无限重查）。
            last_seq = max_seq
        else:
            last_seq = after
        return {
            "events": items,
            "last_seq": last_seq,
            # v1.10.30：SSE 起点必须是最新 seq，否则会重放全部历史事件。
            "max_seq": max_seq,
        }

    @router.get("/events/stream")
    def stream_events(
        request: Request, after: int = 0, timeout: int = _SSE_MAX_S
    ) -> Any:
        scope_user, principal = _scope_user(request)
        revalidate = make_stream_revalidator(request, principal)
        header = request.headers.get("last-event-id", "").strip()
        cursor = _parse_event_id(header, after)
        deadline = time.monotonic() + max(0, min(timeout, _SSE_MAX_S))

        def _poll() -> tuple[int, list[dict[str, Any]], bool]:
            # 每次轮询前重新校验连接凭据（会话/API token/账号禁用/角色变更），
            # 失效立即终止流，不把入口鉴权结果冻结到整个长连接生命周期。
            if not revalidate():
                return cursor, [], False
            # 同步引擎/SQLite 调用必须放在 worker 线程：DBOS retrieve_workflow
            # 在事件循环内会 RuntimeError，且阻塞轮询会卡住所有并发请求。
            engine.count_states()
            max_seq = events.last_seq()
            batch, last_scanned = _visible_events(
                cursor, 200, None, None, scope_user, principal
            )
            if batch:
                next_cursor = int(batch[-1]["seq"])
            elif max_seq > cursor:
                next_cursor = max(last_scanned, max_seq)
            else:
                next_cursor = cursor
            return next_cursor, batch, True

        async def gen() -> AsyncIterator[str]:
            nonlocal cursor
            # 异步生成器：同步迭代器会被 starlette 放进线程池执行——每条 SSE
            # 连接在存活期内独占一个线程池线程（time.sleep 阻塞），并发连接
            # 可耗尽线程池拖垮所有同步端点。asyncio.sleep 让出循环不占线程；
            # 轮询/对账/读表通过 to_thread 进入线程池，不阻塞事件循环。
            while True:
                cursor, batch, still_valid = await asyncio.to_thread(_poll)
                if not still_valid:
                    return
                for e in batch:
                    data = json.dumps(e, ensure_ascii=False)
                    yield f"id: {e['seq']}\nevent: {e['type']}\ndata: {data}\n\n"
                if time.monotonic() >= deadline:
                    return
                yield ": keepalive\n\n"
                await asyncio.sleep(sse_poll_s_fn())

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
