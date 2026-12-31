"""Database selection, panel defaults, and background tool-DB install routes."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request

from bacmap.application.errors import Conflict
from bacmap.core.tool_selection import SelectionError, ToolSelection, is_legacy_path
from bacmap.core.tool_selection_validate import DbCatalogEntry, build_options
from bacmap.interfaces.web._api_common import SelectionUpdateBody, _require_csrf
from bacmap.interfaces.web.rbac import Permission, has_permission, require_permission
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine


def _selection_routes(router: APIRouter, engine: DbosTaskEngine) -> None:  # noqa: C901
    """分析数据库选择：用户读选项；管理员写默认值/安装缺失库（v1.10.72）。"""

    from bacmap.interfaces.web.databases import DatabaseInstallService

    installs = DatabaseInstallService(Path(engine.home))

    def _tool_jobs(tool: str) -> list[dict[str, object]]:
        return [job for job in installs.jobs() if job.get("tool") == tool]

    def _gside_payload() -> dict[str, Any]:
        from bacmap.tools.tool_catalog import fetch_gside_catalog

        raw = fetch_gside_catalog()
        raw_layers = raw.get("layers")
        layers: dict[str, Any] = raw_layers if isinstance(raw_layers, dict) else {}
        raw_modes = raw.get("modes")
        modes: dict[str, Any] = raw_modes if isinstance(raw_modes, dict) else {}
        rows: list[dict[str, Any]] = []
        for mode, raw_entries in modes.items():
            # gside 的 `all` 是 ani+mash 的组合安装快捷方式，不是独立数据库。
            if str(mode).strip().lower() == "all":
                continue
            entries = raw_entries if isinstance(raw_entries, list) else []
            raw_info = layers.get(mode)
            info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "default")
                is_default = bool(entry.get("default")) or name == "default"
                rows.append(
                    {
                        "mode": str(mode),
                        "name": name,
                        "database": str(mode) if is_default else f"{mode}:{name}",
                        "selector": f"{mode}:{name}",
                        "default": is_default,
                        "ready": bool(entry.get("ready")),
                        "path": str(entry.get("path") or ""),
                        "description": str(info.get("description") or ""),
                        "size": str(info.get("size") or ""),
                        "inputs": str(info.get("inputs") or ""),
                        # 上游 gside 的 setup 只安装每层 default；命名库是本地
                        # 自定义库（bundled/custom source），不能从 catalog 下载。
                        "installable": is_default,
                    }
                )
        rows.sort(
            key=lambda row: (row["mode"], 0 if row["default"] else 1, row["name"])
        )
        return {
            "available": bool(raw),
            "databases": rows,
            "installs": _tool_jobs("gside"),
        }

    def _gmlst_payload() -> dict[str, Any]:
        from bacmap.tools.tool_catalog import fetch_gmlst_schemes

        catalog = fetch_gmlst_schemes()
        rows = [
            entry.model_dump(mode="json") for _, entry in sorted(catalog.items())
        ]
        return {
            "available": bool(catalog),
            "schemes": rows,
            "downloaded": sum(1 for row in rows if row.get("downloaded")),
            "installs": _tool_jobs("gmlst"),
        }

    def _panel_section(
        selection: ToolSelection, catalog: Mapping[str, DbCatalogEntry]
    ) -> dict[str, Any]:
        from bacmap.core.analysis.database_panels import (
            DEFAULT_PANELS,
            PANEL_DATABASES,
            PANEL_GROUP_LABELS,
            PANEL_GROUPS,
        )

        panel_options: list[dict[str, Any]] = []
        for group, databases in PANEL_GROUPS.items():
            for database in databases:
                entry = catalog.get(database)
                panel_options.append(
                    {
                        "name": database,
                        "category": group,
                        "category_label": PANEL_GROUP_LABELS[group],
                        "description": getattr(entry, "description", "")
                        if entry
                        else "",
                        "installed": bool(getattr(entry, "installed", False))
                        if entry
                        else False,
                        "available": entry is not None,
                    }
                )
        return {
            "panels": selection.panel_groups(),
            "panel_defaults": {k: list(v) for k, v in DEFAULT_PANELS.items()},
            "panel_groups": {
                group: {
                    "label": PANEL_GROUP_LABELS[group],
                    "databases": list(databases),
                }
                for group, databases in PANEL_GROUPS.items()
            },
            "panel_options": panel_options,
            "all_panel_databases": list(PANEL_DATABASES),
        }

    def _load_selection_and_catalog() -> tuple[
        ToolSelection, dict[str, DbCatalogEntry], Path | None
    ]:
        from bacmap.core.tool_selection import load_selection, resolve_selection_path
        from bacmap.tools.tool_catalog import fetch_gspec_catalog

        selection = load_selection(home=engine.home)
        catalog = fetch_gspec_catalog()
        resolved = resolve_selection_path(home=engine.home)
        return selection, catalog, resolved

    def _build_payload(
        selection: ToolSelection,
        catalog: Mapping[str, DbCatalogEntry],
        resolved: Path | None,
        *,
        include_admin: bool = True,
    ) -> dict[str, Any]:
        panel_section = _panel_section(selection, catalog)
        if not include_admin:
            return panel_section
        # options_payload() would re-read the overlay and re-run `gspec db list`
        # a second time per request; build from the catalog/selection fetched once.
        options = build_options(
            selection,
            catalog=catalog,
            gmlst_catalog=None,
            species=None,
            selection_path=str(resolved or ""),
            legacy_selection=is_legacy_path(resolved),
        ).model_dump(by_alias=True, mode="json")
        return {
            **options,
            **panel_section,
            "installs": installs.jobs(),
            "selection_path": str(
                resolved or (Path(engine.home) / "config" / "tool_selection.yaml")
            ),
        }

    def _payload(*, include_admin: bool = True) -> dict[str, Any]:
        selection, catalog, resolved = _load_selection_and_catalog()
        return _build_payload(selection, catalog, resolved, include_admin=include_admin)

    @router.get("/selection/options")
    def selection_options(request: Request) -> dict[str, Any]:
        principal = require_permission(request, Permission.TASK_SUBMIT)
        admin = principal is None or has_permission(principal, Permission.SYSTEM_MANAGE)
        return _payload(include_admin=admin)

    @router.put("/selection")
    def update_selection(request: Request, body: SelectionUpdateBody) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        from bacmap.core.analysis.database_panels import PANEL_DATABASES
        from bacmap.core.pathogen_registry import load_registry
        from bacmap.core.tool_selection import (
            DEFAULT_SELECTION_REL,
            GspecSelection,
            SpeciesSelection,
            default_gspec_databases,
            resolve_selection_path,
            write_selection,
        )

        selection, catalog, resolved_before = _load_selection_and_catalog()
        known = set(catalog) if catalog else set()

        if body.panels is not None:
            flat = [item for values in body.panels.values() for item in values]
            bad = [item for item in flat if item not in PANEL_DATABASES]
            if bad:
                raise HTTPException(
                    400, f"未知/非面板数据库: {', '.join(sorted(set(bad)))}"
                )
            try:
                from bacmap.core.tool_selection import PanelSelection as _Panel

                selection = selection.model_copy(
                    update={"panels": _Panel(**body.panels)}
                )
            except ValueError as exc:
                raise HTTPException(400, f"面板配置无效: {exc}") from exc

        if body.species is not None:
            registry = load_registry()
            species = dict(selection.species)
            for code, raw_databases in body.species.items():
                key = str(code).strip().upper()
                if key != "UNK" and key not in registry.pathogens:
                    raise HTTPException(400, f"未知物种码: {key}")
                databases = list(
                    dict.fromkeys(
                        str(item).strip()
                        for item in raw_databases
                        if str(item).strip()
                    )
                )
                bad = [
                    item
                    for item in databases
                    if item not in PANEL_DATABASES and known and item not in known
                ]
                if bad:
                    raise HTTPException(
                        400, f"未知数据库: {', '.join(sorted(set(bad)))}"
                    )
                panel_hits = [item for item in databases if item in PANEL_DATABASES]
                if panel_hits:
                    raise HTTPException(
                        400,
                        "通用毒力/耐药/质粒库请在 panels 中设置，不要放进物种特异库: "
                        + ", ".join(panel_hits),
                    )
                current = species.get(key) or SpeciesSelection()
                defaults = default_gspec_databases(key, registry=registry)
                gspec = (
                    None
                    if databases == defaults
                    else GspecSelection(mode="replace", databases=databases)
                )
                updated = current.model_copy(update={"gspec": gspec})
                if updated.gspec is None and updated.gmlst is None:
                    species.pop(key, None)
                else:
                    species[key] = updated
            selection = selection.model_copy(update={"species": species})

        target = resolved_before or (Path(engine.home) / DEFAULT_SELECTION_REL)
        try:
            write_selection(selection, target)
        except (SelectionError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        # Overlay path may have just been created; keep the already-fetched
        # selection/catalog instead of spawning gspec a second time.
        resolved_after = resolve_selection_path(home=engine.home) or target
        return _build_payload(selection, catalog, resolved_after)

    @router.get("/selection/installs")
    def selection_installs(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.SYSTEM_MANAGE)
        return {"installs": installs.jobs()}

    @router.post("/selection/installs/dismiss-failed")
    def dismiss_failed_installs(
        request: Request,
        name: str = "",
        tool: str = "",
    ) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        tool_map: dict[str, Literal["gspec", "gside", "gmlst"]] = {
            "gspec": "gspec",
            "gside": "gside",
            "gmlst": "gmlst",
        }
        clean_tool: Literal["gspec", "gside", "gmlst"] | None = None
        if tool.strip():
            mapped = tool_map.get(tool.strip().lower())
            if mapped is None:
                raise HTTPException(400, f"invalid database tool: {tool!r}")
            clean_tool = mapped
        clean_name = name.strip() or None
        dismissed = installs.dismiss_failed(name=clean_name, tool=clean_tool)
        return {"dismissed": dismissed, "installs": installs.jobs()}

    @router.post("/selection/databases/{name}/install", status_code=202)
    def install_database(request: Request, name: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        from bacmap.tools.tool_catalog import fetch_gspec_catalog

        catalog = fetch_gspec_catalog()
        if catalog and name not in catalog:
            raise HTTPException(404, f"unknown gspec database: {name}")
        entry = catalog.get(name)
        if entry is not None and entry.installed:
            raise HTTPException(409, f"database already installed: {name}")
        try:
            return installs.start(name)
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/selection/databases/{name}/update", status_code=202)
    def update_database(request: Request, name: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        from bacmap.tools.tool_catalog import fetch_gspec_catalog

        catalog = fetch_gspec_catalog()
        if catalog and name not in catalog:
            raise HTTPException(404, f"unknown gspec database: {name}")
        entry = catalog.get(name)
        if entry is not None and not entry.installed:
            raise HTTPException(409, f"database not installed: {name}")
        try:
            return installs.start(name, action="update")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/selection/status")
    def selection_status(request: Request) -> dict[str, Any]:
        """轻量轮询：外部 CLI 安装 gspec 库后，页面无需手动刷新即可看到状态。"""
        require_permission(request, Permission.SYSTEM_MANAGE)
        from bacmap.tools.tool_catalog import fetch_gspec_catalog

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_catalog = pool.submit(fetch_gspec_catalog)
            f_gside = pool.submit(_gside_payload)
            f_gmlst = pool.submit(_gmlst_payload)
            catalog = f_catalog.result()
            gside = f_gside.result()
            gmlst = f_gmlst.result()
        return {
            "catalog_available": bool(catalog),
            "databases": {
                name: {
                    "installed": bool(entry.installed),
                    "indexed": bool(entry.indexed),
                }
                for name, entry in catalog.items()
            },
            "gside": {row["database"]: row for row in gside["databases"]},
            "gmlst": {
                row["name"]: {
                    "downloaded": bool(row.get("downloaded")),
                    "scheme_type": row.get("scheme_type", ""),
                }
                for row in gmlst["schemes"]
            },
            "installs": installs.jobs(),
        }

    @router.get("/selection/gside")
    def selection_gside(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.SYSTEM_MANAGE)
        return _gside_payload()

    @router.post("/selection/gside/{layer}/install", status_code=202)
    def install_gside(request: Request, layer: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        payload = _gside_payload()
        names = {row["database"]: row for row in payload["databases"]}
        target = names.get(layer) or next(
            (
                row
                for row in payload["databases"]
                if row["mode"] == layer and row["default"]
            ),
            None,
        )
        if payload["available"] and target is None:
            raise HTTPException(404, f"unknown gside database: {layer}")
        if target is not None and not target["installable"]:
            raise HTTPException(
                400,
                f"gside database {layer} is a named/custom database; "
                "install it from a local source",
            )
        if target is not None and target["ready"]:
            raise HTTPException(409, f"gside database already ready: {layer}")
        install_layer = target["mode"] if target is not None else layer
        try:
            return installs.start(install_layer, "gside")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/selection/gside/{layer}/update", status_code=202)
    def update_gside(request: Request, layer: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        payload = _gside_payload()
        names = {row["database"]: row for row in payload["databases"]}
        target = names.get(layer) or next(
            (
                row
                for row in payload["databases"]
                if row["mode"] == layer and row["default"]
            ),
            None,
        )
        if payload["available"] and target is None:
            raise HTTPException(404, f"unknown gside database: {layer}")
        if target is not None and not target["installable"]:
            raise HTTPException(
                400,
                f"gside database {layer} is a named/custom database; "
                "update it from a local source",
            )
        if target is not None and not target["ready"]:
            raise HTTPException(409, f"gside database not installed: {layer}")
        update_layer = target["mode"] if target is not None else layer
        try:
            return installs.start(update_layer, "gside", action="update")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/selection/gmlst")
    def selection_gmlst(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.SYSTEM_MANAGE)
        return _gmlst_payload()

    @router.post("/selection/gmlst/{scheme}/install", status_code=202)
    def install_gmlst(request: Request, scheme: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        payload = _gmlst_payload()
        names = {row["name"]: row for row in payload["schemes"]}
        if payload["available"] and scheme not in names:
            raise HTTPException(404, f"unknown gmlst scheme: {scheme}")
        if names.get(scheme, {}).get("downloaded"):
            raise HTTPException(409, f"gmlst scheme already downloaded: {scheme}")
        try:
            return installs.start(scheme, "gmlst")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/selection/gmlst/{scheme}/update", status_code=202)
    def update_gmlst(request: Request, scheme: str) -> dict[str, Any]:
        _require_csrf(request)
        require_permission(request, Permission.SYSTEM_MANAGE)
        payload = _gmlst_payload()
        names = {row["name"]: row for row in payload["schemes"]}
        if payload["available"] and scheme not in names:
            raise HTTPException(404, f"unknown gmlst scheme: {scheme}")
        if names.get(scheme) is not None and not names[scheme].get("downloaded"):
            raise HTTPException(409, f"gmlst scheme not downloaded: {scheme}")
        try:
            return installs.start(scheme, "gmlst", action="update")
        except RuntimeError as exc:
            raise Conflict(str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/selection/panels")
    def selection_panels(request: Request) -> dict[str, Any]:
        """提交分析时用的轻量选项：当前默认 + 可用面板库 + gside 可选库（不含宿主机路径）。"""
        require_permission(request, Permission.TASK_SUBMIT)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_payload = pool.submit(_payload, include_admin=False)
            f_gside = pool.submit(_gside_payload)
            payload = f_payload.result()
            gside = f_gside.result()
        gside_options = [
            {
                "mode": row["mode"],
                "name": row["name"],
                "selector": row["selector"],
                "database": row["database"],
                "default": row["default"],
                "ready": row["ready"],
                "description": row["description"],
            }
            for row in gside["databases"]
        ]
        return {
            "panels": payload["panels"],
            "panel_groups": payload["panel_groups"],
            "panel_options": payload["panel_options"],
            "gside_databases": gside_options,
        }
