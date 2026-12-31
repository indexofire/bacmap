"""Third-party console theme API (admin-installed, local-only)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from bacmap.application.themes import MAX_PACKAGE_BYTES, ThemeService
from bacmap.interfaces.web.auth import verify_csrf
from bacmap.interfaces.web.rbac import Permission, require_permission
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine


def build_theme_routes(router: APIRouter, engine: DbosTaskEngine) -> None:
    """Mount ``/api/v1/themes`` routes.

    Listing and CSS are public local assets (the SPA's early-paint script asks
    for a saved theme before its normal API requests).  Install/delete are
    admin-only; in legacy token/loopback mode there is no account principal and
    the deployment operator keeps the old trusted-interface semantics.
    """

    def _service() -> ThemeService:
        return ThemeService(engine.home)

    def _require_csrf(request: Request) -> None:
        if not verify_csrf(request, request.headers.get("x-csrf-token", "")):
            raise HTTPException(403, "CSRF check failed")

    @router.get("/themes")
    def list_themes() -> dict[str, Any]:
        return {"items": [item.to_dict() for item in _service().list()]}

    @router.get("/themes/{theme_id}/theme.css")
    def theme_css(theme_id: str) -> Response:
        css = _service().read_css(theme_id)
        return Response(
            css,
            media_type="text/css",
            headers={"Cache-Control": "no-cache"},
        )

    def _ensure_confined_themes_dir() -> None:
        home_raw = Path(engine.home)
        themes_dir = home_raw / "themes"
        if themes_dir.is_symlink():
            raise HTTPException(409, "themes directory must not be a symlink")
        if themes_dir.exists():
            try:
                resolved = themes_dir.resolve()
            except (OSError, RuntimeError) as exc:
                raise HTTPException(409, "invalid themes directory") from exc
            if not resolved.is_relative_to(home_raw.resolve()):
                raise HTTPException(409, "themes directory escapes bacmap home")

    @router.post("/themes")
    async def install_theme(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008 — FastAPI dependency injection
    ) -> dict[str, Any]:
        require_permission(request, Permission.THEME_MANAGE)
        _require_csrf(request)
        _ensure_confined_themes_dir()
        data = await file.read(MAX_PACKAGE_BYTES + 1)
        if len(data) > MAX_PACKAGE_BYTES:
            raise HTTPException(413, "theme package is too large (max 2 MiB)")
        # ZIP 解压 + CSS 解析/校验/落盘是同步 I/O，不得阻塞事件循环。
        info = await run_in_threadpool(_service().install, data)
        return info.to_dict()

    @router.delete("/themes/{theme_id}")
    def delete_theme(request: Request, theme_id: str) -> dict[str, bool]:
        require_permission(request, Permission.THEME_MANAGE)
        _require_csrf(request)
        _service().delete(theme_id)
        return {"deleted": True}
