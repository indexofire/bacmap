"""湿实验导入提案 API（v1.10.53，P1）。

流程：上传 → 本地解析/摘要 → ``pending_review`` → analyst/admin 审核 →
提交一个 ``record`` batch 任务。上传本身**不写**任何 specimen/isolate/library
元数据；文件保存在 ``$BACMAP_HOME/imports/<job_id>/``（0600），审核前不进入业务表。
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shutil
import sqlite3
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from bacmap.agent.llm.endpoints import load_llm_config
from bacmap.agent.llm.gateway import DataClassViolationError, LlmGateway, LlmUnavailableError
from bacmap.agent.llm.import_mapping import advise_import_mapping
from bacmap.config import config_path
from bacmap.interfaces._security import consteq
from bacmap.interfaces.cli.wetlab import parse_import_file
from bacmap.interfaces.web.auth import Principal, verify_csrf
from bacmap.interfaces.web.rbac import Permission, actor, require_permission
from bacmap.interfaces.web.wetlab import assert_rows_owned
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.users import Role, UserService
from bacmap.store.wetlab_targets import (
    assign_member_targets,
    assign_target_version,
    target_exists,
    target_owner,
    target_version,
)
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.records import ENGINE_KEYS, LabResultRecord, SpecimenAssign, parse_record
from bacmap.tasks.spec import TaskId, TaskType
from bacmap.tools.spec import DataClass

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_ALLOWED_SUFFIXES = {".xlsx", ".xlsm", ".csv", ".tsv", ".txt"}
_PROPOSAL_ENGINE_KEYS = ENGINE_KEYS | {"callback_url"}
_log = logging.getLogger(__name__)


def _release_approval_claim(
    engine: DbosTaskEngine, job_id: str, task_id: str
) -> None:
    """提交 record 任务失败时把原子 claim 回滚为 pending_review。"""
    db = Path(engine.home) / "data" / "bacmap.sqlite"
    now = datetime.now(UTC).isoformat()
    try:
        with contextlib.closing(sqlite3.connect(str(db), timeout=30)) as conn, conn:
            conn.execute(
                "UPDATE import_jobs SET status = 'pending_review', reviewed_by = '',"
                " reviewed_at = '', review_note = '', task_id = '', updated_at = ?"
                " WHERE job_id = ? AND status = 'submitted' AND task_id = ?",
                (now, job_id, task_id),
            )
    except sqlite3.Error:
        _log.exception("failed to release import approval claim for %s", job_id)


def _imports_home(engine: DbosTaskEngine) -> Path:
    return Path(engine.home) / "imports"


def _ensure_confined_imports_dir(engine: DbosTaskEngine) -> Path:
    imports_root = _imports_home(engine)
    if imports_root.is_symlink():
        raise HTTPException(409, "imports directory must not be a symlink")
    if imports_root.exists():
        try:
            resolved_imports = imports_root.resolve()
        except (OSError, RuntimeError) as exc:
            raise HTTPException(409, "invalid imports directory") from exc
        if not resolved_imports.is_relative_to(Path(engine.home).resolve()):
            raise HTTPException(409, "imports directory escapes bacmap home")
    return imports_root


def _resolve_verified_import_path(  # noqa: C901 — 路径限域 + O_NOFOLLOW + 流式校验内聚
    engine: DbosTaskEngine,
    job: dict[str, Any],
    raw_path: Path | None,
) -> Path:
    """Confine an import file to ``$BACMAP_HOME/imports/<job_id>/`` and verify size/SHA256."""
    if raw_path is None:
        raise HTTPException(409, "import file is missing")
    job_id = str(job.get("job_id") or "").strip()
    if not job_id or "/" in job_id or "\\" in job_id or ".." in job_id:
        raise HTTPException(409, "import file path is outside imports directory")
    imports_root = _imports_home(engine)
    if imports_root.is_symlink():
        raise HTTPException(409, "imports directory must not be a symlink")
    job_dir = imports_root / job_id
    if job_dir.is_symlink():
        raise HTTPException(409, "import job directory must not be a symlink")
    if raw_path.is_symlink():
        raise HTTPException(409, "import file must not be a symlink")
    try:
        imports_resolved = imports_root.resolve()
        job_dir_resolved = job_dir.resolve()
        resolved = raw_path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(409, "import file is missing") from exc
    if job_dir_resolved.parent != imports_resolved:
        raise HTTPException(409, "import job directory is outside imports directory")
    if resolved == job_dir_resolved or not resolved.is_relative_to(job_dir_resolved):
        raise HTTPException(409, "import file path is outside job directory")
    abs_raw = Path(os.path.abspath(raw_path))
    try:
        rel_from_job = abs_raw.relative_to(job_dir_resolved)
    except ValueError:
        try:
            rel_from_job = abs_raw.relative_to(Path(os.path.abspath(job_dir)))
        except ValueError as exc:
            raise HTTPException(409, "import file path traverses a symlink") from exc
    probe = job_dir
    for part in rel_from_job.parts:
        probe = probe / part
        if probe.is_symlink():
            raise HTTPException(409, "import file path must not traverse a symlink")
    expected_sha = str(job.get("file_sha256") or "").strip()
    if not expected_sha:
        raise HTTPException(409, "import file checksum is missing")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(resolved, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HTTPException(409, "import file is missing")
        if st.st_size > MAX_UPLOAD_BYTES:
            raise HTTPException(409, "import file exceeds size limit")
        digest = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise HTTPException(409, "import file exceeds size limit")
                digest.update(chunk)
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(409, "import file is missing") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    if not consteq(digest.hexdigest(), expected_sha):
        raise HTTPException(409, "import file changed after upload")
    return resolved


def _job_service(engine: DbosTaskEngine) -> ImportJobService:
    return ImportJobService(Path(engine.home) / "data" / "bacmap.sqlite")


def _require_csrf(request: Request) -> None:
    if not verify_csrf(request, request.headers.get("x-csrf-token", "")):
        raise HTTPException(403, "CSRF check failed")


def _audit(
    engine: DbosTaskEngine,
    type_: EventType,
    *,
    actor_name: str,
    payload: dict[str, Any],
) -> None:
    try:
        EventLog(engine.db).append(
            type_,
            actor=actor_name,
            payload=payload,
            data_class=DataClass.D2,
        )
    except Exception:  # 审计旁路不阻断导入
        import logging

        logging.getLogger(__name__).warning("import audit failed", exc_info=True)


def _scope_creator(principal: Principal | None, fallback: str) -> str | None:
    """普通用户只看自己的提案；analyst/admin（或旧模式）看全部。"""
    if principal is None:
        return None
    return principal.username if principal.role is Role.USER else None


_OWNER_KINDS = {
    "metadata",
    "specimen_metadata",
    "library_metadata",
    "lab_result",
    "specimen_assign",
    "specimen_create",
    "isolate_create",
}


def _submitter_role(engine: DbosTaskEngine, username: str) -> Role | None:
    with UserService(Path(engine.home) / "data" / "bacmap.sqlite") as users:
        user = users.get_by_username(username)
    return user.role if user is not None else None


def _with_cas_constraints(
    home: Path,
    job: dict[str, Any],
    params: dict[str, Any],
) -> dict[str, Any]:
    """Attach approval-time target/version/owner/member constraints for the record task."""
    target_type = str(job.get("target_type") or "")
    target_id = str(job.get("target_id") or "")
    summary = job.get("summary") or {}
    kind = str(params.get("kind") or "")
    # LabResultRecord create proposals carry the subject in owner_target_*.
    if (
        target_type == "lab"
        and (not target_id or not target_exists(home, "lab", target_id))
        and summary.get("owner_target_type")
    ):
        target_type = str(summary.get("owner_target_type") or "")
        target_id = str(summary.get("owner_target_id") or "")
    if not target_type or not target_id:
        return params
    exists = target_exists(home, target_type, target_id)
    expected_owner = target_owner(home, target_type, target_id) if exists else ""
    if kind == "specimen_assign":
        expected_version = target_version(home, target_type, target_id)
    else:
        expected_version = str(job.get("base_version") or "") or target_version(
            home, target_type, target_id
        )
    constraints: dict[str, Any] = {
        "expected_base_version": expected_version,
        "expected_target_type": target_type,
        "expected_target_id": target_id,
        "expected_target_exists": True if kind == "lab_result" else bool(exists),
        "expected_owner_user_id": expected_owner,
    }
    if kind == "specimen_assign":
        constraints["expected_member_targets"] = assign_member_targets(
            home,
            params.get("isolates") or [],
            params.get("datasets") or [],
        )
    candidate = {**params, **constraints}
    try:
        parse_record(candidate)
    except ValueError:
        return params
    return candidate


def _inject_owner(params: dict[str, Any], owner: str) -> dict[str, Any]:
    """把审核通过的数据归属到提交人（只对写类 kind；已有 owner 不会被覆盖）。"""
    kind = str(params.get("kind") or "")
    if kind == "batch":
        for row in params.get("rows") or []:
            if isinstance(row, dict) and row.get("kind") in _OWNER_KINDS:
                row["owner_user_id"] = owner
    elif kind in _OWNER_KINDS:
        params["owner_user_id"] = owner
    return params


def _job_or_404(svc: ImportJobService, job_id: str) -> dict[str, Any]:
    job = svc.get(job_id)
    if job is None:
        raise HTTPException(404, "no such import job")
    return job


def _ensure_job_access(principal: Principal | None, job: dict[str, Any]) -> None:
    if principal is None:
        return
    if principal.role is Role.USER and job["created_by"] != principal.username:
        raise HTTPException(404, "no such import job")


def _safe_parse(
    path: Path,
    home: Path,
    sheet_args: dict[str, Any],
    *,
    owner_user_id: str | None = None,
) -> tuple[Any, dict[str, Any], list[str]]:
    return parse_import_file(
        path,
        home=home,
        specimen_sheet=str(sheet_args.get("specimen_sheet") or ""),
        isolate_sheet=str(sheet_args.get("isolate_sheet") or ""),
        metadata_sheet=str(sheet_args.get("metadata_sheet") or ""),
        library_sheet=str(sheet_args.get("library_sheet") or ""),
        lab_sheet=str(sheet_args.get("lab_sheet") or ""),
        lab_subject=str(sheet_args.get("lab_subject") or "auto"),
        owner_user_id=owner_user_id,
    )


def _parse_or_http_error(
    path: Path,
    home: Path,
    sheet_args: dict[str, Any],
    *,
    status: int,
    message: str,
    owner_user_id: str | None = None,
) -> tuple[Any, dict[str, Any], list[str]]:
    """Run the untrusted-file parser and map any format failure to a 4xx."""
    try:
        return _safe_parse(path, home, sheet_args, owner_user_id=owner_user_id)
    except HTTPException:
        raise
    except Exception as exc:  # zipfile.BadZipFile/openpyxl/csv/Unicode/OSError...
        _log.warning("import parse failed for %s: %s", path, exc, exc_info=True)
        raise HTTPException(
            status, f"{message}: {type(exc).__name__}: {exc}"
        ) from exc


_UNKNOWN_TARGET_MARKERS = (
    "unknown isolate/library/specimen:",
    "unknown specimen/specimen-linked id:",
    "unknown specimen/isolate/library:",
    "unknown library:",
    "unknown specimen:",
)


def _extract_unknown_targets(errors: list[str]) -> list[str] | None:
    """If every parse error is an unknown-target lookup miss, return submitted target tokens."""
    if not errors:
        return None
    targets: list[str] = []
    for err in errors:
        matched_marker = next((m for m in _UNKNOWN_TARGET_MARKERS if m in err), None)
        if matched_marker is None:
            return None
        tail = err.split(matched_marker, 1)[1].strip().strip("'\"")
        if tail and tail not in targets:
            targets.append(tail)
    return targets


def build_import_routes(app: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901 — 路由族内聚
    @app.post("/imports")
    def upload_import(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008 — FastAPI 依赖注入签名
        specimen_sheet: str = Form(""),
        isolate_sheet: str = Form(""),
        metadata_sheet: str = Form(""),
        library_sheet: str = Form(""),
        lab_sheet: str = Form(""),
        lab_subject: str = Form("auto"),
    ) -> JSONResponse:
        _require_csrf(request)
        principal = require_permission(request, Permission.IMPORT_SUBMIT)
        filename = Path(file.filename or "").name
        suffix = Path(filename).suffix.lower()
        if not filename or suffix not in _ALLOWED_SUFFIXES:
            raise HTTPException(400, "unsupported file; use .xlsx/.xlsm/.csv/.tsv")
        if len(filename) > 512:
            raise HTTPException(400, "filename is too long (max 512 characters)")
        data = file.file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "file too large (max 20 MB)")
        imports_root = _ensure_confined_imports_dir(engine)
        job_id = "imp_" + uuid.uuid4().hex[:16]
        root = imports_root / job_id
        committed = False
        job: dict[str, Any] | None = None
        try:
            root.mkdir(parents=True, mode=0o700)
            target = root / f"upload{suffix}"
            target.write_bytes(data)
            with contextlib.suppress(OSError):
                target.chmod(0o600)
            sheet_args = {
                "specimen_sheet": specimen_sheet.strip(),
                "isolate_sheet": isolate_sheet.strip(),
                "metadata_sheet": metadata_sheet.strip(),
                "library_sheet": library_sheet.strip(),
                "lab_sheet": lab_sheet.strip(),
                "lab_subject": (
                    lab_subject
                    if lab_subject in {"auto", "isolate", "specimen"}
                    else "auto"
                ),
            }
            scoped_owner = (
                principal.username
                if principal is not None and principal.role is Role.USER
                else None
            )
            record, summary, errors = _parse_or_http_error(
                target,
                Path(engine.home),
                sheet_args,
                status=400,
                message="import parse failed",
                owner_user_id=scoped_owner,
            )
            if errors or record is None:
                if scoped_owner is not None:
                    unknown_targets = _extract_unknown_targets(errors)
                    if unknown_targets is not None:
                        suffix = (
                            ": " + ", ".join(unknown_targets[:10])
                            if unknown_targets
                            else ""
                        )
                        raise HTTPException(
                            403,
                            "rows target unknown or unowned data" + suffix,
                        )
                return JSONResponse(
                    {
                        "code": "validation_error",
                        "error": "import has invalid rows",
                        "details": errors[:50],
                    },
                    status_code=400,
                )
            if principal is not None and principal.role is Role.USER:
                denied = assert_rows_owned(
                    Path(engine.home), record.rows, principal.username
                )
                if denied:
                    raise HTTPException(
                        403,
                        "rows target data you do not own: "
                        + ", ".join(sorted(set(denied))[:10]),
                    )
            with _job_service(engine) as svc:
                try:
                    job = svc.create(
                        job_id=job_id,
                        filename=filename,
                        file_sha256=hashlib.sha256(data).hexdigest(),
                        file_path=target,
                        created_by=actor(request, "web"),
                        sheet_args=sheet_args,
                        summary=summary,
                        errors=[],
                    )
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
            committed = True
        finally:
            if not committed:
                shutil.rmtree(root, ignore_errors=True)
        _audit(
            engine,
            EventType.IMPORT_UPLOADED,
            actor_name=actor(request, "web"),
            payload={"job_id": job_id, "filename": filename, "rows": summary},
        )
        if job is None:  # pragma: no cover — committed implies created job
            raise RuntimeError("created import job is missing")
        return JSONResponse(job, status_code=201)

    @app.get("/imports")
    def list_imports(
        request: Request,
        limit: int = 50,
        offset: int = 0,
        status: str = "",
        kind: str = "",
        sort: str = "created_at",
        order: str = "desc",
    ) -> dict[str, Any]:
        principal = require_permission(request, Permission.IMPORT_SUBMIT)
        eff_offset = max(0, min(int(offset), (1 << 63) - 1))
        with _job_service(engine) as svc:
            items = svc.list(
                limit=max(1, min(limit, 200)),
                offset=eff_offset,
                created_by=_scope_creator(principal, actor(request, "web")),
                status=status.strip(),
                kind=kind.strip(),
                sort=sort,
                order=order,
            )
            total = svc.count(
                created_by=_scope_creator(principal, actor(request, "web")),
                status=status.strip(),
                kind=kind.strip(),
            )
        return {
            "items": items,
            "total": total,
            "offset": max(0, offset),
            "limit": max(1, min(limit, 200)),
        }

    @app.get("/imports/{job_id}")
    def get_import(request: Request, job_id: str) -> dict[str, Any]:
        principal = require_permission(request, Permission.IMPORT_SUBMIT)
        with _job_service(engine) as svc:
            job = _job_or_404(svc, job_id)
        _ensure_job_access(principal, job)
        return job

    @app.post("/imports/{job_id}/advise")
    def advise_map(request: Request, job_id: str) -> Any:
        """AI 映射建议（只读顾问）：不写业务表，也不改上传文件。"""
        _require_csrf(request)
        principal = require_permission(request, Permission.IMPORT_SUBMIT)
        with _job_service(engine) as svc:
            job = _job_or_404(svc, job_id)
            _ensure_job_access(principal, job)
            if job["status"] != "pending_review":
                raise HTTPException(
                    409, f"import job is {job['status']}, not pending_review"
                )
            if job["kind"] != "import":
                raise HTTPException(409, "AI mapping advice is only for file imports")
            path = svc.file_path(job_id)
        verified_path = _resolve_verified_import_path(engine, job, path)
        scoped_owner = (
            principal.username
            if principal is not None and principal.role is Role.USER
            else None
        )
        record, _summary, errors = _parse_or_http_error(
            verified_path,
            Path(engine.home),
            job["sheet_args"],
            status=409,
            message="import file is no longer valid",
            owner_user_id=scoped_owner,
        )
        if errors or record is None:
            return JSONResponse(
                {
                    "code": "conflict",
                    "error": "import no longer valid",
                    "details": errors[:50],
                },
                status_code=409,
            )
        cfg = load_llm_config(config_path(Path(engine.home)))
        try:
            result = advise_import_mapping(record, cfg, LlmGateway(cfg))
        except LlmUnavailableError as exc:
            raise HTTPException(503, f"AI mapping advisor unavailable: {exc}") from exc
        except DataClassViolationError as exc:
            raise HTTPException(409, f"AI data policy rejected the request: {exc}") from exc
        _audit(
            engine,
            EventType.IMPORT_ADVISED,
            actor_name=actor(request, "web"),
            payload={
                "job_id": job_id,
                "endpoint": result.endpoint,
                "location": result.location,
                "data_class": result.data_class.name,
                "included_values": result.included_values,
            },
        )
        return {
            "job_id": job_id,
            "endpoint": result.endpoint,
            "location": result.location,
            "data_class": result.data_class.name,
            "included_values": result.included_values,
            "columns": [item.model_dump(mode="json") for item in result.advice.columns],
            "warnings": result.advice.warnings,
            "notes": result.advice.notes,
        }

    @app.get("/imports/{job_id}/preview")
    def preview_import(request: Request, job_id: str, limit: int = 20) -> dict[str, Any]:
        """返回提案的前 N 行（本地 D4 数据，仅授权用户/审核者可见）。"""
        principal = require_permission(request, Permission.IMPORT_SUBMIT)
        with _job_service(engine) as svc:
            job = _job_or_404(svc, job_id)
            _ensure_job_access(principal, job)
            path = svc.file_path(job_id)
        if job["kind"] != "import":
            payload = job.get("payload") or []
            return {
                "summary": job.get("summary") or {},
                "errors": [],
                "total": len(payload),
                "limit": max(1, min(limit, 50)),
                "rows": payload[: max(1, min(limit, 50))],
            }
        verified_path = _resolve_verified_import_path(engine, job, path)
        scoped_owner = (
            principal.username
            if principal is not None and principal.role is Role.USER
            else None
        )
        record, summary, errors = _parse_or_http_error(
            verified_path,
            Path(engine.home),
            job["sheet_args"],
            status=409,
            message="import file is no longer valid",
            owner_user_id=scoped_owner,
        )
        if record is None:
            return {"summary": summary, "errors": errors, "rows": []}
        cap = max(1, min(limit, 50))
        return {
            "summary": summary,
            "errors": errors,
            "total": len(record.rows),
            "limit": cap,
            "rows": [row.model_dump(mode="json") for row in record.rows[:cap]],
        }

    @app.post("/imports/{job_id}/approve")
    def approve_import(  # noqa: C901 — 文件导入与编辑提案共用审核状态机
        request: Request,
        job_id: str,
        force_self_approval: bool = False,
    ) -> Any:
        _require_csrf(request)
        principal = require_permission(request, Permission.IMPORT_REVIEW)
        with _job_service(engine) as svc:
            job = _job_or_404(svc, job_id)
            if job["status"] != "pending_review":
                raise HTTPException(409, f"import job is {job['status']}, not pending_review")
            reviewer = principal.username if principal is not None else actor(request, "web")
            if (
                principal is not None
                and reviewer == job["created_by"]
                and not (principal.role is Role.ADMIN and force_self_approval)
            ):
                raise HTTPException(
                    409,
                    "submitter cannot approve their own proposal; "
                    "an admin may force self-approval",
                )
            role = _submitter_role(engine, job["created_by"])
            if job["kind"] == "import":
                verified_path = _resolve_verified_import_path(
                    engine, job, svc.file_path(job_id)
                )
                record, summary, errors = _parse_or_http_error(
                    verified_path,
                    Path(engine.home),
                    job["sheet_args"],
                    status=409,
                    message="import file is no longer valid",
                    owner_user_id=job["created_by"] if role is Role.USER else None,
                )
                if errors or record is None:
                    return JSONResponse(
                        {
                            "code": "conflict",
                            "error": "import no longer valid",
                            "details": errors[:50],
                        },
                        status_code=409,
                    )
                if role is Role.USER:
                    denied = assert_rows_owned(
                        Path(engine.home), record.rows, job["created_by"]
                    )
                    if denied:
                        raise HTTPException(
                            409,
                            "target data is no longer owned by the submitter: "
                            + ", ".join(sorted(set(denied))[:10]),
                        )
                params: dict[str, Any] = {
                    "kind": "batch",
                    "rows": [row.model_dump(mode="json") for row in record.rows],
                }
            else:
                payload = job.get("payload") or []
                if not payload:
                    raise HTTPException(409, "proposal payload is empty")
                params = {
                    key: value
                    for key, value in dict(payload[0]).items()
                    if key not in _PROPOSAL_ENGINE_KEYS
                }
                try:
                    record = parse_record(params)
                except ValueError as exc:
                    raise HTTPException(409, f"proposal no longer valid: {exc}") from exc
                job_summary = job.get("summary") or {}
                if isinstance(record, LabResultRecord):
                    subj_type = (
                        "specimen" if record.subject_type == "specimen" else "isolate"
                    )
                    subj_id = record.subject_id or record.strain_id
                    if not target_exists(Path(engine.home), subj_type, subj_id):
                        raise HTTPException(
                            409, f"target {subj_type}:{subj_id} no longer exists"
                        )
                if job.get("base_version"):
                    if isinstance(record, SpecimenAssign) and job_summary.get("assign_cas"):
                        current = assign_target_version(
                            Path(engine.home),
                            record.specimen_id,
                            record.isolates,
                            record.datasets,
                        )
                    elif (
                        isinstance(record, LabResultRecord)
                        and job_summary.get("owner_target_type")
                        and job_summary.get("owner_target_id")
                    ):
                        current = target_version(
                            Path(engine.home),
                            str(job_summary["owner_target_type"]),
                            str(job_summary["owner_target_id"]),
                        )
                    else:
                        current = target_version(
                            Path(engine.home), job["target_type"], job["target_id"]
                        )
                    if current != job["base_version"]:
                        raise HTTPException(
                            409,
                            "target changed after the proposal was submitted; "
                            "ask the submitter to redo it",
                        )
                if role is Role.USER:
                    denied = assert_rows_owned(
                        Path(engine.home), [record], job["created_by"]
                    )
                    if denied:
                        raise HTTPException(
                            409,
                            "target data is no longer owned by the submitter: "
                            + ", ".join(sorted(set(denied))[:10]),
                        )
                summary = job.get("summary") or {}
            if role is not None:
                params = _inject_owner(params, job["created_by"])
            if job["kind"] != "import":
                params = _with_cas_constraints(Path(engine.home), job, params)
            # 每次审批尝试生成新的 task_id：mark_reviewed 已原子占用 pending_review
            # （重复点击/并发审核只能一个成功），而若上次提交在任务行插入后失败，
            # 审核回滚后重试必须创建新任务，而不是复用永久 FAILED 的旧任务 ID。
            # （job attempt 持久化/启动前崩溃对账仍由 store 侧跟进。）
            task_id = TaskId(uuid.uuid4().hex)
            # 先原子 claim（pending_review -> submitted），再提交 record 任务：
            # 并发 reject/withdraw 因 WHERE status='pending_review' 失败，不会
            # 出现“已拒绝/撤回但写任务已提交”的竞态。
            claimed = svc.mark_reviewed(
                job_id,
                status="submitted",
                reviewed_by=reviewer,
                task_id=str(task_id),
            )
            if claimed is None:
                raise HTTPException(409, "proposal was already reviewed")
            updated = claimed
        try:
            tid = engine.submit(
                TaskType.RECORD,
                params,
                f"web:{reviewer}",
                task_id=task_id,
            )
        except (ValueError, NotImplementedError) as exc:
            _release_approval_claim(engine, job_id, str(task_id))
            raise HTTPException(400, f"cannot submit record task: {exc}") from exc
        except Exception:
            _release_approval_claim(engine, job_id, str(task_id))
            raise
        _audit(
            engine,
            EventType.IMPORT_APPROVED,
            actor_name=reviewer,
            payload={"job_id": job_id, "task_id": str(tid), "rows": summary},
        )
        return updated

    @app.post("/imports/{job_id}/reject")
    def reject_import(request: Request, job_id: str, note: str = "") -> dict[str, Any]:
        _require_csrf(request)
        principal = require_permission(request, Permission.IMPORT_REVIEW)
        reviewer = principal.username if principal is not None else actor(request, "web")
        with _job_service(engine) as svc:
            job = _job_or_404(svc, job_id)
            if job["status"] != "pending_review":
                raise HTTPException(409, f"import job is {job['status']}, not pending_review")
            updated = svc.mark_reviewed(
                job_id, status="rejected", reviewed_by=reviewer, note=note
            )
            if updated is None:
                raise HTTPException(409, "import job was already reviewed")
        _audit(
            engine,
            EventType.IMPORT_REJECTED,
            actor_name=reviewer,
            payload={"job_id": job_id, "note": note[:300]},
        )
        return updated

    @app.post("/imports/{job_id}/withdraw")
    def withdraw_import(request: Request, job_id: str) -> dict[str, Any]:
        _require_csrf(request)
        principal = require_permission(request, Permission.IMPORT_SUBMIT)
        with _job_service(engine) as svc:
            job = _job_or_404(svc, job_id)
            _ensure_job_access(principal, job)
            if job["created_by"] != actor(request, "web"):
                raise HTTPException(403, "only the submitter can withdraw")
            if job["status"] != "pending_review":
                raise HTTPException(409, f"import job is {job['status']}, not pending_review")
            updated = svc.mark_reviewed(
                job_id,
                status="withdrawn",
                reviewed_by=actor(request, "web"),
                note="withdrawn by submitter",
            )
            if updated is None:
                raise HTTPException(409, "import job was already reviewed")
        return updated
