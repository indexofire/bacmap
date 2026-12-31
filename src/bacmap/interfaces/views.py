"""接口层共享的只读视图数据（Web / CLI / TUI 复用，避免逻辑三处重复）。

所有函数都从注入的 ``DbosTaskEngine``（其 ``home``）解析路径，随 ``--home`` 正确，
不读模块级常量（ADR-03）。
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import sqlite3 as _sqlite3
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import Any

from bacmap.agent.llm.endpoints import load_llm_config
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine


def overview_data(engine: DbosTaskEngine) -> dict[str, Any]:
    """系统概览只读数据——端点/路由/数据策略/版本/路径/沙箱/任务分布，零密钥。"""
    home = Path(engine.home)
    from bacmap.config import config_path

    cfg = load_llm_config(config_path(home))
    endpoints = [
        {
            "name": e.name,
            "location": e.location,
            "base_url": e.base_url,
            "model": e.model,
            "enabled": e.enabled,
        }
        for e in cfg.endpoints.values()
    ]
    versions: dict[str, str] = {}
    for pkg in ("bacmap", "gside", "gspec", "gmlst"):
        try:
            versions[pkg] = pkg_version(pkg)
        except PackageNotFoundError:
            versions[pkg] = "未安装"
    if shutil.which("apptainer"):
        sandbox = "Apptainer"
    elif shutil.which("podman"):
        sandbox = "Podman"
    else:
        sandbox = "无可用后端（mine 任务将失败）"
    if os.environ.get("BACMAP_ALLOW_UNSANDBOXED") == "1":
        sandbox += " · 直通通道已开启"
    try:
        counts = engine.count_states()
    except Exception:
        counts = {}
    return {
        "endpoints": endpoints,
        "routing": cfg.routing,
        "cloud_max_data_class": cfg.policy.cloud_max_data_class.name,
        "ai_max_data_class": cfg.policy.ai_max_data_class.name,
        "versions": versions,
        "paths": {
            "BACMAP_HOME": str(home),
            "data/": str(home / "data"),
            "results/": str(home / "results"),
            "workflows/": str(home / "workflows"),
            "tool_selection": str(home / "config" / "tool_selection.yaml"),
        },
        "sandbox": sandbox,
        "task_counts": dict(counts),
    }


def sample_digest(summary: dict[str, Any]) -> dict[str, Any]:
    """summary JSON → 展示行（物种/MLST/血清型/基因计数，口径对齐 bio_get_result）。"""
    from bacmap.core.analysis.assembly_qc import summary_metrics
    from bacmap.core.utils import parse_mlst

    raw_steps = summary.get("steps")
    steps = raw_steps if isinstance(raw_steps, dict) else {}
    sp = steps.get("species", {}) or {}
    # 真实 summary 存 steps.species.species（gside）；旧 fixtures 用 verdict。
    if isinstance(sp, dict):
        raw_verdict = sp.get("verdict")
        if isinstance(raw_verdict, dict):
            raw_verdict = raw_verdict.get("species")
        verdict = str(raw_verdict or sp.get("species") or "N/A")
    else:
        verdict = str(sp) if sp else "N/A"
    mlst_raw = steps.get("mlst", "")
    st = parse_mlst(mlst_raw)["st"] if mlst_raw else "N/A"
    sero = steps.get("serotype", {}) or {}
    if isinstance(sero, dict):
        serovar = str(sero.get("value") or sero.get("sistr") or "N/A")
    else:
        serovar = "N/A"
    amr = steps.get("amr", {}) or {}
    card = amr.get("abricate_card", []) if isinstance(amr, dict) else []
    vfdb = amr.get("abricate_vfdb", []) if isinstance(amr, dict) else []
    victors = amr.get("victors", []) if isinstance(amr, dict) else []
    amr_panels = amr.get("databases", {}) if isinstance(amr, dict) else {}
    plasmid_steps = steps.get("plasmid", {}) or {}
    plasmid = plasmid_steps.get("plasmidfinder", []) if isinstance(plasmid_steps, dict) else []
    dec = steps.get("dec", {}) if isinstance(steps.get("dec", {}), dict) else {}

    def _genes(hits: Any) -> list[str]:
        if not isinstance(hits, list):
            return []
        return sorted(
            {str(g.get("GENE", "")) for g in hits if isinstance(g, dict) and g.get("GENE")}
        )

    card_genes = _genes(card)
    vfdb_genes = _genes(vfdb)
    victors_genes = _genes(victors)
    virulence_genes = sorted(set(vfdb_genes) | set(victors_genes))
    amr_counts = {
        str(name): len(rows)
        for name, rows in (amr_panels.items() if isinstance(amr_panels, dict) else [])
        if isinstance(rows, list)
    }
    amr_genes = sorted(
        {
            str(hit.get("GENE", ""))
            for rows in (amr_panels.values() if isinstance(amr_panels, dict) else [])
            if isinstance(rows, list)
            for hit in rows
            if isinstance(hit, dict) and hit.get("GENE")
        }
    )
    # v1.10.41：列表展示基因组大小 / contigs / GC（与报告同一数据源）。
    metrics = summary_metrics(steps if isinstance(steps, dict) else {})
    from bacmap.core.analysis.genome_qc import (
        extract_genome_qc_from_summary,
        is_red_genome_summary,
    )
    from bacmap.core.analysis.species_modes import extract_species_diagnostics

    gqc = extract_genome_qc_from_summary(summary)
    qc_blocked = is_red_genome_summary(summary)
    qc_status = "red" if qc_blocked else (gqc.status if gqc is not None else None)
    sp_diag = extract_species_diagnostics(sp if isinstance(sp, dict) else None)
    return {
        "sample_id": summary.get("_sample_id", summary.get("sample", "")),
        "verdict": verdict,
        "species_mode": sp_diag.mode,
        "species_basis": sp_diag.basis,
        "species_supporting": sp_diag.supporting,
        "species_agreement": sp_diag.agreement,
        "species_scope": sp_diag.scope,
        "species_conflict_level": sp_diag.conflict_level,
        "species_conflict_summary": sp_diag.conflict_summary,
        "species_ambiguity_reason": sp_diag.ambiguity_reason,
        "species_dbs": sp_diag.species_dbs,
        "species_escalated": sp_diag.escalated,
        "species_attempts": sp_diag.attempts,
        "species_tier_results": [
            tr.model_dump(mode="json") for tr in sp_diag.tier_results
        ],
        **metrics,
        "qc_status": qc_status,
        "checkm2_completeness": gqc.completeness if gqc is not None else None,
        "checkm2_contamination": gqc.contamination if gqc is not None else None,
        "qc_reasons": list(gqc.reasons) if gqc is not None else [],
        "qc_blocked": qc_blocked,
        "st": st,
        "serovar": serovar,
        "n_card": len(card) if isinstance(card, list) else 0,
        "n_vfdb": len(vfdb) if isinstance(vfdb, list) else 0,
        "n_victors": len(victors) if isinstance(victors, list) else 0,
        "n_virulence": len(virulence_genes),
        "amr_counts": amr_counts,
        "amr_genes": amr_genes,
        "n_amr": sum(amr_counts.values()),
        "n_amr_panels": len(amr_counts),
        "n_plasmid": len(plasmid) if isinstance(plasmid, list) else 0,
        "ipaH": dec.get("ipaH", "N/A"),
        "pathotype": dec.get("pathotype", "N/A"),
        "prelim": bool(
            summary.get("_prelim") if "_prelim" in summary else summary.get("prelim", False)
        ),
        "card_genes": card_genes,
        "vfdb_genes": vfdb_genes,
        "victors_genes": victors_genes,
        "virulence_genes": virulence_genes,
        "plasmids": sorted(
            {str(p.get("GENE", "")) for p in plasmid if isinstance(p, dict) and p.get("GENE")}
        )
        if isinstance(plasmid, list)
        else [],
    }


def endpoint_status(engine: Any) -> str:
    """一行 LLM 端点状态（名称/位置/模型 + 连通性），供 TUI/CLI 显示。

    连通性用 ``GET <base_url>/models`` 轻量探测（3s 超时），失败按未连接报告；
    无端点时明确说明"确定性路径仍可用"（C3）。
    """
    import httpx

    from bacmap.agent.llm.endpoints import load_llm_config
    from bacmap.config import config_path

    try:
        cfg = load_llm_config(config_path(Path(engine.home)))
    except Exception as exc:  # 配置损坏/非法不应让 doctor/TUI 崩溃
        return f"LLM 配置不可读（{type(exc).__name__}）：{config_path(Path(engine.home))}"
    endpoint = cfg.resolve("intent_classifier")
    if endpoint is None:
        enabled = [e for e in cfg.endpoints.values() if e.enabled]
        endpoint = enabled[0] if enabled else None
    if endpoint is None:
        return "无可用 LLM 端点（确定性路径仍可用）"
    try:
        resp = httpx.get(endpoint.base_url.rstrip("/") + "/models", timeout=3.0)
        conn = "已连接" if resp.status_code < 500 else f"异常 HTTP {resp.status_code}"
    except Exception as exc:  # 连接失败/超时：如实报告
        conn = f"未连接（{type(exc).__name__}）"
    return f"{endpoint.name} [{endpoint.location}] {endpoint.model} · {conn}"


def list_runs(
    home: Path | str,
    limit: int = 50,
    offset: int = 0,
    *,
    sort: str = "started_at",
    order: str = "desc",
) -> list[dict[str, Any]]:
    """运行记录列表（ADR-18 证据链的只读入口）。

    v1.10.73：附带所属任务的 ``task_state`` 与 ``usable``。运行记录本身是
    证据账本，失败/取消的运行也会保留供审计与重分析；但研究关联默认只能
    选择已完成且满足结果可用性的 run（前端过滤，API 仍如实返回全部记录）。
    """
    from bacmap.store import runs as runs_store

    db = Path(home) / "runs.sqlite"
    if not db.is_file():
        return []
    rows = runs_store.list_runs(db, limit, offset=offset, sort=sort, order=order)
    task_states = _task_states(home, [str(row.get("task_id", "")) for row in rows])
    for row in rows:
        state = task_states.get(str(row.get("task_id", "")), "")
        row["task_state"] = state or "unknown"
        row["usable"] = (state == "succeeded" and bool(row.get("finished_at"))) or (
            not state and bool(row.get("finished_at"))
        )
    return rows


def _task_states(home: Path | str, task_ids: list[str]) -> dict[str, str]:
    """批量读取 tasks.sqlite 的任务状态（缺失/旧库时返回空映射）。"""
    ids = sorted({task_id for task_id in task_ids if task_id})
    db = Path(home) / "tasks.sqlite"
    if not ids or not db.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        with contextlib.closing(_open_sqlite_ro(db)) as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT task_id, state FROM tasks WHERE task_id IN ({placeholders})",  # noqa: S608
                    chunk,
                ).fetchall()
                for row in rows:
                    out[str(row[0])] = str(row[1])
    except _sqlite3.Error:
        return {}
    return out


def count_runs(home: Path | str) -> int:
    from bacmap.store import runs as runs_store

    db = Path(home) / "runs.sqlite"
    if not db.is_file():
        return 0
    return runs_store.count_runs(db)


def run_detail(home: Path | str, run_id: str) -> dict[str, Any] | None:
    """单条运行记录全文（含参数、工具/数据库版本、输入哈希、种子）。"""
    from bacmap.store import runs as runs_store

    db = Path(home) / "runs.sqlite"
    if not db.is_file():
        return None
    run = runs_store.read_run(run_id, db)
    return run.model_dump(mode="json") if run is not None else None


def compare_run_records(home: Path | str, run_a: str, run_b: str) -> dict[str, Any] | None:
    """两次运行的来源逐字段比较（ADR-18）；任一不存在返回 None。"""
    from bacmap.store import runs as runs_store

    db = Path(home) / "runs.sqlite"
    if not db.is_file():
        return None
    a = runs_store.read_run(run_a, db)
    b = runs_store.read_run(run_b, db)
    if a is None or b is None:
        return None
    return runs_store.compare_runs(a, b)


# GOM 列表排序白名单（字段名 → 展示键；仅用于内存排序）。
GOM_SORT_FIELDS = {
    "object_id": "object_id",
    "object_type": "object_type",
    "version": "version",
    "organism": "organism",
    "strain_id": "strain_id",
    "created_at": "created_at",
    "created_by": "created_by",
}


def list_gom_objects(
    home: Path | str,
    object_type: str | None = None,
    limit: int = 100,
    offset: int = 0,
    *,
    sort: str = "created_at",
    order: str = "desc",
) -> list[dict[str, Any]]:
    """GOM 最新版本对象（只读摘要：类型/版本/菌株/时间 + 载荷键名）。"""
    from bacmap.store.genome_object_service import ObjectType

    db = Path(home) / "gom.sqlite"
    if not db.is_file():
        return []
    type_value: str | None = None
    if object_type:
        try:
            type_value = ObjectType(object_type).value
        except ValueError:
            return []

    sql_col_map = {
        "object_id": "g.object_id",
        "object_type": "g.object_type",
        "version": "g.version",
        "organism": "g.organism",
        "strain_id": "g.strain_id",
        "created_at": "g.created_at",
        "created_by": "g.created_by",
    }
    col = sql_col_map.get(sort, "g.created_at")
    direction = "ASC" if str(order).lower() == "asc" else "DESC"
    null_expr = (
        f"({col} IS NULL)"
        if sort == "version"
        else f"({col} IS NULL OR {col} = '')"
    )
    where_clause = "WHERE g.object_type = ?" if type_value is not None else ""
    params: list[Any] = [type_value] if type_value is not None else []
    page_limit = max(1, min(int(limit), 500))
    page_offset = max(0, int(offset))
    params.extend([page_limit, page_offset])

    sql = (
        "SELECT g.object_id, g.object_type, g.version, g.organism, g.strain_id,"  # noqa: S608
        " g.created_at, g.created_by, g.payload_json"
        " FROM genome_objects g"
        " JOIN (SELECT object_id, MAX(version) AS max_ver FROM genome_objects"
        " GROUP BY object_id) m"
        " ON g.object_id = m.object_id AND g.version = m.max_ver "
        f"{where_clause} "
        f"ORDER BY {null_expr} ASC, {col} {direction}, g.object_id ASC "
        "LIMIT ? OFFSET ?"
    )
    try:
        with contextlib.closing(_open_sqlite_ro(db)) as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
    except _sqlite3.Error:
        return []

    out: list[dict[str, Any]] = []
    for (
        oid,
        otype,
        version,
        organism,
        strain_id,
        created_at,
        created_by,
        payload_json,
    ) in rows:
        try:
            payload = json.loads(payload_json) if payload_json else {}
        except ValueError:
            payload = {}
        payload_keys = (
            sorted(str(k) for k in payload if not str(k).startswith("__gom_"))
            if isinstance(payload, dict)
            else []
        )
        out.append(
            {
                "object_id": str(oid),
                "object_type": str(otype),
                "version": int(version),
                "organism": organism,
                "strain_id": strain_id,
                "created_at": str(created_at),
                "created_by": str(created_by),
                "payload_keys": payload_keys,
            }
        )
    return out


def _open_sqlite_ro(db: Path, *, timeout: float = 5.0) -> _sqlite3.Connection:
    from bacmap.store._sqlite import sqlite_ro_uri

    uri = sqlite_ro_uri(db)
    if not os.access(db.parent, os.W_OK) and not Path(f"{db}-wal").exists():
        uri = f"{uri}&immutable=1"
    return _sqlite3.connect(uri, uri=True, timeout=timeout)


def count_gom_objects(home: Path | str, object_type: str | None = None) -> int:
    """GOM 最新版本对象总数（分页 total，只读单查询）。"""
    from bacmap.store.genome_object_service import ObjectType

    db = Path(home) / "gom.sqlite"
    if not db.is_file():
        return 0
    type_value: str | None = None
    if object_type:
        try:
            type_value = ObjectType(object_type).value
        except ValueError:
            return 0
    try:
        with contextlib.closing(_open_sqlite_ro(db)) as conn:
            if type_value is not None:
                row = conn.execute(
                    "SELECT COUNT(DISTINCT object_id) FROM genome_objects"
                    " WHERE object_type = ?",
                    (type_value,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(DISTINCT object_id) FROM genome_objects"
                ).fetchone()
    except _sqlite3.Error:
        return 0
    return int(row[0]) if row else 0


def gom_object(
    home: Path | str, object_id: str, version: int | None = None
) -> dict[str, Any] | None:
    """GOM 对象全文（指定版本或最新版本，纯只读查询兼容只读目录 WAL 库）。"""
    from bacmap.store.genome_object_service import GenomeObjectService

    db = Path(home) / "gom.sqlite"
    if not db.is_file():
        return None
    try:
        with contextlib.closing(_open_sqlite_ro(db)) as conn:
            conn.row_factory = _sqlite3.Row
            if version is None:
                row = conn.execute(
                    "SELECT * FROM genome_objects WHERE object_id = ?"
                    " ORDER BY version DESC LIMIT 1",
                    (object_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM genome_objects WHERE object_id = ? AND version = ?",
                    (object_id, version),
                ).fetchone()
            if row is None:
                return None
            go = GenomeObjectService._row_to_go(row)
    except (_sqlite3.Error, KeyError, TypeError, ValueError):
        return None
    return {
        "object_id": go.object_id,
        "object_type": str(getattr(go.object_type, "value", go.object_type)),
        "version": go.version,
        "schema_version": go.schema_version,
        "created_at": go.created_at.isoformat(),
        "created_by": go.created_by,
        "organism": go.organism,
        "strain_id": go.strain_id,
        "pipeline_version": go.pipeline_version,
        "payload_keys": sorted(str(k) for k in go.payload),
        "payload": go.payload,
    }


def _confined_file(root: Path, candidate: Path) -> Path | None:
    """Return ``candidate`` iff its resolved target is a regular file inside ``root``."""
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return None
    return candidate


def _read_summary(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["_sample_id"] = path.parent.parent.name
    return data


def load_summaries(engine: DbosTaskEngine) -> list[dict[str, Any]]:
    """已完成样本的 summary 扫描（基于 engine.home）。

    v1.10.24 流式兼容：最终 summary 缺失时回退 prelim——正在分析的样本
    （快步骤已完成、注释进行中）在列表中立即可见，digest.prelim=True
    供前端标注"初步"。两个同名 summary 并存时以最终版为准。
    """
    results = Path(engine.home) / "results"
    out: list[dict[str, Any]] = []
    for _sid, final_path, prelim_path in _summary_candidates(results):
        data = _read_summary(final_path) if final_path is not None else None
        if data is None and prelim_path is not None:
            data = _read_summary(prelim_path)
            if data is not None:
                data.setdefault("_prelim", True)
        if data is not None:
            out.append(data)
    return out


def _summary_candidates(results: Path) -> list[tuple[str, Path | None, Path | None]]:
    """样本目录 → (sample, final summary, prelim summary)，按 sample 排序。

    单次 scandir 精确检查同名 summary（不 glob 扫描整个 report/ 子目录），
    并拒绝逃逸出 results/ 边界的符号链接；final 优先、prelim 仅作流式回退。
    """
    if not results.is_dir():
        return []
    try:
        results_root = results.resolve(strict=True)
    except OSError:
        return []
    found: list[tuple[str, Path | None, Path | None]] = []
    try:
        with os.scandir(results) as entries:
            for entry in entries:
                sid = entry.name
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                report_dir = Path(entry.path) / "report"
                final_p = _confined_file(results_root, report_dir / f"{sid}_summary.json")
                prelim_p = _confined_file(
                    results_root, report_dir / f"{sid}_summary.prelim.json"
                )
                if final_p is not None or prelim_p is not None:
                    found.append((sid, final_p, prelim_p))
    except OSError:
        return []
    found.sort(key=lambda item: item[0])
    return found


def sample_page(
    home: Path, cursor: str | None, limit: int
) -> tuple[list[dict[str, Any]], str | None]:
    """按样本 ID 排序的游标分页：只列目录项，仅解析本页 summary（v1.5.2）。

    v1.10.24 流式兼容：没有最终 summary 时回退 prelim（与 load_summaries 一致）。
    """
    if limit <= 0:
        return [], None
    results = Path(home) / "results"
    candidates = _summary_candidates(results)
    if cursor:
        candidates = [c for c in candidates if c[0] > cursor]
    page: list[dict[str, Any]] = []
    has_more = False
    for _sid, final_path, prelim_path in candidates:
        if len(page) == limit:
            has_more = True
            break
        data = _read_summary(final_path) if final_path is not None else None
        if data is None and prelim_path is not None:
            data = _read_summary(prelim_path)
            if data is not None:
                data.setdefault("_prelim", True)
        if data is not None:
            page.append(sample_digest(data))
    next_cursor = str(page[-1]["sample_id"]) if page and has_more else None
    return page, next_cursor


def count_samples(home: Path | str) -> int:
    """样本 summary 数量（分页 total；不解析内容，final/prelim 去重）。"""
    results = Path(home) / "results"
    return len(_summary_candidates(results))


SAMPLE_SORT_FIELDS = (
    "sample_id",
    "st",
    "serovar",
    "qc_status",
    "checkm2_completeness",
    "checkm2_contamination",
    "genome_size",
    "contigs",
    "gc_pct",
    "n_card",
    "n_vfdb",
    "n_plasmid",
)
_STRING_SORT_FIELDS = frozenset({"sample_id", "st", "serovar", "qc_status"})


def _numeric_sort_value(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    text = str(value).strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def _is_missing_sort_value(sort: str, value: Any) -> bool:
    if value is None:
        return True
    if sort in _STRING_SORT_FIELDS:
        text = str(value).strip()
        return not text or text.upper() == "N/A"
    return _numeric_sort_value(value) is None


def sort_samples(
    rows: list[dict[str, Any]], sort: str = "sample_id", descending: bool = False
) -> list[dict[str, Any]]:
    """按列表字段排序；缺失值恒排最后（升/降序都不把空值顶到前面）。"""
    if sort not in SAMPLE_SORT_FIELDS:
        raise ValueError(f"unknown sort field {sort!r}; allowed: {', '.join(SAMPLE_SORT_FIELDS)}")
    present = [row for row in rows if not _is_missing_sort_value(sort, row.get(sort))]
    missing = [row for row in rows if _is_missing_sort_value(sort, row.get(sort))]
    present.sort(key=lambda row: str(row.get("sample_id") or ""))
    missing.sort(key=lambda row: str(row.get("sample_id") or ""))
    if sort == "qc_status":
        from bacmap.core.analysis.genome_qc import QC_STATUS_ORDER

        present.sort(
            key=lambda row: QC_STATUS_ORDER.get(str(row[sort]).strip().lower(), 99),
            reverse=descending,
        )
    elif sort in _STRING_SORT_FIELDS:
        present.sort(key=lambda row: str(row[sort]), reverse=descending)
    else:
        def _num_key(row: dict[str, Any]) -> float:
            parsed = _numeric_sort_value(row[sort])
            return parsed if parsed is not None else 0.0

        present.sort(key=_num_key, reverse=descending)
    return present + missing


def sample_rows(engine: DbosTaskEngine) -> list[dict[str, Any]]:
    """所有已完成样本的展示行。"""
    return [sample_digest(s) for s in load_summaries(engine)]


def sample_detail(home: Path | str, sample_id: str) -> dict[str, Any] | None:
    """单样本详情：digest + 完整 steps + 报告就绪标记（路径穿越安全）。

    v1.10.23 流式：最终 summary 缺失时回退 prelim（注释前的首屏结果），
    digest.prelim=True 供前端提示"注释完成后升级为完整报告"。
    """
    if not sample_id or sample_id in {".", ".."}:
        return None
    if "/" in sample_id or "\\" in sample_id or "\x00" in sample_id:
        return None
    results_dir = (Path(home) / "results").resolve()
    base = Path(home) / "results" / sample_id
    try:
        resolved_base = base.resolve()
    except OSError:
        return None
    if not resolved_base.is_relative_to(results_dir):
        return None
    summary_file = _confined_file(results_dir, base / "report" / f"{sample_id}_summary.json")
    prelim = False
    data = _read_summary(summary_file) if summary_file is not None else None
    if data is None:
        prelim_file = _confined_file(
            results_dir, base / "report" / f"{sample_id}_summary.prelim.json"
        )
        data = _read_summary(prelim_file) if prelim_file is not None else None
        prelim = data is not None
    if data is None:
        return None
    steps = data.get("steps", {})
    if isinstance(steps, dict):
        # 旧运行（v1.10.28 前）没有逐 contig 统计，或 v1.10.29 前 GC 被误乘
        # 100：在计算 digest 前只读回退到 assembly TSV/FASTA，保证概览与摘要一致。
        from bacmap.core.analysis.assembly_qc import (
            is_usable as assembly_stats_usable,
        )
        from bacmap.core.analysis.assembly_qc import (
            load as load_assembly_qc,
        )

        if not assembly_stats_usable(steps.get("assembly_contig_stats")):
            contig_stats = load_assembly_qc(base)
            if contig_stats:
                steps["assembly_contig_stats"] = contig_stats
    digest = sample_digest(data)
    digest["prelim"] = prelim
    digest["has_report"] = (
        _confined_file(results_dir, base / "report" / f"{sample_id}_report.html") is not None
    )
    digest["has_prelim_report"] = (
        _confined_file(results_dir, base / "report" / f"{sample_id}_report.prelim.html")
        is not None
    )
    return {
        "digest": digest,
        "steps": steps,
        "summary": data,
    }


def report_path(engine: DbosTaskEngine, sample_id: str) -> Path:
    return Path(engine.home) / "results" / sample_id / "report" / f"{sample_id}_report.html"


def search_rows(
    rows: list[dict[str, Any]],
    query: str = "",
    serotype: str = "",
    mlst_st: str = "",
    amr_gene: str = "",
) -> list[dict[str, Any]]:
    """对样本展示行做关键词 + 结构化过滤（与 Web /search 同口径）。"""
    terms = [q.lower() for q in query.split() if q.strip()]
    ser_l = serotype.strip().lower()
    st_u = mlst_st.strip().upper()
    gene_l = amr_gene.strip().lower()
    hits: list[dict[str, Any]] = []
    for r in rows:
        hay = " ".join(
            [
                str(r.get("sample_id", "")),
                str(r.get("_sample_id", "")),
                str(r.get("strain_id", "")),
                str(r.get("organism", "")),
                str(r.get("verdict", "")),
                str(r.get("serovar", "")),
                str(r.get("st", "")),
                str(r.get("pathotype", "")),
                str(r.get("ipaH", "")),
                *r.get("card_genes", []),
                *r.get("amr_genes", []),
                *r.get("vfdb_genes", []),
                *r.get("victors_genes", []),
                *r.get("virulence_genes", []),
                *r.get("plasmids", []),
            ]
        ).lower()
        if terms and not all(t in hay for t in terms):
            continue
        if ser_l and ser_l not in str(r.get("serovar", "")).lower():
            continue
        if st_u and str(r.get("st", "")).upper() != st_u:
            continue
        if gene_l and gene_l not in _sample_gene_names(r):
            continue
        hits.append(r)
    return hits


def _sample_gene_names(row: dict[str, Any]) -> set[str]:
    """展示行里的全部基因名（CARD/通用 AMR 面板/VFDB/Victors），小写去重。"""
    return {
        str(g).lower()
        for key in (
            "card_genes",
            "amr_genes",
            "vfdb_genes",
            "victors_genes",
            "virulence_genes",
        )
        for g in (row.get(key) or [])
    }


# ---------------------------------------------------------------------------
# 身份模型（v1.10.27）：样本 → 菌株 → 测序数据（只读视图，Web/API 共用）
# ---------------------------------------------------------------------------


def _identity_db(home: Path | str) -> Path:
    return Path(home) / "data" / "bacmap.sqlite"


def _libraries_by_isolate(home: Path | str) -> dict[str, list[dict[str, str]]]:
    from bacmap.store.catalog import cached_libraries

    grouped: dict[str, list[dict[str, str]]] = {}
    for row in cached_libraries(Path(home)):
        aside = dict(row)
        # samples.tsv 的 sample 列 = library ID；API 用 library_id 明示语义。
        aside["library_id"] = aside.get("sample", "")
        isolate = str(aside.get("isolate") or "")
        if isolate:
            grouped.setdefault(isolate, []).append(aside)
    return grouped


# 列表排序白名单：物种/结果数/最近分析来自结果索引，只能在 enrich 之后排序，
# 因此样本/菌株列表取全量（上限 SORT_FETCH_CAP）→ enrich → 排序 → 切片。
SORT_FETCH_CAP = 20_000

SPECIMEN_SORT_FIELDS = {
    "specimen_id": "specimen_id",
    "species": "species",
    "n_isolates": "n_isolates",
    "n_results": "n_results",
    "last_analysis": "last_analysis",
    "origin": "origin",
    "note": "note",
    "sample_type": "sample_type",
}

ISOLATE_SORT_FIELDS = {
    "isolate_id": "isolate_id",
    "specimen_id": "specimen_id",
    "species": "species",
    "st": "sts",
    "serotype": "serotypes",
    "n_libraries": "n_libraries",
    "n_results": "n_results",
    "last_analysis": "last_analysis",
    "passage": "passage",
}


_SPECIMEN_ENRICH_SORTS = frozenset({"species", "n_results", "last_analysis", "sample_type"})
_ISOLATE_ENRICH_SORTS = frozenset({"species", "st", "serotype", "n_results", "last_analysis"})


def specimen_rows(
    home: Path | str,
    limit: int = 200,
    offset: int = 0,
    *,
    query: str = "",
    owner_user_id: str | None = None,
    sort: str = "specimen_id",
    order: str = "asc",
) -> list[dict[str, Any]]:
    """样本列表（菌株数 + 结果索引中的物种/最近分析）；库缺失返回 []。

    过滤/分页尽量下推 SQLite：默认 ``specimen_id ASC`` 只取当前页并 enrich 本页；
    按 enrich 字段排序时才拉取（上限 ``SORT_FETCH_CAP``）并 enrich 全量。
    """
    db = _identity_db(home)
    if not db.is_file():
        return []
    from bacmap.store.ordering import sort_dicts
    from bacmap.store.specimens import SpecimenService

    key = sort if sort in SPECIMEN_SORT_FIELDS else "specimen_id"
    descending = str(order).strip().lower() == "desc"
    order_norm = "desc" if descending else "asc"
    limit_n = max(1, limit)
    start = max(0, offset)
    with SpecimenService(db) as svc:
        if key == "specimen_id" and not descending:
            rows = svc.list(limit_n, start, query=query, owner_user_id=owner_user_id)
            _enrich_specimens(home, rows)
            return rows
        rows = svc.list(SORT_FETCH_CAP, 0, query=query, owner_user_id=owner_user_id)
    needs_enrich = key in _SPECIMEN_ENRICH_SORTS
    if needs_enrich:
        _enrich_specimens(home, rows)
    ordered = sort_dicts(
        rows, SPECIMEN_SORT_FIELDS, key, order_norm, tiebreak="specimen_id", default="specimen_id"
    )
    page = ordered[start : start + limit_n]
    if not needs_enrich:
        _enrich_specimens(home, page)
    return page


def _enrich_specimens(home: Path | str, rows: list[dict[str, Any]]) -> None:
    ids = [str(row.get("specimen_id")) for row in rows if row.get("specimen_id")]
    if not ids:
        return
    # 样本类型是 specimen_metadata 的自由字段（湿实验导入的“样本类型”也落在这里），
    # 只读连接，不在列表读路径上跑迁移。
    db = _identity_db(home)
    for row in rows:
        row.setdefault("sample_type", "")
    if db.is_file():
        try:
            found: dict[str, str] = {}
            with contextlib.closing(_open_sqlite_ro(db, timeout=2.0)) as con:
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    marks = ",".join("?" for _ in chunk)
                    for spec_id, data_raw in con.execute(
                        "SELECT specimen_id, data_json FROM specimen_metadata"  # noqa: S608
                        f" WHERE specimen_id IN ({marks})",
                        chunk,
                    ).fetchall():
                        found[str(spec_id)] = str(data_raw or "")
            for row in rows:
                raw = found.get(str(row.get("specimen_id")))
                try:
                    data = json.loads(raw) if raw else {}
                except ValueError:
                    data = {}
                if isinstance(data, dict):
                    row["sample_type"] = str(data.get("sample_type") or data.get("样本类型") or "")
        except _sqlite3.Error:
            pass
    gom_db = Path(home) / "gom.sqlite"
    if not gom_db.is_file():
        return
    try:
        from bacmap.store.strain_index import StrainGenotypeIndex

        with StrainGenotypeIndex(gom_db) as index:
            summary = index.specimen_summary(ids)
    except Exception:  # 索引缺失/旧库不应让样本列表失败
        return
    for row in rows:
        data = summary.get(str(row.get("specimen_id")), {})
        row["species"] = data.get("species", "")
        row["n_results"] = int(data.get("n_results", 0))
        row["last_analysis"] = data.get("last_analysis", "")


def _attach_library_counts(home: Path | str, rows: list[dict[str, Any]]) -> None:
    """给菌株行补测序数据数量（仅对传入行读取 catalog 映射）。"""
    if not rows:
        return
    libraries = _libraries_by_isolate(home)
    for row in rows:
        row["n_libraries"] = len(libraries.get(str(row.get("isolate_id")), []))


def _enriched_isolates(
    home: Path | str,
    *,
    query: str = "",
    owner_user_id: str | None = None,
    species: str = "",
) -> list[dict[str, Any]]:
    """全量菌株 + 测序数据数 + 结果索引 enrich，可选按物种过滤（物种来自 enrich）。"""
    db = _identity_db(home)
    if not db.is_file():
        return []
    from bacmap.store.isolates import IsolateService

    with IsolateService(db) as svc:
        rows = svc.list(limit=SORT_FETCH_CAP, offset=0, query=query, owner_user_id=owner_user_id)
    _attach_library_counts(home, rows)
    _enrich_isolates(home, rows)
    wanted = species.strip().lower()
    if wanted:
        rows = [row for row in rows if str(row.get("species", "")).lower() == wanted]
    return rows


def isolate_rows(
    home: Path | str,
    limit: int = 500,
    offset: int = 0,
    *,
    query: str = "",
    owner_user_id: str | None = None,
    species: str = "",
    sort: str = "isolate_id",
    order: str = "asc",
) -> list[dict[str, Any]]:
    """菌株列表（测序数据数量 + 结果索引中的物种/型别/最近分析）。

    默认 ``isolate_id ASC`` 且无物种过滤时只取当前页并 enrich 本页；其余组合按
    排序字段决定是否需要全量 enrich，避免 20k 全表 enrich 后再切片。
    """
    from bacmap.store.isolates import IsolateService
    from bacmap.store.ordering import sort_dicts

    db = _identity_db(home)
    if not db.is_file():
        return []
    key = sort if sort in ISOLATE_SORT_FIELDS else "isolate_id"
    descending = str(order).strip().lower() == "desc"
    order_norm = "desc" if descending else "asc"
    limit_n = max(1, limit)
    start = max(0, offset)
    wanted_species = species.strip().lower()
    with IsolateService(db) as svc:
        if key == "isolate_id" and not descending and not wanted_species:
            page = svc.list(limit_n, start, query=query, owner_user_id=owner_user_id)
            _attach_library_counts(home, page)
            _enrich_isolates(home, page)
            return page
        rows = svc.list(SORT_FETCH_CAP, 0, query=query, owner_user_id=owner_user_id)
    needs_enrich = bool(wanted_species) or key in _ISOLATE_ENRICH_SORTS
    if needs_enrich:
        _enrich_isolates(home, rows)
        if wanted_species:
            rows = [row for row in rows if str(row.get("species", "")).lower() == wanted_species]
        if key == "n_libraries":
            _attach_library_counts(home, rows)
        ordered = sort_dicts(
            rows, ISOLATE_SORT_FIELDS, key, order_norm, tiebreak="isolate_id", default="isolate_id"
        )
        page = ordered[start : start + limit_n]
        if key != "n_libraries":
            _attach_library_counts(home, page)
        return page
    if key == "n_libraries":
        _attach_library_counts(home, rows)
        ordered = sort_dicts(
            rows, ISOLATE_SORT_FIELDS, key, order_norm, tiebreak="isolate_id", default="isolate_id"
        )
        page = ordered[start : start + limit_n]
        _enrich_isolates(home, page)
        return page
    ordered = sort_dicts(
        rows, ISOLATE_SORT_FIELDS, key, order_norm, tiebreak="isolate_id", default="isolate_id"
    )
    page = ordered[start : start + limit_n]
    _attach_library_counts(home, page)
    _enrich_isolates(home, page)
    return page


def _enrich_isolates(home: Path | str, rows: list[dict[str, Any]]) -> None:
    ids = [str(row.get("isolate_id")) for row in rows if row.get("isolate_id")]
    if not ids:
        return
    gom_db = Path(home) / "gom.sqlite"
    if not gom_db.is_file():
        return
    try:
        from bacmap.store.strain_index import StrainGenotypeIndex

        with StrainGenotypeIndex(gom_db) as index:
            summary = index.isolate_summary(ids)
    except Exception:  # 索引缺失/旧库不应让菌株列表失败
        return
    for row in rows:
        data = summary.get(str(row.get("isolate_id")), {})
        row["species"] = data.get("species", "")
        row["sts"] = data.get("sts", [])
        row["serotypes"] = data.get("serotypes", [])
        row["n_results"] = int(data.get("n_results", 0))
        row["last_analysis"] = data.get("last_analysis", "")


def count_specimens(home: Path | str, *, query: str = "", owner_user_id: str | None = None) -> int:
    from bacmap.store.specimens import SpecimenService

    db = _identity_db(home)
    if not db.is_file():
        return 0
    with SpecimenService(db) as svc:
        return svc.count(query=query, owner_user_id=owner_user_id)


def count_isolates(
    home: Path | str,
    *,
    query: str = "",
    owner_user_id: str | None = None,
    species: str = "",
) -> int:
    from bacmap.store.isolates import IsolateService

    db = _identity_db(home)
    if not db.is_file():
        return 0
    wanted = species.strip().lower()
    if wanted:
        with IsolateService(db) as svc:
            rows = svc.list(
                limit=SORT_FETCH_CAP, offset=0, query=query, owner_user_id=owner_user_id
            )
        _enrich_isolates(home, rows)
        return sum(1 for row in rows if str(row.get("species", "")).lower() == wanted)
    with IsolateService(db) as svc:
        return svc.count(query=query, owner_user_id=owner_user_id)


def _library_metadata_batch(
    db: Path,
    library_ids: list[str],
    catalog_rows: list[dict[str, str]],
) -> dict[str, dict[str, Any]]:
    """批量只读查询 library_metadata，并用已加载的 samples.tsv 快照对齐陈旧链接。"""
    unique_ids = list(dict.fromkeys(lid for lid in library_ids if lid))
    if not unique_ids or not db.is_file():
        return {}

    links_by_id: dict[str, tuple[str, str]] = {}
    for row in catalog_rows:
        sample = str(row.get("sample") or "")
        if not sample:
            continue
        iso = str(row.get("isolate") or "")
        spec = str(row.get("specimen") or "")
        if not iso and not spec:
            iso = sample
        links_by_id[sample] = (spec, iso)

    out: dict[str, dict[str, Any]] = {}
    try:
        with contextlib.closing(_open_sqlite_ro(db, timeout=2.0)) as con:
            for start in range(0, len(unique_ids), 500):
                chunk = unique_ids[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                rows = con.execute(
                    "SELECT library_id, specimen_id, isolate_id, data_json"  # noqa: S608
                    f" FROM library_metadata WHERE library_id IN ({marks})",
                    chunk,
                ).fetchall()
                for lib_id_raw, spec_raw, iso_raw, data_raw in rows:
                    lib_id = str(lib_id_raw)
                    try:
                        parsed = json.loads(str(data_raw or "{}"))
                    except ValueError:
                        parsed = {}
                    specimen_id = str(spec_raw or "")
                    isolate_id = str(iso_raw or "")
                    if (specimen_id or isolate_id) and lib_id in links_by_id:
                        cur_spec, cur_iso = links_by_id[lib_id]
                        if specimen_id and specimen_id != cur_spec:
                            specimen_id = cur_spec
                        if isolate_id and isolate_id != cur_iso:
                            isolate_id = cur_iso
                    out[lib_id] = {
                        "library_id": lib_id,
                        "specimen_id": specimen_id,
                        "isolate_id": isolate_id,
                        "data": parsed if isinstance(parsed, dict) else {},
                    }
    except _sqlite3.Error:
        return {}
    return out


def specimen_detail(home: Path | str, specimen_id: str) -> dict[str, Any] | None:
    """样本详情：实体 + 其菌株（每株附测序数据行）；不存在返回 None。"""
    db = _identity_db(home)
    if not db.is_file():
        return None
    from bacmap.store.catalog import cached_libraries
    from bacmap.store.lab_results import LabResultService
    from bacmap.store.specimen_metadata import SpecimenMetadataService
    from bacmap.store.specimens import SpecimenService

    with SpecimenService(db) as svc:
        specimen = svc.get(specimen_id)
        if specimen is None:
            return None
        isolates = svc.isolates(specimen_id)
    all_libraries = cached_libraries(Path(home))
    by_isolate: dict[str, list[dict[str, str]]] = {}
    direct_libraries: list[dict[str, Any]] = []
    for row in all_libraries:
        aside = dict(row)
        aside["library_id"] = aside.get("sample", "")
        iso = str(aside.get("isolate") or "")
        if iso:
            by_isolate.setdefault(iso, []).append(aside)
        elif row.get("specimen") == specimen_id:
            direct_libraries.append(dict(row))
    for isolate in isolates:
        isolate["libraries"] = by_isolate.get(str(isolate.get("isolate_id")), [])
    lib_meta = _library_metadata_batch(
        db,
        [str(library.get("sample") or "") for library in direct_libraries],
        all_libraries,
    )
    for library in direct_libraries:
        lib_id = str(library.get("sample") or "")
        library["library_id"] = lib_id
        extra = lib_meta.get(lib_id)
        if extra is not None:
            library["metadata"] = extra["data"]
    _enrich_specimens(home, [specimen])
    _enrich_isolates(home, isolates)
    with SpecimenMetadataService(db) as specimen_meta:
        metadata = specimen_meta.get(specimen_id)
    with LabResultService(db) as lab_svc:
        lab_results = [row.to_dict() for row in lab_svc.get_by_subject("specimen", specimen_id)]
    return {
        "specimen": specimen,
        "isolates": isolates,
        "libraries": direct_libraries,
        "metadata": metadata,
        "lab_results": lab_results,
    }


def isolate_detail(home: Path | str, isolate_id: str) -> dict[str, Any] | None:
    """菌株详情：实体 + 所属样本 + 测序数据 + 湿实验元数据/化验结果。

    v1.10.27 语义：样本承载背景信息，菌株承载湿实验元数据（strain_metadata /
    lab_results 均以 isolate_id 为键），分析结果只在测序数据（library）上。
    """
    db = _identity_db(home)
    if not db.is_file():
        return None
    from bacmap.store.catalog import cached_libraries
    from bacmap.store.isolates import IsolateService
    from bacmap.store.lab_results import LabResultService
    from bacmap.store.specimens import SpecimenService
    from bacmap.store.strain_metadata import StrainMetadataService

    with IsolateService(db) as svc:
        isolate = svc.get(isolate_id)
    if isolate is None:
        return None
    specimen = None
    if isolate.get("specimen_id"):
        with SpecimenService(db) as specimens:
            specimen = specimens.get(str(isolate["specimen_id"]))
    metadata: dict[str, Any] | None = None
    lab_results: list[dict[str, Any]] = []
    try:
        with StrainMetadataService(db) as meta_svc:
            meta = meta_svc.get(isolate_id)
            metadata = meta.to_dict() if meta is not None else None
            if metadata is not None:
                extra = metadata.pop("extra", None)
                if isinstance(extra, dict):
                    for key, value in extra.items():
                        metadata.setdefault(str(key), value)
        with LabResultService(db) as lab_svc:
            lab_results = [r.to_dict() for r in lab_svc.get_by_strain(isolate_id)]
    except (OSError, ValueError):
        # 元数据/化验表可缺（旧数据根）：详情仍可用，只是没有湿实验段。
        metadata, lab_results = None, []
    all_libraries = cached_libraries(Path(home))
    libraries: list[dict[str, Any]] = []
    for row in all_libraries:
        if str(row.get("isolate") or "") == isolate_id:
            aside: dict[str, Any] = dict(row)
            aside["library_id"] = aside.get("sample", "")
            libraries.append(aside)
    lib_meta = _library_metadata_batch(
        db,
        [str(library.get("library_id") or "") for library in libraries],
        all_libraries,
    )
    for library in libraries:
        extra = lib_meta.get(str(library.get("library_id") or ""))
        if extra is not None:
            library["metadata"] = extra["data"]
            library["metadata_specimen_id"] = extra["specimen_id"]
            library["metadata_isolate_id"] = extra["isolate_id"]
    _enrich_isolates(home, [isolate])
    return {
        "isolate": isolate,
        "specimen": specimen,
        "libraries": libraries,
        "metadata": metadata,
        "lab_results": lab_results,
    }


def search_page(
    rows: list[dict[str, Any]],
    *,
    query: str = "",
    serotype: str = "",
    mlst_st: str = "",
    amr_gene: str = "",
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """search_rows + offset/limit/total（v1.10.31）。"""
    hits = search_rows(rows, query, serotype, mlst_st, amr_gene)
    start = max(0, offset)
    return hits[start : start + max(1, limit)], len(hits)


def identity_page(
    home: Path | str,
    query: str = "",
    *,
    specimen_offset: int = 0,
    specimen_limit: int = 50,
    isolate_offset: int = 0,
    isolate_limit: int = 50,
) -> dict[str, Any]:
    """统一检索的样本/菌株分页（v1.10.31）。

    过滤/分页/count 下推到 SpecimenService/IsolateService，不再每次取 5000 条
    后 Python 过滤（也避免 specimen_total 被旧 2000 上限截断）。
    """
    q = query.strip()
    so, io = max(0, specimen_offset), max(0, isolate_offset)
    sl, il = max(1, specimen_limit), max(1, isolate_limit)
    if not q:
        specimens: list[dict[str, Any]] = []
        isolates: list[dict[str, Any]] = []
        specimen_total = 0
        isolate_total = 0
    else:
        specimens = specimen_rows(home, sl, so, query=q)
        isolates = isolate_rows(home, il, io, query=q)
        specimen_total = count_specimens(home, query=q)
        isolate_total = count_isolates(home, query=q)
    return {
        "specimens": specimens,
        "isolates": isolates,
        "specimen_total": specimen_total,
        "isolate_total": isolate_total,
        "specimen_offset": so,
        "isolate_offset": io,
        "specimen_limit": sl,
        "isolate_limit": il,
    }


def identity_search(home: Path | str, query: str = "", limit: int = 200) -> dict[str, Any]:
    """统一检索的样本/菌株部分（测序数据仍走原有的结构化 search）。"""
    q = query.strip()
    if not q:
        return {"specimens": [], "isolates": []}
    limit_n = max(1, limit)
    return {
        "specimens": specimen_rows(home, limit_n, 0, query=q),
        "isolates": isolate_rows(home, limit_n, 0, query=q),
    }


# ---------------------------------------------------------------------------
# curate 候选视图（v1.10.101）：提交前预览 / 审批页 / 发布版本详情 / CLI 共用。
# 只做裁剪与整形，不读文件；D4 在候选构造时已剥离，这里按白名单再收一次口。
# ---------------------------------------------------------------------------
CURATE_VIEW_SCHEMA = "bacmap.curate_candidate_view/1"

# 特征表里对纳入/审批有意义的字段（manifest ``features`` 的子集）。
_FEATURE_FIELDS: tuple[str, ...] = (
    "species",
    "serotype",
    "mlst_st",
    "isolation_date",
    "collection_date",
    "province",
    "city",
    "district",
    "sample_source",
    "sample_type",
    "food_category",
    "outbreak_id",
)
# ``baseline.strain_checks`` 的 metadata_ok 条件；missing 用这些名字告诉前端该补什么
# （``province`` 表示 province 或 city 至少一项）。
_REQUIRED_METADATA: tuple[tuple[str, Callable[[dict[str, Any]], bool]], ...] = (
    ("isolation_date", lambda m: bool(m.get("isolation_date"))),
    ("province", lambda m: bool(m.get("province") or m.get("city"))),
    ("sample_source", lambda m: bool(m.get("sample_source"))),
)
_REPRESENTATIVE_REASONS = ("representative_dataset_missing", "representative_isolate_missing")


def _records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _missing_metadata(meta: dict[str, Any] | None) -> list[str]:
    if not meta:
        return [name for name, _ in _REQUIRED_METADATA]
    return [name for name, ok in _REQUIRED_METADATA if not ok(meta)]


def candidate_view(
    manifest: dict[str, Any],
    gate: dict[str, Any],
    *,
    computed_in_ms: int | None = None,
    meta_lookup: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """manifest + gate → 前端视图（预览与审批页共用）。

    ``meta_lookup`` 仅预览传入：为 ``metadata_ok`` 排除项补 ``missing`` 字段提示，供面板
    内联补录；审批页不传——候选已冻结，补元数据不会改变本次发布内容。
    """
    strains = _records(manifest.get("strains"))
    excluded = _records(manifest.get("excluded"))
    superseded = _records(manifest.get("superseded"))
    raw_rep = manifest.get("representative_runs")
    representative_in: dict[str, Any] = raw_rep if isinstance(raw_rep, dict) else {}

    alternatives: dict[str, list[str]] = {}
    for row in superseded:
        isolate = str(row.get("isolate_id") or "")
        dataset = str(row.get("dataset_id") or "")
        if isolate and dataset:
            alternatives.setdefault(isolate, []).append(dataset)

    excluded_out: list[dict[str, Any]] = []
    for row in excluded:
        item: dict[str, Any] = {
            "strain_id": str(row.get("strain_id") or ""),
            "isolate_id": str(row.get("isolate_id") or row.get("strain_id") or ""),
            "reason": str(row.get("reason") or ""),
        }
        reasons = {part for part in item["reason"].split(",") if part}
        if "metadata_ok" in reasons and meta_lookup is not None:
            meta_row = meta_lookup(item["isolate_id"]) if item["isolate_id"] else None
            if (
                meta_row is None
                and item["strain_id"]
                and item["strain_id"] != item["isolate_id"]
            ):
                meta_row = meta_lookup(item["strain_id"])
            item["missing"] = _missing_metadata(meta_row)
        excluded_out.append(item)

    strains_out: list[dict[str, Any]] = []
    for rec in strains:
        raw_features = rec.get("features")
        features: dict[str, Any] = raw_features if isinstance(raw_features, dict) else {}
        entry: dict[str, Any] = {
            "strain_id": str(rec.get("strain_id") or ""),
            "isolate_id": str(rec.get("isolate_id") or rec.get("strain_id") or ""),
            "run_id": str(rec["run_id"]) if rec.get("run_id") else None,
        }
        for name in _FEATURE_FIELDS:
            value = features.get(name)
            if value not in (None, ""):
                entry[name] = value
        strains_out.append(entry)

    representative: dict[str, dict[str, Any]] = {}
    for isolate, info in representative_in.items():
        data = info if isinstance(info, dict) else {}
        representative[str(isolate)] = {
            "dataset_id": str(data.get("dataset_id") or ""),
            "run_id": str(data["run_id"]) if data.get("run_id") else None,
            "object_version": data.get("object_version"),
            "reason": str(data.get("reason") or ""),
            "alternatives": alternatives.get(str(isolate), []),
        }

    raw_details = gate.get("details")
    details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
    raw_problems_value = details.get("problems")
    raw_problems: list[Any] = raw_problems_value if isinstance(raw_problems_value, list) else []
    n_rep_excluded = sum(1 for item in excluded_out if item["reason"] in _REPRESENTATIVE_REASONS)
    return {
        "schema": CURATE_VIEW_SCHEMA,
        "scope": manifest.get("scope") if isinstance(manifest.get("scope"), dict) else {},
        "computed_in_ms": computed_in_ms,
        "n_scanned": len(strains_out) + len(superseded) + (len(excluded_out) - n_rep_excluded),
        "n_strains": len(strains_out),
        "n_excluded": len(excluded_out),
        "n_superseded": len(superseded),
        "gate": {
            "gate": str(gate.get("gate") or "baseline_release"),
            "verdict": str(gate.get("verdict") or ""),
            "problems": [str(problem) for problem in raw_problems],
            "evaluated_at": gate.get("evaluated_at"),
            "manifest_sha256": gate.get("manifest_sha256"),
        },
        "strains": strains_out,
        "excluded": excluded_out,
        "superseded": [
            {
                "isolate_id": str(row.get("isolate_id") or ""),
                "dataset_id": str(row.get("dataset_id") or ""),
                "reason": str(row.get("reason") or ""),
            }
            for row in superseded
        ],
        "representative_runs": representative,
    }
