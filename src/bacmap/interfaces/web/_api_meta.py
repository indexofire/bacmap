"""Capabilities, sample catalogue, species summary, overview, stats, and search routes."""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from bacmap.application.errors import NotFound
from bacmap.interfaces.stats_summary import gather_stats
from bacmap.interfaces.views import (
    count_samples,
    overview_data,
    sample_detail,
    sample_page,
    sample_rows,
    search_page,
)
from bacmap.interfaces.web._api_common import (
    API_VERSION,
    _gvixb_sample_links,
    _limit,
    _offset,
)
from bacmap.interfaces.web.auth import principal_of
from bacmap.interfaces.web.rbac import (
    Permission,
    has_permission,
    require_permission,
    scoped_owner,
)
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine


def _meta_routes(  # noqa: C901 — 路由族内聚
    router: APIRouter,
    engine: DbosTaskEngine,
    *,
    sample_rows_fn: Callable[[DbosTaskEngine], list[dict[str, Any]]] = sample_rows,
    sample_detail_fn: Callable[[Path, str], dict[str, Any] | None] = sample_detail,
) -> None:
    @router.get("/capabilities")
    def capabilities(request: Request) -> dict[str, Any]:
        # v1.10.24：智能体对话嵌入清单（[[web.agent_embed]] 配置驱动）。
        from bacmap.interfaces.web.agent_embed import embeds_payload
        from bacmap.interfaces.web.chat import chat_capabilities_for_request
        from bacmap.research.reference_lookup import literature_online_available

        embeds = getattr(request.app.state, "agent_embeds", [])
        principal = principal_of(request)
        # 嵌入 URL 可能含本地智能体访问令牌（?token=...），只对旧模式/本地
        # 主体或全库读/系统管理角色返回；普通账号一律不下发。
        embeds_visible = (
            principal is None
            or has_permission(principal, Permission.SYSTEM_READ)
            or has_permission(principal, Permission.DATA_READ_ALL)
        )
        chat = chat_capabilities_for_request(request, engine)
        if principal is not None and not has_permission(
            principal, Permission.DATA_READ_ALL
        ):
            backends = [
                item
                for item in chat.get("backends", [])
                if item.get("kind") != "external"
            ]
            allowed_ids = [str(item.get("id") or "") for item in backends]
            default_backend = str(chat.get("default_backend") or "")
            if default_backend not in allowed_ids:
                default_backend = (
                    "builtin"
                    if "builtin" in allowed_ids
                    else (allowed_ids[0] if allowed_ids else "")
                )
            chat = {
                **chat,
                "backends": backends,
                "default_backend": default_backend,
            }
        literature_online = literature_online_available(home=engine.home)
        return {
            "api_version": API_VERSION,
            "bacmap_version": pkg_version("bacmap"),
            "agent_embeds": embeds_payload(embeds) if embeds_visible else [],
            "chat": chat,
            "literature_online": literature_online,
            # 与 application/plans.py 的 PlannableTask 全集一致（MCP
            # bacmap_capabilities 同源）——此前写死两类会让外部编排方低估能力面。
            "plannable_task_types": [
                "analyze",
                "reanalyze",
                "curate",
                "mine",
                "write",
                "research",
            ],
            "features": [
                "plans",
                "tasks",
                "tasks.submit",
                "tasks.approve",
                "events.poll",
                "events.sse",
                "samples.cursor",
                "overview",
                "stats",
                "search",
                "records",
                *(["chat"] if chat.get("enabled") else []),
                *(["literature.online"] if literature_online else []),
            ],
        }

    def _indexed_cursor_page(
        index: Any,
        *,
        cursor: str,
        limit: int,
        query: str,
        species: str,
        serotype: str,
        mlst_st: str,
        amr_gene: str,
        qc_status: str,
        owner_user_id: str | None,
    ) -> tuple[list[dict[str, Any]], int, str | None]:
        # Single owner-sync + indexed B-tree range scan (g.strain_id > cursor)
        # instead of looping offset=0/500/1000... and attaching genes to discarded rows.
        index.sync_owners_from_data_db()
        where, params = index._sample_filters(
            query=query,
            species=species,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
            qc_status=qc_status,
            owner_user_id=owner_user_id,
        )
        total_row = index._conn.execute(
            f"SELECT COUNT(*) FROM strain_genotype_index g{where}",  # noqa: S608 — fixed static clauses from _sample_filters
            params,
        ).fetchone()
        total = int(total_row[0]) if total_row else 0
        cursor_where = (
            f"{where} AND g.strain_id > ?" if where else " WHERE g.strain_id > ?"
        )
        rows = index._conn.execute(
            "SELECT g.* FROM strain_genotype_index g"  # noqa: S608 — fixed static clauses from _sample_filters
            f"{cursor_where} ORDER BY g.strain_id ASC LIMIT ?",
            (*params, cursor, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        page = [index._sample_dict(row) for row in rows[:limit]]
        index._attach_genes(page)
        next_cursor = str(page[-1]["sample_id"]) if page and has_more else None
        return page, total, next_cursor

    def _filter_unindexed_samples(
        rows: list[dict[str, Any]],
        *,
        norm_qc: str,
        q: str,
        species: str,
        serotype: str,
        mlst_st: str,
        amr_gene: str,
    ) -> list[dict[str, Any]]:
        if norm_qc:
            rows = [
                row
                for row in rows
                if (
                    norm_qc == "unchecked"
                    and (not row.get("qc_status") or row.get("qc_status") == "unchecked")
                )
                or row.get("qc_status") == norm_qc
            ]
        if species.strip():
            from bacmap.core.species_codes import UNK as _UNK
            from bacmap.core.species_codes import species_code

            sp_target = species.strip().lower()
            sp_code = species_code(species.strip())
            rows = [
                row
                for row in rows
                if str(row.get("verdict") or "").strip().lower() == sp_target
                or (
                    sp_code != _UNK
                    and species_code(str(row.get("verdict") or "")) == sp_code
                )
            ]
        if q.strip() or serotype.strip() or mlst_st.strip() or amr_gene.strip():
            from bacmap.interfaces.views import search_rows

            norm_st = mlst_st.strip().upper()
            if norm_st and not norm_st.startswith("ST"):
                norm_st = "ST" + norm_st
            rows = search_rows(
                rows,
                query=q,
                serotype=serotype,
                mlst_st=norm_st,
                amr_gene=amr_gene,
            )
        return rows

    def _unindexed_samples_response(
        *,
        owner: str | None,
        cursor: str | None,
        limit: int,
        lim: int,
        offset: int | None,
        sort: str,
        order: str,
        norm_qc: str,
        q: str,
        species: str,
        serotype: str,
        mlst_st: str,
        amr_gene: str,
    ) -> dict[str, Any]:
        from bacmap.interfaces.views import SAMPLE_SORT_FIELDS, sort_samples

        if sort in ("species", "analysis_date"):
            # 索引未回填时前端仍可能选中物种/时间列：退回样本 ID 排序。
            sort = "sample_id"
        if sort not in SAMPLE_SORT_FIELDS:
            raise HTTPException(400, f"unknown sort field: {sort}")
        descending = order == "desc"
        if owner is not None:
            return {
                "items": [],
                "next_cursor": None,
                "total": 0,
                "offset": _offset(offset or 0),
                "limit": lim,
                "indexed": False,
            }
        has_filters = bool(
            q.strip()
            or norm_qc
            or species.strip()
            or serotype.strip()
            or mlst_st.strip()
            or amr_gene.strip()
        )
        if sort == "sample_id" and not descending and offset is None and not has_filters:
            total = count_samples(engine.home)
            items, next_cursor = sample_page(engine.home, cursor, _limit(limit))
            return {
                "items": items,
                "next_cursor": next_cursor,
                "total": total,
                "limit": _limit(limit),
                "indexed": False,
            }
        rows = sort_samples(sample_rows_fn(engine), sort, descending)
        rows = _filter_unindexed_samples(
            rows,
            norm_qc=norm_qc,
            q=q,
            species=species,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
        )
        total = len(rows)
        if (
            cursor is not None
            and offset is None
            and sort == "sample_id"
            and not descending
        ):
            after_cursor = [r for r in rows if str(r.get("sample_id") or "") > cursor]
            page_items = after_cursor[:lim]
            next_cursor = (
                str(page_items[-1]["sample_id"])
                if page_items and len(after_cursor) > lim
                else None
            )
            return {
                "items": page_items,
                "next_cursor": next_cursor,
                "total": total,
                "offset": 0,
                "limit": lim,
                "indexed": False,
            }
        start = _offset(offset or 0)
        return {
            "items": rows[start : start + lim],
            "next_cursor": None,
            "total": total,
            "offset": start,
            "limit": lim,
            "indexed": False,
        }

    @router.get("/samples")
    def list_samples(
        request: Request,
        cursor: str | None = None,
        limit: int = 50,
        offset: int | None = None,
        sort: str = "sample_id",
        order: str = "asc",
        q: str = "",
        species: str = "",
        serotype: str = "",
        mlst_st: str = "",
        amr_gene: str = "",
        qc_status: str = "",
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        if order not in ("asc", "desc"):
            raise HTTPException(400, f"unknown order: {order}")
        norm_qc = qc_status.strip().lower()
        if qc_status and norm_qc not in {"green", "yellow", "red", "unchecked"}:
            raise HTTPException(400, f"unknown qc_status: {qc_status}")
        lim = _limit(limit, 500)
        # 有索引时走 SQL（10 万级仍毫秒级）；索引尚未回填的旧数据根回退文件扫描。
        from bacmap.store.strain_index import StrainGenotypeIndex

        gom_db = Path(engine.home) / "gom.sqlite"
        if gom_db.is_file():
            try:
                with StrainGenotypeIndex(gom_db) as index:
                    indexed = index.count_indexed()
                    if indexed:
                        if cursor is not None:
                            if sort not in index._SORT_FIELDS:
                                raise ValueError(f"unknown sort field: {sort}")
                            items, total, next_cursor = _indexed_cursor_page(
                                index,
                                cursor=cursor,
                                limit=lim,
                                query=q,
                                species=species,
                                serotype=serotype,
                                mlst_st=mlst_st,
                                amr_gene=amr_gene,
                                qc_status=qc_status,
                                owner_user_id=owner,
                            )
                            return {
                                "items": items,
                                "next_cursor": next_cursor,
                                "total": total,
                                "offset": 0,
                                "limit": lim,
                                "indexed": True,
                            }
                        off = _offset(offset or 0)
                        items, total = index.sample_page(
                            query=q,
                            species=species,
                            serotype=serotype,
                            mlst_st=mlst_st,
                            amr_gene=amr_gene,
                            qc_status=qc_status,
                            owner_user_id=owner,
                            offset=off,
                            limit=lim,
                            sort=sort,
                            order=order,
                        )
                        return {
                            "items": items,
                            "next_cursor": None,
                            "total": total,
                            "offset": off,
                            "limit": lim,
                            "indexed": True,
                        }
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        # ---- 旧数据根回退（无索引）：普通用户只看到 owner 过滤后的空集 ----
        return _unindexed_samples_response(
            owner=owner,
            cursor=cursor,
            limit=limit,
            lim=lim,
            offset=offset,
            sort=sort,
            order=order,
            norm_qc=norm_qc,
            q=q,
            species=species,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
        )

    @router.get("/species")
    def species_summary(request: Request) -> dict[str, Any]:
        """物种维度聚合（物种页）；普通用户只看自己的结果。"""
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        from bacmap.store.strain_index import StrainGenotypeIndex

        gom_db = Path(engine.home) / "gom.sqlite"
        if not gom_db.is_file():
            return {"items": [], "indexed": False}
        with StrainGenotypeIndex(gom_db) as index:
            return {
                "items": index.species_summary(owner_user_id=owner),
                "indexed": bool(index.count_indexed()),
            }

    @router.get("/samples/{sample_id}")
    def get_sample(request: Request, sample_id: str) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        from bacmap.interfaces.web.rbac import can_access_owner
        from bacmap.store.catalog import sample_owner

        # 先做轻量 owner 授权再解析 summary/报告；普通用户对他人/不存在样
        # 本统一 404，且不触发任何解析 I/O。
        owner = sample_owner(engine.home, sample_id) or None
        if principal_of(request) is not None and not can_access_owner(request, owner):
            raise NotFound(f"no such sample: {sample_id}")
        data = sample_detail_fn(engine.home, sample_id)
        if data is None:
            raise NotFound(f"no such sample: {sample_id}")
        if not can_access_owner(request, owner):
            raise NotFound(f"no such sample: {sample_id}")
        principal = principal_of(request)
        if principal is None or has_permission(principal, Permission.DATA_READ_ALL):
            data["gvixb"] = _gvixb_sample_links(engine, sample_id)
        else:
            data["gvixb"] = []
        return data

    @router.get("/overview")
    def overview(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.SYSTEM_READ)
        return overview_data(engine)

    @router.get("/stats")
    def stats(request: Request) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ_ALL)
        return gather_stats(engine.home)

    @router.get("/search")
    def search(
        request: Request,
        q: str = "",
        serotype: str = "",
        mlst_st: str = "",
        amr_gene: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        require_permission(request, Permission.DATA_READ)
        owner = scoped_owner(request)
        from bacmap.store.strain_index import StrainGenotypeIndex

        off = _offset(offset)
        gom_db = Path(engine.home) / "gom.sqlite"
        if gom_db.is_file():
            with StrainGenotypeIndex(gom_db) as index:
                if index.count_indexed():
                    items, total = index.sample_page(
                        query=q,
                        serotype=serotype,
                        mlst_st=mlst_st,
                        amr_gene=amr_gene,
                        owner_user_id=owner,
                        offset=off,
                        limit=_limit(limit, 500),
                    )
                    return {
                        "items": items,
                        "total": total,
                        "offset": off,
                        "limit": _limit(limit, 500),
                    }
        if owner is not None:
            return {
                "items": [],
                "total": 0,
                "offset": off,
                "limit": _limit(limit, 500),
            }
        items, total = search_page(
            sample_rows_fn(engine),
            query=q,
            serotype=serotype,
            mlst_st=mlst_st,
            amr_gene=amr_gene,
            offset=off,
            limit=_limit(limit, 500),
        )
        return {
            "items": items,
            "total": total,
            "offset": off,
            "limit": _limit(limit, 500),
        }
