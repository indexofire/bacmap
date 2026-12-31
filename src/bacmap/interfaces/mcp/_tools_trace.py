"""Cross-lab trace bundle and read-only SKA2 SNV surveillance MCP tool registrations."""

import contextlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from bacmap.interfaces.mcp._server_security import _scrub_mcp_host_paths
from bacmap.interfaces.mcp.profiles import ProfileSpec
from bacmap.tools.spec import DataClass

_SQLITE_MAX_INT64 = (1 << 63) - 1


def _register_trace_tools(
    server: MCPServer,
    home: Path | None,
    profile: ProfileSpec,
) -> None:
    """只读/计算溯源工具：查询已导出的 cgMLST/SKF 交换包、临时比对与本地 SNV 预警/邻近株。

    严格遵守 ADR-16（D2 级别，默认 cloud D1 Profile 不暴露；绝不提供任意宿主路径写盘）。
    """
    if not profile.allows(DataClass.D2):
        return

    def _effective_home() -> Path:
        if home is not None:
            return Path(home)
        from bacmap.config import BACMAP_HOME

        return Path(BACMAP_HOME)

    def _guard() -> str | None:
        if not profile.allows(DataClass.D2):
            return json.dumps(
                {
                    "error": f"trace tool exceeds profile data class "
                    f"{profile.max_data_class.name}"
                },
                ensure_ascii=False,
            )
        return None

    _register_trace_bundle_tools(server, _effective_home, _guard)
    _register_trace_snv_tools(server, _effective_home, _guard, profile)


def _register_trace_bundle_tools(
    server: MCPServer,
    effective_home: Any,
    guard: Any,
) -> None:
    @server.tool(
        name="bacmap_trace_list_exports",
        description=(
            "List desensitized cross-lab traceability bundles (.bacmap-trace.zip containing "
            "cgMLST allele profiles and/or SKA2 .skf sketches) exported under exports/trace/. "
            "Read-only, D2."
        ),
    )
    def trace_list_exports(limit: int = 50) -> str:
        denied = guard()
        if denied is not None:
            return denied
        from bacmap.workflow.trace_exchange import list_exported_bundles

        items = list_exported_bundles(
            effective_home(), limit=max(1, min(int(limit), 500))
        )
        return json.dumps({"items": items, "total": len(items)}, ensure_ascii=False)

    @server.tool(
        name="bacmap_trace_inspect_export",
        description=(
            "Verify SHA256 integrity and inspect one exported traceability bundle by bundle_id "
            "or filename inside exports/trace/, returning cgMLST profile summary (and optional "
            "allele calls) plus SKA2 .skf metadata. Read-only, D2."
        ),
    )
    def trace_inspect_export(
        bundle_id: str,
        include_alleles: bool = False,
        max_alleles: int = 200,
    ) -> str:
        denied = guard()
        if denied is not None:
            return denied
        from bacmap.workflow.trace_exchange import inspect_exported_bundle

        try:
            info = inspect_exported_bundle(
                effective_home(),
                bundle_id,
                include_alleles=bool(include_alleles),
                max_alleles=max(1, min(int(max_alleles), 5000)),
            )
        except (FileNotFoundError, ValueError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(info, ensure_ascii=False)

    @server.tool(
        name="bacmap_trace_compare_export",
        description=(
            "Run an ephemeral read-only dual-modality comparison (cgMLST + SKA2 .skf) of an "
            "exported/staged trace bundle inside exports/trace/ against this lab's local DB "
            "without modifying local records. Supports ST/cgMLST candidate prefiltering "
            "(prefilter='auto'|'cgmlst'|'st'|'none'). Compute-only, D2."
        ),
    )
    def trace_compare_export(
        bundle_id: str,
        max_cgmlst_dist: int = 50,
        max_snps: int = 50,
        top_n: int = 20,
        prefilter: str = "auto",
        prefilter_cgmlst_max: int = 100,
    ) -> str:
        denied = guard()
        if denied is not None:
            return denied
        from bacmap.workflow.trace_exchange import (
            PrefilterMode,
            compare_trace_bundle,
            resolve_exported_bundle,
        )

        pf_map: dict[str, PrefilterMode] = {
            "auto": "auto",
            "cgmlst": "cgmlst",
            "st": "st",
            "none": "none",
        }
        pf_typed = pf_map.get(str(prefilter or "auto").strip().lower())
        if pf_typed is None:
            return json.dumps(
                {
                    "error": f"invalid prefilter: {prefilter!r}; "
                    "expected auto|cgmlst|st|none"
                },
                ensure_ascii=False,
            )
        try:
            bpath = resolve_exported_bundle(effective_home(), bundle_id)
            res = compare_trace_bundle(
                effective_home(),
                bpath,
                max_cgmlst_dist=max(0, int(max_cgmlst_dist)),
                max_snps=max(0, int(max_snps)),
                top_n=max(1, min(int(top_n), 200)),
                prefilter=pf_typed,
                prefilter_cgmlst_max=max(0, int(prefilter_cgmlst_max)),
            )
        except (FileNotFoundError, ValueError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return json.dumps(res, ensure_ascii=False)


def _open_snv_ro(db: Path) -> sqlite3.Connection:
    from bacmap.store._sqlite import sqlite_ro_uri

    uri = sqlite_ro_uri(db)
    if not os.access(db.parent, os.W_OK) and not Path(f"{db}-wal").exists():
        uri = f"{uri}&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _snv_profile_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    raw_reasons = out.pop("gate_reasons_json", "[]")
    try:
        parsed = json.loads(str(raw_reasons or "[]"))
    except ValueError:
        parsed = []
    out["gate_reasons"] = parsed if isinstance(parsed, list) else []
    return out


def _list_snv_alerts_ro(
    db: Path,
    *,
    species_code: str | None = None,
    sample_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    args: list[Any] = []
    if species_code:
        clauses.append("species_code = ?")
        args.append(species_code.strip().upper())
    if sample_id:
        clauses.append("(sample_id = ? OR neighbor_id = ?)")
        args.extend([sample_id, sample_id])
    if status:
        clauses.append("status = ?")
        args.append(status.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    args.append(max(1, min(int(limit), 500)))
    try:
        with contextlib.closing(_open_snv_ro(db)) as conn:
            rows = conn.execute(
                f"SELECT * FROM snv_alerts {where} ORDER BY created_at DESC, snps ASC LIMIT ?",  # noqa: S608
                args,
            ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def _get_snv_profile_and_neighbors_ro(
    db: Path,
    sample_id: str,
    *,
    max_snps: int | None = None,
    limit: int = 50,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    if max_snps is not None and isinstance(max_snps, bool):
        raise ValueError("max_snps must be an integer, not bool")
    bounded = max(1, min(int(limit), 500))
    try:
        with contextlib.closing(_open_snv_ro(db)) as conn:
            row = conn.execute(
                "SELECT * FROM snv_profiles WHERE sample_id = ?", (sample_id,)
            ).fetchone()
            if row is None:
                return None, []
            prof = _snv_profile_dict(row)
            if prof.get("gate_status") != "ok" or not prof.get("profile_key"):
                return prof, []
            snp_clause = ""
            snp_bound: int | None = None
            if max_snps is not None:
                capped_snps = int(max_snps)
                if capped_snps < 0:
                    return prof, []
                snp_clause = "AND d.snps <= ?"
                snp_bound = min(capped_snps, _SQLITE_MAX_INT64)
            species_code = prof["species_code"]
            profile_key = prof["profile_key"]
            branch_a: list[Any] = [species_code, profile_key, sample_id]
            branch_b: list[Any] = [species_code, profile_key, sample_id]
            if snp_bound is not None:
                branch_a.append(snp_bound)
                branch_b.append(snp_bound)
            rows = conn.execute(
                f"""
                WITH candidate_edges AS (
                    SELECT
                        d.species_code,
                        d.profile_key,
                        d.sample_b AS neighbor_id,
                        d.snps,
                        d.mismatches,
                        d.shared_fraction,
                        d.computed_at
                    FROM snv_distances d
                    WHERE d.species_code = ?
                      AND d.profile_key = ?
                      AND d.sample_a = ?
                      {snp_clause}
                    UNION ALL
                    SELECT
                        d.species_code,
                        d.profile_key,
                        d.sample_a AS neighbor_id,
                        d.snps,
                        d.mismatches,
                        d.shared_fraction,
                        d.computed_at
                    FROM snv_distances d
                    WHERE d.species_code = ?
                      AND d.profile_key = ?
                      AND d.sample_b = ?
                      AND d.sample_a != d.sample_b
                      {snp_clause}
                )
                SELECT
                    e.neighbor_id,
                    e.snps,
                    e.mismatches,
                    e.shared_fraction,
                    e.computed_at,
                    p.species_code,
                    p.species_name,
                    p.mlst_st,
                    p.snp_address,
                    p.checkm2_completeness,
                    p.checkm2_contamination
                FROM candidate_edges e
                INNER JOIN snv_profiles p
                  ON p.sample_id = e.neighbor_id
                 AND p.gate_status = 'ok'
                 AND p.species_code = e.species_code
                 AND p.profile_key = e.profile_key
                ORDER BY e.snps ASC, e.neighbor_id ASC
                LIMIT ?
                """,  # noqa: S608
                (*branch_a, *branch_b, bounded),
            ).fetchall()
    except sqlite3.Error:
        return None, []
    return prof, [dict(r) for r in rows]


def _register_trace_snv_tools(
    server: MCPServer,
    effective_home: Any,
    guard: Any,
    profile: ProfileSpec,
) -> None:
    @server.tool(
        name="bacmap_trace_snv_alerts",
        description=(
            "Query local CheckM2+gside-gated SKA2 close-SNV surveillance alerts from snv.sqlite. "
            "Read-only, D2."
        ),
    )
    def trace_snv_alerts(
        species_code: str = "",
        sample_id: str = "",
        status: str = "",
        limit: int = 50,
    ) -> str:
        denied = guard()
        if denied is not None:
            return denied

        db = effective_home() / "data" / "snv.sqlite"
        if not db.is_file():
            return json.dumps({"items": [], "total": 0}, ensure_ascii=False)
        items = _list_snv_alerts_ro(
            db,
            species_code=species_code.strip() or None,
            sample_id=sample_id.strip() or None,
            status=status.strip() or None,
            limit=max(1, min(int(limit), 500)),
        )
        return json.dumps({"items": items, "total": len(items)}, ensure_ascii=False)

    @server.tool(
        name="bacmap_trace_snv_neighbors",
        description=(
            "Query one local sample's SKA2 SNV profile (CheckM2/gside gate status, 7-tier SNP "
            "Address) and nearest same-species/same-profile neighbors. Read-only, D2."
        ),
    )
    def trace_snv_neighbors(
        sample_id: str,
        max_snps: int | None = None,
        limit: int = 50,
    ) -> str:
        denied = guard()
        if denied is not None:
            return denied

        db = effective_home() / "data" / "snv.sqlite"
        not_found = json.dumps(
            {"error": f"no SNV profile for sample: {sample_id}"}, ensure_ascii=False
        )
        if not db.is_file():
            return not_found
        try:
            prof, nbs = _get_snv_profile_and_neighbors_ro(
                db,
                sample_id,
                max_snps=max_snps,
                limit=max(1, min(int(limit), 500)),
            )
        except ValueError as exc:
            return json.dumps(
                {"code": "validation_error", "error": str(exc)}, ensure_ascii=False
            )
        if prof is None:
            return not_found
        sanitized_prof = dict(prof)
        sanitized_prof.pop("owner_user_id", None)
        if not profile.allows(DataClass.D3):
            sanitized_prof.pop("skf_path", None)
            raw_reasons = sanitized_prof.get("gate_reasons")
            if isinstance(raw_reasons, list):
                home_dir = effective_home()
                sanitized_prof["gate_reasons"] = [
                    _scrub_mcp_host_paths(str(reason), home_dir)
                    for reason in raw_reasons
                ]
        return json.dumps(
            {"profile": sanitized_prof, "neighbors": nbs}, ensure_ascii=False
        )
