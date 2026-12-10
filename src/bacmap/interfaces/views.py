"""接口层共享的只读视图数据（Web / CLI / TUI 复用，避免逻辑三处重复）。

所有函数都从注入的 ``DbosTaskEngine``（其 ``home``）解析路径，随 ``--home`` 正确，
不读模块级常量（ADR-03）。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3 as _sqlite3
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

    steps = summary.get("steps", {}) or {}
    sp = steps.get("species", {}) or {}
    # 真实 summary 存 steps.species.species（gside）；旧 fixtures 用 verdict。
    if isinstance(sp, dict):
        verdict = str(sp.get("verdict") or sp.get("species") or "N/A")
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
    # v1.10.41：列表展示基因组大小 / contigs / GC（与报告同一数据源）。
    metrics = summary_metrics(steps if isinstance(steps, dict) else {})
    return {
        "sample_id": summary.get("_sample_id", summary.get("sample", "")),
        "verdict": verdict,
        **metrics,
        "st": st,
        "serovar": serovar,
        "n_card": len(card) if isinstance(card, list) else 0,
        "n_vfdb": len(vfdb) if isinstance(vfdb, list) else 0,
        "n_plasmid": len(plasmid) if isinstance(plasmid, list) else 0,
        "ipaH": dec.get("ipaH", "N/A"),
        "pathotype": dec.get("pathotype", "N/A"),
        "prelim": summary.get("_prelim", False),
        "card_genes": card_genes,
        "vfdb_genes": vfdb_genes,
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
    """运行记录列表（ADR-18 证据链的只读入口）。"""
    from bacmap.store import runs as runs_store

    db = Path(home) / "runs.sqlite"
    if not db.is_file():
        return []
    return runs_store.list_runs(db, limit, offset=offset, sort=sort, order=order)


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
    from bacmap.store.genome_object_service import GenomeObjectService, ObjectType

    db = Path(home) / "gom.sqlite"
    if not db.is_file():
        return []
    if object_type:
        try:
            types = [ObjectType(object_type)]
        except ValueError:
            return []
    else:
        types = list(ObjectType)
    svc = GenomeObjectService(db)
    try:
        out: list[dict[str, Any]] = []
        fetch = max(1, min(offset + limit, 5000))
        for t in types:
            for go in svc.list_by_type(t, limit=fetch, offset=0):
                out.append(
                    {
                        "object_id": go.object_id,
                        "object_type": str(getattr(go.object_type, "value", go.object_type)),
                        "version": go.version,
                        "organism": go.organism,
                        "strain_id": go.strain_id,
                        "created_at": go.created_at.isoformat(),
                        "created_by": go.created_by,
                        "payload_keys": sorted(str(k) for k in go.payload),
                    }
                )
    finally:
        svc.close()
    from bacmap.store.ordering import sort_dicts

    ordered = sort_dicts(
        out, GOM_SORT_FIELDS, sort, order, tiebreak="object_id", default="created_at"
    )
    start = max(0, offset)
    return ordered[start : start + max(1, min(limit, 500))]


def count_gom_objects(home: Path | str, object_type: str | None = None) -> int:
    """GOM 最新版本对象总数（分页 total）。"""
    from bacmap.store.genome_object_service import GenomeObjectService, ObjectType

    db = Path(home) / "gom.sqlite"
    if not db.is_file():
        return 0
    if object_type:
        try:
            types = [ObjectType(object_type)]
        except ValueError:
            return 0
    else:
        types = list(ObjectType)
    svc = GenomeObjectService(db)
    try:
        return sum(svc.count_by_type(t) for t in types)
    finally:
        svc.close()


def gom_object(
    home: Path | str, object_id: str, version: int | None = None
) -> dict[str, Any] | None:
    """GOM 对象全文（指定版本或最新版本）。"""
    from bacmap.store.genome_object_service import GenomeObjectService

    db = Path(home) / "gom.sqlite"
    if not db.is_file():
        return None
    svc = GenomeObjectService(db)
    try:
        try:
            latest = svc.get_latest_version(object_id)
            go = svc.read(object_id, version if version is not None else latest)
        except Exception:  # 对象/版本不存在 → 统一 None（接口层映射 404）
            return None
    finally:
        svc.close()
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
    seen: set[str] = set()
    for sj in sorted(results.glob("*/report/*_summary.json")):
        # 只认与样本目录同名的 summary（与 sample_page/report_path 口径一致）：
        # 报告目录里遗留的旧名 summary 不得变成第二行/读成错误样本。
        if sj.name != f"{sj.parent.parent.name}_summary.json":
            continue
        data = _read_summary(sj)
        if data is not None:
            out.append(data)
            seen.add(sj.parent.parent.name)
    for pj in sorted(results.glob("*/report/*_summary.prelim.json")):
        sid = pj.parent.parent.name
        if sid in seen or pj.name != f"{sid}_summary.prelim.json":
            continue  # 已有最终版或名字不对
        data = _read_summary(pj)
        if data is not None:
            data.setdefault("_prelim", True)
            out.append(data)
    return out


def sample_page(
    home: Path, cursor: str | None, limit: int
) -> tuple[list[dict[str, Any]], str | None]:
    """按样本 ID 排序的游标分页：只列目录项，仅解析本页 summary（v1.5.2）。"""
    results = Path(home) / "results"
    # 只收与样本目录同名的 summary（与 report_path 口径一致）
    paths = sorted(
        (
            p
            for p in results.glob("*/report/*_summary.json")
            if p.name == f"{p.parent.parent.name}_summary.json"
        ),
        key=lambda p: p.parent.parent.name,
    )
    if cursor:
        paths = [p for p in paths if p.parent.parent.name > cursor]
    page: list[dict[str, Any]] = []
    has_more = False
    for sj in paths:
        if len(page) == limit:
            has_more = True
            break
        data = _read_summary(sj)
        if data is not None:
            page.append(sample_digest(data))
    next_cursor = str(page[-1]["sample_id"]) if page and has_more else None
    return page, next_cursor


def count_samples(home: Path | str) -> int:
    """样本 summary 数量（分页 total；不解析内容）。"""
    results = Path(home) / "results"
    return sum(
        1
        for p in results.glob("*/report/*_summary.json")
        if p.name == f"{p.parent.parent.name}_summary.json"
    )


SAMPLE_SORT_FIELDS = ("sample_id", "genome_size", "contigs", "gc_pct")


def sort_samples(
    rows: list[dict[str, Any]], sort: str = "sample_id", descending: bool = False
) -> list[dict[str, Any]]:
    """按列表字段排序；缺失值恒排最后（升/降序都不把空值顶到前面）。"""
    if sort not in SAMPLE_SORT_FIELDS:
        raise ValueError(
            f"unknown sort field {sort!r}; allowed: {', '.join(SAMPLE_SORT_FIELDS)}"
        )
    present = [row for row in rows if row.get(sort) is not None]
    missing = [row for row in rows if row.get(sort) is None]
    if sort == "sample_id":
        present.sort(key=lambda row: str(row[sort]), reverse=descending)
    else:
        present.sort(key=lambda row: float(row[sort]), reverse=descending)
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
    base = Path(home) / "results" / sample_id
    summary_file = base / "report" / f"{sample_id}_summary.json"
    prelim = False
    data = _read_summary(summary_file)
    if data is None:
        prelim_file = base / "report" / f"{sample_id}_summary.prelim.json"
        data = _read_summary(prelim_file)
        prelim = data is not None
    if data is None:
        return None
    digest = sample_digest(data)
    digest["prelim"] = prelim
    digest["has_report"] = (base / "report" / f"{sample_id}_report.html").is_file()
    digest["has_prelim_report"] = (
        base / "report" / f"{sample_id}_report.prelim.html"
    ).is_file()
    steps = data.get("steps", {})
    if isinstance(steps, dict):
        # 旧运行（v1.10.28 前）没有逐 contig 统计，或 v1.10.29 前 GC 被误乘
        # 100：只读回退到 assembly TSV/FASTA，让概览立刻有正确的 Nx/GC 图。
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
                *r.get("vfdb_genes", []),
            ]
        ).lower()
        if terms and not all(t in hay for t in terms):
            continue
        if ser_l and ser_l not in str(r.get("serovar", "")).lower():
            continue
        if st_u and str(r.get("st", "")).upper() != st_u:
            continue
        if gene_l and gene_l not in [
            g.lower() for g in (*r.get("card_genes", []), *r.get("vfdb_genes", []))
        ]:
            continue
        hits.append(r)
    return hits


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
    """样本列表（菌株数 + 结果索引中的物种/最近分析）；库缺失返回 []。"""
    db = _identity_db(home)
    if not db.is_file():
        return []
    from bacmap.store.ordering import sort_dicts
    from bacmap.store.specimens import SpecimenService

    with SpecimenService(db) as svc:
        rows = svc.list(SORT_FETCH_CAP, 0, query=query, owner_user_id=owner_user_id)
    _enrich_specimens(home, rows)
    ordered = sort_dicts(
        rows, SPECIMEN_SORT_FIELDS, sort, order, tiebreak="specimen_id", default="specimen_id"
    )
    start = max(0, offset)
    return ordered[start : start + max(1, limit)]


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
            con = _sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                marks = ",".join("?" for _ in ids)
                found = dict(
                    con.execute(
                        "SELECT specimen_id, data_json FROM specimen_metadata"  # noqa: S608
                        f" WHERE specimen_id IN ({marks})",
                        ids,
                    ).fetchall()
                )
            finally:
                con.close()
            for row in rows:
                raw = found.get(str(row.get("specimen_id")))
                try:
                    data = json.loads(raw) if raw else {}
                except ValueError:
                    data = {}
                if isinstance(data, dict):
                    row["sample_type"] = str(
                        data.get("sample_type") or data.get("样本类型") or ""
                    )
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

    libraries = _libraries_by_isolate(home)
    with IsolateService(db) as svc:
        rows = svc.list(
            limit=SORT_FETCH_CAP, offset=0, query=query, owner_user_id=owner_user_id
        )
    for row in rows:
        row["n_libraries"] = len(libraries.get(str(row.get("isolate_id")), []))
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
    """菌株列表（测序数据数量 + 结果索引中的物种/型别/最近分析）。"""
    from bacmap.store.ordering import sort_dicts

    rows = _enriched_isolates(
        home, query=query, owner_user_id=owner_user_id, species=species
    )
    ordered = sort_dicts(
        rows, ISOLATE_SORT_FIELDS, sort, order, tiebreak="isolate_id", default="isolate_id"
    )
    start = max(0, offset)
    return ordered[start : start + max(1, limit)]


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


def count_specimens(
    home: Path | str, *, query: str = "", owner_user_id: str | None = None
) -> int:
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
    if species.strip():
        return len(
            _enriched_isolates(
                home, query=query, owner_user_id=owner_user_id, species=species
            )
        )
    from bacmap.store.isolates import IsolateService

    db = _identity_db(home)
    if not db.is_file():
        return 0
    with IsolateService(db) as svc:
        return svc.count(query=query, owner_user_id=owner_user_id)


def specimen_detail(home: Path | str, specimen_id: str) -> dict[str, Any] | None:
    """样本详情：实体 + 其菌株（每株附测序数据行）；不存在返回 None。"""
    db = _identity_db(home)
    if not db.is_file():
        return None
    from bacmap.store.lab_results import LabResultService
    from bacmap.store.specimen_metadata import SpecimenMetadataService
    from bacmap.store.specimens import SpecimenService

    with SpecimenService(db) as svc:
        specimen = svc.get(specimen_id)
        if specimen is None:
            return None
        isolates = svc.isolates(specimen_id)
    libraries = _libraries_by_isolate(home)
    for isolate in isolates:
        isolate["libraries"] = libraries.get(str(isolate.get("isolate_id")), [])
    from bacmap.store.catalog import cached_libraries
    from bacmap.store.library_metadata import LibraryMetadataService

    direct_libraries = [
        dict(row)
        for row in cached_libraries(home)
        if row.get("specimen") == specimen_id and not row.get("isolate")
    ]
    with LibraryMetadataService(db) as library_meta:
        for library in direct_libraries:
            extra = library_meta.get(str(library.get("sample") or ""))
            if extra is not None:
                library["library_id"] = str(library.get("sample") or "")
                library["metadata"] = extra["data"]
    _enrich_specimens(home, [specimen])
    _enrich_isolates(home, isolates)
    with SpecimenMetadataService(db) as specimen_meta:
        metadata = specimen_meta.get(specimen_id)
    with LabResultService(db) as lab_svc:
        lab_results = [
            row.to_dict() for row in lab_svc.get_by_subject("specimen", specimen_id)
        ]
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
    libraries = _libraries_by_isolate(home).get(isolate_id, [])
    from bacmap.store.library_metadata import LibraryMetadataService

    with LibraryMetadataService(db) as library_meta:
        for library in libraries:
            extra = library_meta.get(str(library.get("library_id") or ""))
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
    """统一检索的样本/菌株分页（v1.10.31）。"""
    full = identity_search(home, query, 5000)
    specimens = full["specimens"]
    isolates = full["isolates"]
    so, io = max(0, specimen_offset), max(0, isolate_offset)
    return {
        "specimens": specimens[so : so + max(1, specimen_limit)],
        "isolates": isolates[io : io + max(1, isolate_limit)],
        "specimen_total": len(specimens),
        "isolate_total": len(isolates),
        "specimen_offset": so,
        "isolate_offset": io,
        "specimen_limit": max(1, specimen_limit),
        "isolate_limit": max(1, isolate_limit),
    }


def identity_search(
    home: Path | str, query: str = "", limit: int = 200
) -> dict[str, Any]:
    """统一检索的样本/菌株部分（测序数据仍走原有的结构化 search）。"""
    q = query.strip().lower()
    if not q:
        return {"specimens": [], "isolates": []}

    def _match(fields: list[Any]) -> bool:
        return q in " ".join(str(f) for f in fields if f).lower()

    specimens = [
        row
        for row in specimen_rows(home, 2000)
        if _match([row.get("specimen_id"), row.get("origin"), row.get("note")])
    ][:limit]
    isolates = [
        row
        for row in isolate_rows(home, 5000)
        if _match(
            [
                row.get("isolate_id"),
                row.get("specimen_id"),
                row.get("lineage_id"),
                row.get("passage"),
            ]
        )
    ][:limit]
    return {"specimens": specimens, "isolates": isolates}
