"""Web 模式 A 跨实验室脱敏溯源交换包接口（导出 / 查询 / 下载 / 临时只读比对）。

所有端点均执行权限校验（``Permission.DATA_READ_ALL``），写/POST 端点强制 CSRF，
绝不暴露宿主本地绝对路径，且临时比对（``POST /trace/compare``）仅在临时目录解包，
完成后立刻销毁，绝不写入本实验室 GOM 或 ``snv.sqlite``。
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from bacmap.application.errors import NotFound
from bacmap.core.analysis.trace_bundle import MAX_BUNDLE_UNCOMPRESSED_BYTES
from bacmap.interfaces.web.auth import require_csrf
from bacmap.interfaces.web.rbac import Permission, require_permission
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.workflow.trace_exchange import (
    PrefilterMode,
    compare_trace_bundle,
    export_trace_bundle,
    inspect_exported_bundle,
    list_exported_bundles,
    read_exported_bundle_part,
    resolve_exported_bundle,
)

_MAX_UPLOAD_BYTES = MAX_BUNDLE_UNCOMPRESSED_BYTES


class TraceExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_lab: str = Field(default="", max_length=128)
    include_cgmlst: bool = True
    include_skf: bool = True
    tags: dict[str, str] = Field(default_factory=dict)


class TraceCompareBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_id: str = Field(min_length=1, max_length=160)
    max_cgmlst_dist: int = Field(default=50, ge=0, le=5000)
    max_snps: int = Field(default=50, ge=0, le=50000)
    top_n: int = Field(default=20, ge=1, le=200)
    prefilter: PrefilterMode = "auto"
    prefilter_cgmlst_max: int = Field(default=100, ge=0, le=5000)


def _ensure_confined_exports_dir(home: Path) -> None:
    """Ensure ``home / 'exports' / 'trace'`` has no symlink segments inside ``home``."""
    home_raw = Path(home)
    home_resolved = home_raw.resolve()
    cur = home_raw
    for part in ("exports", "trace"):
        cur = cur / part
        if cur.is_symlink():
            raise HTTPException(409, "trace exports directory must not be a symlink")
    if cur.exists():
        try:
            resolved = cur.resolve()
        except (OSError, RuntimeError) as exc:
            raise HTTPException(409, "invalid trace exports directory") from exc
        if not resolved.is_relative_to(home_resolved):
            raise HTTPException(409, "trace exports directory escapes bacmap home")


def _download_urls(bundle_id: str, manifest: dict[str, Any]) -> dict[str, str | None]:
    modalities = manifest.get("modalities") or {}
    cg_inc = bool((modalities.get("cgmlst") or {}).get("included"))
    skf_inc = bool((modalities.get("skf") or {}).get("included"))
    encoded_id = quote(bundle_id, safe="")
    return {
        "bundle": f"/api/v1/trace/exports/{encoded_id}/download?part=bundle",
        "manifest": f"/api/v1/trace/exports/{encoded_id}/download?part=manifest",
        "cgmlst": (
            f"/api/v1/trace/exports/{encoded_id}/download?part=cgmlst" if cg_inc else None
        ),
        "skf": f"/api/v1/trace/exports/{encoded_id}/download?part=skf" if skf_inc else None,
    }


def _build_trace_compare_route(router: APIRouter, engine: DbosTaskEngine) -> None:
    @router.post("/trace/compare")
    async def trace_compare(
        request: Request,
        max_cgmlst_dist: Annotated[int, Query(ge=0, le=5000)] = 50,
        max_snps: Annotated[int, Query(ge=0, le=50000)] = 50,
        top_n: Annotated[int, Query(ge=1, le=200)] = 20,
        prefilter: Annotated[PrefilterMode, Query()] = "auto",
        prefilter_cgmlst_max: Annotated[int, Query(ge=0, le=5000)] = 100,
    ) -> dict[str, Any]:
        """临时只读比对外部溯源包（支持上传 zip 或指定 bundle_id），绝不写主库。"""
        require_permission(request, Permission.DATA_READ_ALL)
        require_csrf(request)
        ctype = (request.headers.get("content-type") or "").lower()

        if ctype.startswith("multipart/form-data"):
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise HTTPException(400, "multipart upload must provide a 'file' field")
            try:
                raw_bytes = await upload.read(_MAX_UPLOAD_BYTES + 1)
            finally:
                if hasattr(upload, "close"):
                    await upload.close()
            if not raw_bytes:
                raise HTTPException(400, "uploaded trace bundle is empty")
            if len(raw_bytes) > _MAX_UPLOAD_BYTES:
                raise HTTPException(413, "uploaded trace bundle exceeds size limit")

            def _run_upload_compare() -> dict[str, Any]:
                with tempfile.TemporaryDirectory(prefix="bacmap-trace-up-") as tmpdir:
                    tmp_zip = Path(tmpdir) / "uploaded.bacmap-trace.zip"
                    tmp_zip.write_bytes(raw_bytes)
                    return compare_trace_bundle(
                        engine.home,
                        tmp_zip,
                        max_cgmlst_dist=max_cgmlst_dist,
                        max_snps=max_snps,
                        top_n=top_n,
                        prefilter=prefilter,
                        prefilter_cgmlst_max=prefilter_cgmlst_max,
                    )

            try:
                return await run_in_threadpool(_run_upload_compare)
            except (ValueError, FileNotFoundError) as exc:
                raise HTTPException(400, str(exc)) from exc

        try:
            payload = await request.json()
            parsed = TraceCompareBody.model_validate(payload)
        except Exception as exc:
            raise HTTPException(422, f"invalid compare request body: {exc}") from exc

        _ensure_confined_exports_dir(Path(engine.home))

        def _run_bundle_compare() -> dict[str, Any]:
            bundle_path = resolve_exported_bundle(engine.home, parsed.bundle_id)
            return compare_trace_bundle(
                engine.home,
                bundle_path,
                max_cgmlst_dist=parsed.max_cgmlst_dist,
                max_snps=parsed.max_snps,
                top_n=parsed.top_n,
                prefilter=parsed.prefilter,
                prefilter_cgmlst_max=parsed.prefilter_cgmlst_max,
            )

        try:
            return await run_in_threadpool(_run_bundle_compare)
        except FileNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc


def build_trace_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """挂载 ``/api/v1/trace/*`` 跨实验室脱敏溯源交换包路由。"""

    @router.post("/trace/export/{sample_id}")
    def trace_export(
        request: Request,
        sample_id: str,
        body: TraceExportBody | None = None,
    ) -> dict[str, Any]:
        """导出指定样本的脱敏溯源交换包（cgMLST + 过门 SKA2 `.skf`）至 exports/trace/。"""
        require_permission(request, Permission.DATA_READ_ALL)
        require_csrf(request)
        _ensure_confined_exports_dir(Path(engine.home))
        opts = body or TraceExportBody()
        try:
            res = export_trace_bundle(
                engine.home,
                sample_id,
                source_lab=opts.source_lab,
                include_cgmlst=opts.include_cgmlst,
                include_skf=opts.include_skf,
                tags=opts.tags,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        bid = res["bundle_id"]
        return {
            "bundle_id": bid,
            "file_name": res["file_name"],
            "size_bytes": res["size_bytes"],
            "bundle_sha256": res["bundle_sha256"],
            "manifest": res["manifest"],
            "dropped_tag_keys": res["dropped_tag_keys"],
            "download_urls": _download_urls(bid, res["manifest"]),
        }

    @router.get("/trace/exports")
    def trace_list_exports(request: Request, limit: int = 100) -> dict[str, Any]:
        """列出本节点已导出的脱敏溯源交换包（含 cgMLST 与 SKF 状态/校验和）。"""
        require_permission(request, Permission.DATA_READ_ALL)
        _ensure_confined_exports_dir(Path(engine.home))
        items = list_exported_bundles(engine.home, limit=max(1, min(int(limit), 500)))
        for row in items:
            encoded_bid = quote(str(row["bundle_id"]), safe="")
            row["download_urls"] = {
                "bundle": f"/api/v1/trace/exports/{encoded_bid}/download?part=bundle",
                "manifest": f"/api/v1/trace/exports/{encoded_bid}/download?part=manifest",
                "cgmlst": (
                    f"/api/v1/trace/exports/{encoded_bid}/download?part=cgmlst"
                    if row["has_cgmlst"]
                    else None
                ),
                "skf": (
                    f"/api/v1/trace/exports/{encoded_bid}/download?part=skf"
                    if row["has_skf"]
                    else None
                ),
            }
        return {"items": items, "total": len(items)}

    @router.get("/trace/exports/{bundle_id}")
    def trace_inspect_export(
        request: Request,
        bundle_id: str,
        include_alleles: bool = False,
        max_alleles: int = 200,
    ) -> dict[str, Any]:
        """校验并查询单个已导出溯源交换包的 cgMLST 谱与 SKF 草图元数据。"""
        require_permission(request, Permission.DATA_READ_ALL)
        _ensure_confined_exports_dir(Path(engine.home))
        try:
            info = inspect_exported_bundle(
                engine.home,
                bundle_id,
                include_alleles=include_alleles,
                max_alleles=max(1, min(int(max_alleles), 5000)),
            )
        except FileNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        info["download_urls"] = _download_urls(info["manifest"]["bundle_id"], info["manifest"])
        return info

    @router.get("/trace/exports/{bundle_id}/download")
    def trace_download_export(
        request: Request,
        bundle_id: str,
        part: Literal["bundle", "manifest", "cgmlst", "skf"] = "bundle",
    ) -> Response:
        """下载已导出的完整交换包，或单独下载其中的 cgMLST JSON / SKA2 `.skf` 文件。"""
        require_permission(request, Permission.DATA_READ_ALL)
        _ensure_confined_exports_dir(Path(engine.home))
        try:
            data, media_type, filename = read_exported_bundle_part(engine.home, bundle_id, part)
        except FileNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        safe_fn = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).lstrip(".") or "trace_download"
        return Response(
            content=data,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{safe_fn}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    _build_trace_compare_route(router, engine)
