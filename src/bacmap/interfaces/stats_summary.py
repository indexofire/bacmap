"""``bacmap stats``——全库统计汇总（PLAN.md #18）。

只读遍历 ``$BACMAP_HOME`` 下的持久化库，输出各库的行数/状态分布/文件大小/
schema 版本，等价于 Web 首页信息汇总的 CLI 版。缺库如实标注 missing，
不创建任何文件。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
from pathlib import Path
from typing import Any

from bacmap.core.analysis.database_panels import (
    PLASMID_PANEL_DATABASES,
    VIRULENCE_PANEL_DATABASES,
)

_logger = logging.getLogger(__name__)


def _count(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> Any:
    try:
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else 0
    except sqlite3.Error:
        return None


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[tuple]:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def _file_info(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError:
        return {"exists": False, "size_bytes": 0, "size_human": ""}
    if not stat.S_ISREG(st.st_mode):
        return {"exists": False, "size_bytes": 0, "size_human": ""}
    return {
        "exists": True,
        "size_bytes": st.st_size,
        "size_human": _human(st.st_size),
    }


def _count_sample_reports(results_dir: Path) -> int:
    if not results_dir.is_dir():
        return 0
    try:
        results_root = results_dir.resolve(strict=True)
    except OSError:
        return 0
    count = 0
    try:
        with os.scandir(results_dir) as entries:
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                sid = entry.name
                candidate = Path(entry.path) / "report" / f"{sid}_summary.json"
                try:
                    resolved = candidate.resolve(strict=True)
                except OSError:
                    continue
                if resolved.is_relative_to(results_root) and resolved.is_file():
                    count += 1
    except OSError:
        return 0
    return count


def _human(size: int) -> str:
    n = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def _count_advstats_results(advstats_dir: Path) -> int:
    if not advstats_dir.is_dir():
        return 0
    try:
        advstats_root = advstats_dir.resolve(strict=True)
    except OSError:
        return 0
    count = 0
    try:
        with os.scandir(advstats_dir) as entries:
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                candidate = Path(entry.path) / "result.json"
                try:
                    resolved = candidate.resolve(strict=True)
                except OSError:
                    continue
                if resolved.is_relative_to(advstats_root) and resolved.is_file():
                    count += 1
    except OSError:
        return 0
    return count


def _open_ro(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path)
    from bacmap.store._sqlite import sqlite_ro_uri

    uri = sqlite_ro_uri(path)
    if not os.access(path.parent, os.W_OK) and not Path(f"{path}-wal").exists():
        uri = f"{uri}&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _try_open_ro(path: Path) -> sqlite3.Connection | None:
    try:
        return _open_ro(path)
    except (sqlite3.Error, OSError) as exc:
        _logger.warning("stats_summary failed to open %s read-only: %s", path.name, exc)
        return None


def _species_breakdown(
    conn: sqlite3.Connection, species_entries: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """物种优先的分层统计（批量 3 次聚合查询，排除 victors 毒力与 plasmidfinder 质粒库）。"""
    top_species = [str(entry["name"]) for entry in species_entries]
    if not top_species:
        return []
    marks = ",".join("?" for _ in top_species)
    sp_params = tuple(top_species)

    mlst_by_sp: dict[str, list[dict[str, Any]]] = {s: [] for s in top_species}
    for r in _rows(
        conn,
        "SELECT species, mlst_st, COUNT(*) AS n FROM strain_genotype_index"  # noqa: S608
        f" WHERE species IN ({marks}) AND mlst_st != ''"
        " GROUP BY species, mlst_st ORDER BY species, n DESC, mlst_st ASC",
        sp_params,
    ):
        bucket = mlst_by_sp.get(str(r[0]))
        if bucket is not None and len(bucket) < 8:
            bucket.append({"name": r[1], "count": r[2]})

    sero_by_sp: dict[str, list[dict[str, Any]]] = {s: [] for s in top_species}
    for r in _rows(
        conn,
        "SELECT species, serotype, COUNT(*) AS n FROM strain_genotype_index"  # noqa: S608
        f" WHERE species IN ({marks}) AND serotype != ''"
        " GROUP BY species, serotype ORDER BY species, n DESC, serotype ASC",
        sp_params,
    ):
        bucket = sero_by_sp.get(str(r[0]))
        if bucket is not None and len(bucket) < 8:
            bucket.append({"name": r[1], "count": r[2]})

    vir_dbs = tuple(d.lower() for d in VIRULENCE_PANEL_DATABASES)
    plasmid_dbs = tuple(d.lower() for d in PLASMID_PANEL_DATABASES)
    vir_marks = ",".join("?" for _ in vir_dbs)
    plasmid_marks = ",".join("?" for _ in plasmid_dbs)
    amr_by_sp: dict[str, list[dict[str, Any]]] = {s: [] for s in top_species}
    vir_by_sp: dict[str, list[dict[str, Any]]] = {s: [] for s in top_species}
    for r in _rows(
        conn,
        "SELECT s.species,"  # noqa: S608
        f" CASE WHEN LOWER(COALESCE(g.database, '')) IN ({vir_marks})"
        "      THEN 'virulence'"
        f"      WHEN LOWER(COALESCE(g.database, '')) IN ({plasmid_marks})"
        "      THEN 'plasmid'"
        "      ELSE 'amr' END AS cat,"
        " g.gene_name, COUNT(*) AS n"
        " FROM strain_amr_genes g"
        " JOIN strain_genotype_index s ON s.strain_id = g.strain_id"
        f" WHERE s.species IN ({marks})"
        " GROUP BY s.species, cat, g.gene_name"
        " ORDER BY s.species, cat, n DESC, g.gene_name ASC",
        (*vir_dbs, *plasmid_dbs, *sp_params),
    ):
        sp_name, cat, gene_name, n_val = str(r[0]), str(r[1]), r[2], r[3]
        target = amr_by_sp if cat == "amr" else (vir_by_sp if cat == "virulence" else None)
        if target is not None:
            bucket = target.get(sp_name)
            if bucket is not None and len(bucket) < 10:
                bucket.append({"name": gene_name, "count": n_val})

    return [
        {
            "name": str(entry["name"]),
            "count": int(entry["count"]),
            "mlst": mlst_by_sp[str(entry["name"])],
            "serotypes": sero_by_sp[str(entry["name"])],
            "amr_top": amr_by_sp[str(entry["name"])],
            "virulence_top": vir_by_sp[str(entry["name"])],
        }
        for entry in species_entries
    ]


def gather_stats(home: str | Path) -> dict[str, Any]:
    """收集 $BACMAP_HOME 下所有库的统计（只读；缺库标 missing）。"""
    root = Path(home)
    out: dict[str, Any] = {"schema": "bacmap.stats/1", "home": str(root)}

    tasks_db = root / "tasks.sqlite"
    info = _file_info(tasks_db)
    conn = _try_open_ro(tasks_db) if info["exists"] else None
    if conn is not None:
        try:
            states = dict(_rows(conn, "SELECT state, COUNT(*) FROM tasks GROUP BY state"))
            out["tasks"] = {
                **info,
                "total": _count(conn, "SELECT COUNT(*) FROM tasks"),
                "by_state": states,
                "plans": _count(conn, "SELECT COUNT(DISTINCT plan_id) FROM plans"),
            }
        finally:
            conn.close()
    else:
        out["tasks"] = {**info, "total": 0, "by_state": {}, "plans": 0}

    runs_db = root / "runs.sqlite"
    info = _file_info(runs_db)
    conn = _try_open_ro(runs_db) if info["exists"] else None
    if conn is not None:
        try:
            out["runs"] = {
                **info,
                "total": _count(conn, "SELECT COUNT(*) FROM analysis_runs"),
            }
        finally:
            conn.close()
    else:
        out["runs"] = {**info, "total": 0}

    gom_db = root / "gom.sqlite"
    info = _file_info(gom_db)
    conn = _try_open_ro(gom_db) if info["exists"] else None
    if conn is not None:
        try:
            out["gom"] = {
                **info,
                "genome_objects": _count(conn, "SELECT COUNT(*) FROM genome_objects"),
                "isolates": _count(conn, "SELECT COUNT(DISTINCT strain_id) FROM strain_amr_genes"),
                "amr_genes": _count(conn, "SELECT COUNT(*) FROM strain_amr_genes"),
            }
            out["strains"] = {
                "total": _count(conn, "SELECT COUNT(*) FROM strain_genotype_index") or 0,
                "species": [
                    {"name": r[0], "count": r[1]}
                    for r in _rows(
                        conn,
                        "SELECT species, COUNT(*) AS n FROM strain_genotype_index"
                        " WHERE species != '' GROUP BY species ORDER BY n DESC LIMIT 12",
                    )
                ],
                "serotypes": [
                    {"name": r[0], "count": r[1]}
                    for r in _rows(
                        conn,
                        "SELECT serotype, COUNT(*) AS n FROM strain_genotype_index"
                        " WHERE serotype != '' GROUP BY serotype ORDER BY n DESC LIMIT 12",
                    )
                ],
                "mlst": [
                    {"name": r[0], "count": r[1]}
                    for r in _rows(
                        conn,
                        "SELECT mlst_st, COUNT(*) AS n FROM strain_genotype_index"
                        " WHERE mlst_st != '' GROUP BY mlst_st ORDER BY n DESC LIMIT 12",
                    )
                ],
                "amr_top": [
                    {"name": r[0], "count": r[1]}
                    for r in _rows(
                        conn,
                        "SELECT gene_name, COUNT(*) AS n FROM strain_amr_genes"  # noqa: S608
                        " WHERE LOWER(COALESCE(database, '')) NOT IN ("
                        + ",".join(
                            "?"
                            for _ in (
                                *VIRULENCE_PANEL_DATABASES,
                                *PLASMID_PANEL_DATABASES,
                            )
                        )
                        + ") GROUP BY gene_name ORDER BY n DESC, gene_name ASC LIMIT 15",
                        tuple(
                            d.lower()
                            for d in (
                                *VIRULENCE_PANEL_DATABASES,
                                *PLASMID_PANEL_DATABASES,
                            )
                        ),
                    )
                ],
            }
            out["strains"]["by_species"] = _species_breakdown(conn, out["strains"]["species"])
        finally:
            conn.close()
    else:
        out["gom"] = {**info, "genome_objects": 0, "isolates": 0, "amr_genes": 0}
        out["strains"] = {
            "total": 0,
            "registered": 0,
            "species": [],
            "serotypes": [],
            "mlst": [],
            "amr_top": [],
            "by_species": [],
        }

    data_db = root / "data" / "bacmap.sqlite"
    info = _file_info(data_db)
    conn = _try_open_ro(data_db) if info["exists"] else None
    if conn is not None:
        try:
            out["lab_results"] = {
                **info,
                "total": _count(conn, "SELECT COUNT(*) FROM lab_results"),
                "strains": _count(conn, "SELECT COUNT(DISTINCT strain_id) FROM lab_results"),
            }
            # 已登记菌株（isolates）与已入库/已分析菌株（strain_genotype_index）
            # 是两个口径；Dashboard 必须显式区分，避免把“已登记未分析”误读为丢失。
            out["strains"]["registered"] = _count(
                conn, "SELECT COUNT(*) FROM isolates"
            ) or 0
        finally:
            conn.close()
    else:
        out["lab_results"] = {**info, "total": 0, "strains": 0}
        out["strains"]["registered"] = 0

    knowledge_db = root / "data" / "knowledge.sqlite"
    info = _file_info(knowledge_db)
    conn = _try_open_ro(knowledge_db) if info["exists"] else None
    if conn is not None:
        try:
            tables = {
                r[0]
                for r in _rows(
                    conn, "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            entry_table = (
                "knowledge_entries"
                if "knowledge_entries" in tables
                else ("entries" if "entries" in tables else None)
            )
            n_entries = 0
            if entry_table:
                # entry_table 只可能是受控白名单字面量，无注入面
                n_entries = _count(conn, f"SELECT COUNT(*) FROM {entry_table}")  # noqa: S608
            out["knowledge"] = {**info, "entries": n_entries}
        finally:
            conn.close()
    else:
        out["knowledge"] = {**info, "entries": 0}

    research_db = root / "research.sqlite"
    info = _file_info(research_db)
    conn = _try_open_ro(research_db) if info["exists"] else None
    if conn is not None:
        try:
            out["research"] = {
                **info,
                "sessions": _count(conn, "SELECT COUNT(*) FROM analysis_sessions"),
                "studies": _count(conn, "SELECT COUNT(*) FROM studies"),
                "cohorts": _count(conn, "SELECT COUNT(*) FROM cohorts"),
                "claims": _count(conn, "SELECT COUNT(*) FROM claims"),
                "requests": _count(conn, "SELECT COUNT(*) FROM research_requests"),
                "analyses": _count(conn, "SELECT COUNT(*) FROM research_analyses"),
                "advstats_results": _count_advstats_results(root / "research" / "advstats"),
            }
        finally:
            conn.close()
    else:
        out["research"] = {
            **info, "sessions": 0, "studies": 0, "cohorts": 0,
            "claims": 0, "requests": 0, "analyses": 0, "advstats_results": 0,
        }

    results_dir = root / "results"
    n_results = _count_sample_reports(results_dir)
    out["results"] = {"exists": results_dir.is_dir(), "sample_reports": n_results}
    return out


def stats_markdown(stats: dict[str, Any]) -> str:
    """人类可读的 Markdown 版（CLI 非 --json 输出 / 报告嵌入）。"""
    lines = [f"# bacmap stats — {stats['home']}", ""]
    tasks = stats["tasks"]
    state = json.dumps(tasks["by_state"], ensure_ascii=False)
    lines.append(
        f"- 任务: {tasks['total']}（{state}）"
        f"计划 {tasks['plans']} · {tasks['size_human']}"
    )
    lines.append(f"- 运行: {stats['runs']['total']} · {stats['runs']['size_human']}")
    gom = stats["gom"]
    lines.append(
        f"- GOM: 对象 {gom['genome_objects']} · 菌株 {gom['isolates']} ·"
        f" AMR 基因 {gom['amr_genes']} · {gom['size_human']}"
    )
    lab = stats["lab_results"]
    lines.append(f"- 化验: {lab['total']} 条（{lab['strains']} 株）· {lab['size_human']}")
    kn = stats["knowledge"]
    lines.append(f"- 知识库: {kn['entries']} 条 · {kn['size_human']}")
    r = stats["research"]
    lines.append(
        f"- 研究: 会话 {r['sessions']} · 研究 {r['studies']} · 队列 {r['cohorts']} · "
        f"断言 {r['claims']} · 请求 {r['requests']} · 分析 {r['analyses']} · "
        f"advstats {r['advstats_results']} · {r['size_human']}"
    )
    lines.append(f"- 结果报告: {stats['results']['sample_reports']}")
    return "\n".join(lines)
