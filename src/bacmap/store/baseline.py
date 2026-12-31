"""本地流行特征库（ADR-19）：本辖区菌株流行病学特征的版本化集合。

构成：纳入菌株清单（每株指向 run_id）+ 特征表（分型/耐药/毒力/质粒 +
分离日期/地区/来源，白名单字段——D4 个人信息按构造排除）+ 汇总统计。

发布流程：curate 任务构建候选 → 特征库发布门（tasks.gates）→ 人工签名
→ publish() 写入 baseline_releases（INSERT-ONLY，已发布版本不可修改）。
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.core.analysis.species_canon import UNKNOWN as SPECIES_UNKNOWN
from bacmap.core.analysis.species_canon import canonical_from_verdict, resolve_species_code
from bacmap.core.summary_schema import SummaryView
from bacmap.store._sqlite import sqlite_session
from bacmap.store.catalog import identity_index, list_libraries
from bacmap.store.migrations import Migration, migrate
from bacmap.store.strain_index import extract_gene_hits, gene_database_category

CANDIDATES_DDL = """
CREATE TABLE IF NOT EXISTS baseline_candidates (
    task_id     TEXT PRIMARY KEY,
    manifest_json TEXT NOT NULL,
    gate_json   TEXT NOT NULL,
    created_at  TEXT NOT NULL
)
"""

RELEASES_DDL = """
CREATE TABLE IF NOT EXISTS baseline_releases (
    version      INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL,
    created_by   TEXT NOT NULL,
    signature    TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'published',
    n_strains    INTEGER NOT NULL,
    scope_json   TEXT NOT NULL DEFAULT '{}',
    manifest_json TEXT NOT NULL,
    stats_json   TEXT NOT NULL,
    parent_version INTEGER
)
"""

# 特征白名单（ADR-19 特征表；白名单之外一律不进特征库 → D4 按构造排除）
FEATURE_METADATA_FIELDS = (
    "isolation_date",
    "collection_date",
    "province",
    "city",
    "district",
    "sample_source",
    "sample_type",
    "food_category",
    "food_name",
    "outbreak_id",
)


def _summary_species(summary: dict[str, Any]) -> str:
    return SummaryView.from_payload(summary).species_name


def _summary_serotype(summary: dict[str, Any]) -> str:
    return SummaryView.from_payload(summary).serotype


def _summary_mlst_st(summary: dict[str, Any]) -> str:
    return SummaryView.from_payload(summary).mlst_st


def _gene_names(rows: Any) -> list[str]:
    if not isinstance(rows, list):
        return []
    out = []
    for r in rows:
        if isinstance(r, dict):
            g = r.get("GENE") or r.get("gene")
            if g:
                out.append(str(g))
    return sorted(set(out))


_CANDIDATE_SCHEMA = "baseline_candidate/2"
_D4_KEYS_FOLD = frozenset(
    {
        "patient_id",
        "patient_name",
        "patient_age",
        "patient_gender",
        "patient_phone",
        "symptoms",
        "onset_date",
        "diagnosis",
        "outcome",
        "hospital",
        "facility",
        "receiver",
        "submitting_lab",
    }
)


_ALLOWED_FEATURE_KEYS = frozenset(
    {
        *FEATURE_METADATA_FIELDS,
        "species",
        "species_raw",
        "serotype",
        "mlst_st",
        "amr_genes",
        "virulence_genes",
        "plasmids",
    }
)


def _non_empty_meta_field(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    return bool(str(value).strip())


def _find_nested_d4_keys(obj: Any, *, depth: int = 0) -> set[str]:
    found: set[str] = set()
    if depth > 16:
        return found
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_s = str(k).strip()
            if key_s.lower() in _D4_KEYS_FOLD:
                found.add(key_s)
            found.update(_find_nested_d4_keys(v, depth=depth + 1))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.update(_find_nested_d4_keys(item, depth=depth + 1))
    return found


def _summary_steps(summary: dict[str, Any]) -> dict[str, Any]:
    steps = summary.get("steps") if isinstance(summary, dict) else {}
    return steps if isinstance(steps, dict) else {}


def _summary_assembly_only(summary: dict[str, Any]) -> bool:
    if not isinstance(summary, dict):
        return False
    mode = str(summary.get("input_type") or summary.get("input_mode") or "").strip().lower()
    if mode in {"assembly", "assembly_only", "fasta"}:
        return True
    if summary.get("assembly_only") is True:
        return True
    qc = _summary_steps(summary).get("qc")
    if isinstance(qc, dict):
        source = str(qc.get("source") or qc.get("input_type") or "").strip().lower()
        if source in {"assembly", "assembly_only"}:
            return True
    return False


def _read_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return int(num) if math.isfinite(num) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return int(num) if math.isfinite(num) else None
    return None


def _qc_ok(  # noqa: C901
    summary: dict[str, Any], *, assembly_only: bool = False
) -> bool:
    """QC 纳入判定：读取 QC 状态与有效 read 计数；仅显式组装直入样本可免 QC。

    fastp/collect_summary 总是写入 ``steps.qc = {after_filtering, before_filtering}``
    甚至两者皆空，因此不能以 ``bool(qc)`` 为真判定通过。
    """
    if not isinstance(summary, dict):
        return False
    from bacmap.core.analysis.genome_qc import is_red_genome_summary

    if is_red_genome_summary(summary):
        return False
    explicit_assembly = assembly_only or _summary_assembly_only(summary)
    qc = _summary_steps(summary).get("qc")
    if not isinstance(qc, dict):
        return explicit_assembly
    if not qc:
        return explicit_assembly

    status = ""
    sources: list[dict[str, Any]] = [qc]
    for key in ("after_filtering", "filtering_result"):
        value = qc.get(key)
        if isinstance(value, dict):
            sources.append(value)
    for source in sources:
        for key in ("status", "qc_status", "verdict", "result"):
            raw = source.get(key)
            if isinstance(raw, str) and raw.strip():
                status = raw.strip().lower()
                break
        if status:
            break
    failed_statuses = {
        "fail",
        "failed",
        "reject",
        "rejected",
        "error",
        "aborted",
        "not_passed",
        "not_passed_qc",
    }
    passed_statuses = {
        "pass",
        "passed",
        "ok",
        "success",
        "succeeded",
        "accepted",
    }
    if status in failed_statuses:
        return False

    counts_present = False
    positive_counts = 0
    for source in sources:
        for key in ("passed_filter_reads", "total_reads", "reads"):
            if key not in source:
                continue
            counts_present = True
            count = _read_count(source.get(key))
            if count is None or count <= 0:
                return False
            positive_counts += 1
    if explicit_assembly:
        return True
    if not counts_present:
        return False
    if status in passed_statuses:
        return positive_counts > 0
    return positive_counts > 0


def _qc_evidence(summary: dict[str, Any], *, assembly_only: bool = False) -> dict[str, Any]:
    effective_assembly = assembly_only or _summary_assembly_only(summary)
    ok = _qc_ok(summary, assembly_only=effective_assembly)
    qc = _summary_steps(summary).get("qc")
    sources: list[dict[str, Any]] = []
    if isinstance(qc, dict):
        sources.append(qc)
        for key in ("after_filtering", "filtering_result"):
            value = qc.get(key)
            if isinstance(value, dict):
                sources.append(value)
    passed: int | None = None
    total: int | None = None
    for source in sources:
        if passed is None and "passed_filter_reads" in source:
            passed = _read_count(source.get("passed_filter_reads"))
        if total is None and "total_reads" in source:
            total = _read_count(source.get("total_reads"))
        if total is None and "reads" in source:
            total = _read_count(source.get("reads"))
    return {
        "ok": ok,
        "status": "passed" if ok else "failed",
        "source": "assembly_only" if effective_assembly else "reads",
        "passed_filter_reads": passed,
        "total_reads": total,
    }


def strain_checks(
    summary: dict[str, Any],
    meta: dict[str, Any],
    *,
    assembly_only: bool | None = None,
    species_name: str | None = None,
) -> dict[str, bool]:
    """纳入条件逐项检查（发布门消费同一结果，保证一致）。"""
    from bacmap.core.analysis.species_modes import is_species_hard_conflict

    species = _summary_species(summary) if species_name is None else species_name
    steps = _summary_steps(summary)
    dec = (steps.get("dec", {})) or {}
    ipah = str(dec.get("ipaH", "")) if isinstance(dec, dict) else ""
    sp_step = steps.get("species")
    hard_conflict = is_species_hard_conflict(sp_step if isinstance(sp_step, dict) else None)
    effective_assembly = _summary_assembly_only(summary) if assembly_only is None else assembly_only
    return {
        "analysis_ok": (
            bool(species)
            and canonical_from_verdict(species, ipah) != SPECIES_UNKNOWN
            and not hard_conflict
        ),
        "qc_ok": _qc_ok(summary, assembly_only=effective_assembly),
        "metadata_ok": bool(
            _non_empty_meta_field(meta.get("isolation_date"))
            and (
                _non_empty_meta_field(meta.get("province"))
                or _non_empty_meta_field(meta.get("city"))
            )
            and _non_empty_meta_field(meta.get("sample_source"))
        ),
    }


def _isolate_map(home: Path) -> dict[str, str]:
    """samples.tsv：dataset → isolate（复用 catalog 解析；缺列/坏表回落自身）。"""
    out: dict[str, str] = {}
    for sample, info in identity_index(home).items():
        out[sample] = str(info.get("isolate_id") or sample)
    return out


def _input_modes(home: Path) -> dict[str, str]:
    """samples.tsv → dataset 输入形态（reads / assembly_only）。"""
    out: dict[str, str] = {}
    for row in list_libraries(home):
        sample = str(row.get("sample") or "").strip()
        if not sample:
            continue
        reads = any(str(row.get(col) or "").strip() for col in ("R1", "R2", "longread"))
        assembly = str(row.get("assembly") or "").strip()
        out[sample] = "assembly_only" if assembly and not reads else "reads"
    return out


def _summary_gene_features(summary: dict[str, Any]) -> tuple[list[str], list[str]]:
    """与 StrainGenotypeIndex 共用同一套基因命中解析/数据库分类（含通用面板）。"""
    steps = _summary_steps(summary)
    hits: list[dict[str, Any]] = []
    for key in ("amr", "virulence"):
        section = steps.get(key)
        if isinstance(section, dict):
            hits.extend(extract_gene_hits(section))
    amr_genes = sorted(
        {
            str(hit["gene"])
            for hit in hits
            if gene_database_category(str(hit.get("database", ""))) == "amr"
        }
    )
    virulence_genes = sorted(
        {
            str(hit["gene"])
            for hit in hits
            if gene_database_category(str(hit.get("database", ""))) == "virulence"
        }
    )
    return amr_genes, virulence_genes


def _iso_epoch(value: Any) -> float:
    text = str(value or "").strip()
    if not text:
        return float("-inf")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _load_run_records(home: Path) -> dict[str, dict[str, Any]]:
    db = home / "runs.sqlite"
    if not db.is_file():
        return {}
    try:
        with _ro_conn(db) as conn:
            rows = conn.execute(
                "SELECT run_id, task_id, strain_ids, started_at, manifest_sha256 FROM analysis_runs"
            ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            strains = json.loads(str(row[2] or "[]"))
        except (TypeError, ValueError):
            strains = []
        out[str(row[0])] = {
            "run_id": str(row[0]),
            "task_id": str(row[1] or ""),
            "strain_ids": [str(s) for s in strains] if isinstance(strains, list) else [],
            "started_at": str(row[3] or ""),
            "manifest_sha256": str(row[4] or ""),
        }
    return out


def _load_analysis_objects(home: Path) -> list[dict[str, Any]]:
    db = home / "gom.sqlite"
    if not db.is_file():
        return []
    try:
        with _ro_conn(db) as conn:
            rows = conn.execute(
                "SELECT g.object_id, g.version, g.strain_id, g.created_at,"
                " g.payload_json, g.pipeline_version"
                " FROM genome_objects g"
                " WHERE g.object_type = 'analysis'"
                " AND g.version = (SELECT MAX(g2.version) FROM genome_objects g2"
                " WHERE g2.object_id = g.object_id)"
                " ORDER BY g.created_at ASC, g.object_id ASC"
            ).fetchall()
    except sqlite3.Error:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(str(row[4] or "{}"))
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        out.append(
            {
                "object_id": str(row[0]),
                "version": int(row[1]),
                "strain_id": str(row[2] or ""),
                "created_at": str(row[3] or ""),
                "payload": payload,
                "pipeline_version": str(row[5] or ""),
            }
        )
    return out


@contextmanager
def _ro_conn(db: Path, *, timeout: float = 30.0) -> Iterator[sqlite3.Connection]:
    with sqlite_session(
        db,
        timeout=timeout,
        wal=False,
        foreign_keys=False,
        row_factory=True,
        read_only=True,
    ) as conn:
        yield conn


def _result_summary_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _bind_result(  # noqa: C901
    home: Path,
    strain_id: str,
    sdir: Path,
    *,
    run_records: dict[str, dict[str, Any]],
    gom_objects: list[dict[str, Any]],
    tracked: bool,
    gom_by_strain: dict[str, list[dict[str, Any]]] | None = None,
    runs_by_task: dict[str, list[dict[str, Any]]] | None = None,
    summary_sha256: str | None = None,
    summary_mtime: float | None = None,
    resolved_summary: Path | None = None,
    home_resolved: Path | None = None,
    runs_root_resolved: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """把结果 summary 绑定到不可变运行/GOM 对象；无受管记录时明确标 legacy。"""
    resolved_path = resolved_summary if resolved_summary is not None else sdir.resolve()
    base_home = home_resolved if home_resolved is not None else home.resolve()
    summary_sha = (
        summary_sha256
        if summary_sha256 is not None
        else _result_summary_sha256(resolved_path)
    )
    try:
        summary_rel = str(resolved_path.relative_to(base_home))
    except (OSError, ValueError):
        summary_rel = str(resolved_path)
    mtime = (
        summary_mtime
        if summary_mtime is not None
        else resolved_path.stat().st_mtime
    )

    def legacy() -> dict[str, Any]:
        return {
            "run_id": None,
            "object_id": None,
            "object_version": None,
            "analysis_started_at": None,
            "run_manifest_sha256": "",
            "summary_path": summary_rel,
            "summary_sha256": summary_sha,
            "result_ref": {
                "kind": "legacy_summary",
                "summary_path": summary_rel,
                "summary_sha256": summary_sha,
            },
            "_mtime": mtime,
            "_started_epoch": None,
        }

    if not tracked:
        return legacy(), None

    if gom_by_strain is not None:
        candidates = gom_by_strain.get(strain_id, [])
    else:
        candidates = [
            obj
            for obj in gom_objects
            if obj.get("strain_id") == strain_id
            and isinstance(obj.get("payload"), dict)
            and obj["payload"].get("analysis_type") in (None, "sample_analysis")
        ]

    def _object_run_id(obj: dict[str, Any]) -> str:
        raw_payload = obj.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        return str(payload.get("run_id") or "")

    def _object_sort_key(obj: dict[str, Any]) -> tuple[Any, ...]:
        run_id = _object_run_id(obj)
        run_rec = run_records.get(run_id) if run_id else None
        effective = (
            str(run_rec.get("started_at") or "")
            if run_rec is not None
            else str(obj.get("created_at") or "")
        )
        return (
            _iso_epoch(effective),
            str(obj.get("created_at") or ""),
            run_id,
            str(obj.get("object_id") or ""),
            int(obj.get("version") or 0),
        )

    runs_root = (
        runs_root_resolved
        if runs_root_resolved is not None
        else (home / "results" / "runs").resolve()
    )
    task_id = ""
    try:
        rel = resolved_path.relative_to(runs_root)
        if rel.parts:
            task_id = rel.parts[0]
    except (OSError, ValueError):
        task_id = ""

    run_rec: dict[str, Any] | None = None
    obj: dict[str, Any] | None = None
    if task_id:
        if runs_by_task is not None:
            matching_runs = runs_by_task.get(task_id, [])
        else:
            matching_runs = [
                rec for rec in run_records.values() if rec.get("task_id") == task_id
            ]
        if matching_runs:
            preferred = [
                rec
                for rec in matching_runs
                if not rec.get("strain_ids") or strain_id in rec["strain_ids"]
            ]
            pool = preferred or matching_runs
            run_rec = max(
                pool,
                key=lambda rec: (
                    _iso_epoch(rec.get("started_at")),
                    str(rec.get("run_id") or ""),
                ),
            )
            run_id = str(run_rec["run_id"])
            matching_objs = [item for item in candidates if _object_run_id(item) == run_id]
            if not matching_objs:
                return None, "gom_object_missing"
            obj = max(matching_objs, key=_object_sort_key)
        else:
            # 旧布局/手工结果没有 task 运行记录时，若存在同株 GOM 对象仍可绑定
            # 最新对象；完全没有对象才判缺失。
            if not candidates:
                return None, "run_id_missing"
            obj = max(candidates, key=_object_sort_key)
            candidate_run_id = _object_run_id(obj)
            if candidate_run_id:
                run_rec = run_records.get(candidate_run_id)
    else:
        if not candidates:
            return None, "missing_run_or_gom"
        obj = max(candidates, key=_object_sort_key)
        candidate_run_id = _object_run_id(obj)
        if candidate_run_id:
            run_rec = run_records.get(candidate_run_id)

    object_id = str(obj["object_id"])
    object_version = int(obj["version"])
    run_id = str(run_rec["run_id"]) if run_rec is not None else _object_run_id(obj)
    if not run_id:
        return None, "run_id_missing"
    if run_rec is not None:
        started_at = str(run_rec.get("started_at") or "")
        run_manifest_sha = str(run_rec.get("manifest_sha256") or "")
    else:
        started_at = str(obj.get("created_at") or "")
        run_manifest_sha = ""
    return (
        {
            "run_id": run_id,
            "object_id": object_id,
            "object_version": object_version,
            "analysis_started_at": started_at,
            "run_manifest_sha256": run_manifest_sha,
            "summary_path": summary_rel,
            "summary_sha256": summary_sha,
            "result_ref": {
                "kind": "gom_run",
                "run_id": run_id,
                "object_id": object_id,
                "object_version": object_version,
                "summary_path": summary_rel,
                "summary_sha256": summary_sha,
            },
            "_mtime": mtime,
            "_started_epoch": _iso_epoch(started_at),
        },
        None,
    )


def _norm_species(text: str) -> str:
    return " ".join(str(text).replace("_", " ").split()).casefold()


_GENUS_CODE_GROUPS: dict[str, frozenset[str]] = {
    "SAL": frozenset({"SAL", "SEN", "SBO"}),
    "SHI": frozenset({"SHI", "SDY", "SFL", "SBY", "SSO"}),
}


def pathogen_matches(scope_pathogen: str, species: str, *, ipah: str = "") -> bool:
    """``scope.pathogen`` 与结果里的物种 verdict 是否匹配（v1.10.101）。

    否定 verdict（``not_*``）必须经 ``canonical_from_verdict(species, ipah)``
    分流到规范病原（E. coli / Shigella）后再比对，绝不得对原始串做子串命中
    （否则 ``not_Salmonella`` 会误命中 ``Salmonella`` 范围）。
    已注册病原按病原代码及属级分组（SAL/SHI）精确匹配；未注册自由文本保留
    大小写/下划线不敏感匹配。
    """
    needle = _norm_species(scope_pathogen)
    raw_species = str(species or "").strip()
    hay = _norm_species(raw_species)
    if not needle or not hay:
        return True
    if raw_species.casefold().startswith("not_"):
        resolved_canon = canonical_from_verdict(raw_species, ipah)
        if resolved_canon == SPECIES_UNKNOWN:
            return False
        scope_canon = canonical_from_verdict(scope_pathogen)
        return scope_canon != SPECIES_UNKNOWN and scope_canon == resolved_canon

    scope_code = resolve_species_code(scope_pathogen)
    hay_code = resolve_species_code(raw_species)
    if scope_code is not None and hay_code is not None:
        if scope_code == hay_code:
            return True
        if hay_code in _GENUS_CODE_GROUPS.get(scope_code, frozenset()):
            return True
        return scope_code in _GENUS_CODE_GROUPS.get(hay_code, frozenset())

    if needle in hay:
        return True
    hay_words = hay.split(" ")
    return len(hay_words) == 1 and needle.split(" ")[0] == hay_words[0]


def metadata_db_path(home: Path) -> Path:
    """curate 读取菌株元数据的库路径（与 ``build_candidate`` 同一口径）。

    优先 ``data/bacmap.sqlite``，缺省回退 ``data/metadata.sqlite``；不要求文件已存在
    （Web 预览据此决定是否读取元数据提示，避免为一个只读请求建库）。
    """
    data_dir = Path(home) / "data"
    preferred = data_dir / "bacmap.sqlite"
    return preferred if preferred.is_file() else data_dir / "metadata.sqlite"


def _load_feature_metadata(meta_path: Path) -> dict[str, dict[str, Any]]:
    """只读批量加载白名单流行病学特征字段（不建库、不读 D4 列、消除 N+1）。"""
    path = Path(meta_path)
    if not path.is_file():
        return {}
    try:
        with _ro_conn(path) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'strain_metadata'"
            ).fetchone()
            if has_table is None:
                return {}
            table_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(strain_metadata)").fetchall()
            }
            if "strain_id" not in table_cols:
                return {}
            selected = [col for col in FEATURE_METADATA_FIELDS if col in table_cols]
            if not selected:
                return {}
            cols_sql = ", ".join(selected)
            rows = conn.execute(
                f"SELECT strain_id, {cols_sql} FROM strain_metadata"  # noqa: S608 — 列名全部来自模块常量白名单 FEATURE_METADATA_FIELDS
            ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        sid = str(row["strain_id"] or "")
        if not sid:
            continue
        rec: dict[str, Any] = {}
        for col in selected:
            val = row[col]
            if val is not None and val != "":
                rec[col] = val
        out[sid] = rec
    return out


def build_candidate(  # noqa: C901
    home: Path,
    scope: dict[str, Any] | None = None,
    metadata_db: Path | None = None,
) -> dict[str, Any]:
    """从 results/ + strain_metadata 构建候选清单（含逐株纳入检查与排除记录）。"""
    home = Path(home)
    scope = scope or {}
    meta_path = metadata_db or metadata_db_path(home)
    isolate_of = _isolate_map(home)
    input_modes = _input_modes(home)
    tracked = (home / "gom.sqlite").is_file() or (home / "runs.sqlite").is_file()
    run_records = _load_run_records(home) if tracked else {}
    gom_objects = _load_analysis_objects(home) if tracked else []
    gom_by_strain: dict[str, list[dict[str, Any]]] = {}
    for obj in gom_objects:
        payload = obj.get("payload")
        if isinstance(payload, dict) and payload.get("analysis_type") in (
            None,
            "sample_analysis",
        ):
            sid_key = str(obj.get("strain_id") or "")
            if sid_key:
                gom_by_strain.setdefault(sid_key, []).append(obj)
    runs_by_task: dict[str, list[dict[str, Any]]] = {}
    for rec in run_records.values():
        tid = str(rec.get("task_id") or "")
        if tid:
            runs_by_task.setdefault(tid, []).append(rec)
    feature_meta = _load_feature_metadata(meta_path)

    groups: dict[str, list[dict[str, Any]]] = {}
    excluded: list[dict[str, str]] = []
    # 样本 ID 任意（samples.tsv 与 MCP 白名单 [A-Za-z0-9._-]+ 均不限于 SAM-*）；
    # 与 bio_list_samples / Web 的 results 扫描口径一致（*/report/*_summary.json）。
    home_resolved = home.resolve()
    results_root = (home / "results").resolve()
    runs_root_resolved = (home / "results" / "runs").resolve()
    for sdir in sorted((home / "results").glob("*/report/*_summary.json")):
        strain_id = sdir.parent.parent.name
        if sdir.name != f"{strain_id}_summary.json":
            continue  # 报告目录里遗留的旧名 summary 不得被当成另一份数据集
        isolate = isolate_of.get(strain_id, strain_id)
        if scope.get("strains") and not (
            strain_id in scope["strains"] or isolate in scope["strains"]
        ):
            continue
        try:
            resolved_summary = sdir.resolve()
            in_results = resolved_summary.is_relative_to(results_root)
        except OSError:
            in_results = False
        if sdir.is_symlink() or sdir.parent.is_symlink() or not in_results:
            excluded.append({"strain_id": strain_id, "reason": "unsafe_summary_path"})
            continue
        try:
            raw_bytes = resolved_summary.read_bytes()
            summary_mtime = resolved_summary.stat().st_mtime
            summary = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            excluded.append({"strain_id": strain_id, "reason": "malformed_summary"})
            continue
        if not isinstance(summary, dict):
            excluded.append({"strain_id": strain_id, "reason": "malformed_summary"})
            continue
        summary_sha = hashlib.sha256(raw_bytes).hexdigest()
        meta = feature_meta.get(isolate) or feature_meta.get(strain_id) or {}

        view = SummaryView.from_payload(summary)
        species = view.species_name
        raw_dec = _summary_steps(summary).get("dec")
        ipah = str(raw_dec.get("ipaH", "")) if isinstance(raw_dec, dict) else ""
        if (
            scope.get("pathogen")
            and species
            and not pathogen_matches(str(scope["pathogen"]), species, ipah=ipah)
        ):
            continue

        assembly_only = input_modes.get(strain_id) == "assembly_only"
        checks = strain_checks(
            summary, meta, assembly_only=assembly_only, species_name=species
        )
        if not all(checks.values()):
            from bacmap.core.analysis.species_modes import is_species_hard_conflict

            failed = [k for k, v in checks.items() if not v]
            sp_step = _summary_steps(summary).get("species")
            if is_species_hard_conflict(sp_step if isinstance(sp_step, dict) else None):
                failed.append("species_hard_conflict")
            excl: dict[str, str] = {"strain_id": strain_id, "reason": ",".join(failed)}
            if isolate != strain_id:
                excl["isolate_id"] = isolate
            excluded.append(excl)
            continue

        binding, binding_reason = _bind_result(
            home,
            strain_id,
            sdir,
            run_records=run_records,
            gom_objects=gom_objects,
            tracked=tracked,
            gom_by_strain=gom_by_strain,
            runs_by_task=runs_by_task,
            summary_sha256=summary_sha,
            summary_mtime=summary_mtime,
            resolved_summary=resolved_summary,
            home_resolved=home_resolved,
            runs_root_resolved=runs_root_resolved,
        )
        if binding is None:
            excluded.append(
                {
                    "strain_id": strain_id,
                    "isolate_id": isolate,
                    "reason": binding_reason or "result_binding_missing",
                }
            )
            continue

        amr_genes, virulence_genes = _summary_gene_features(summary)
        features: dict[str, Any] = {
            "species": canonical_from_verdict(species, ipah),
            "species_raw": species,
            "serotype": view.serotype,
            "mlst_st": view.mlst_st,
            "amr_genes": amr_genes,
            "virulence_genes": virulence_genes,
            "plasmids": view.plasmid_types,
        }
        for f in FEATURE_METADATA_FIELDS:
            if meta.get(f):
                features[f] = meta[f]

        entry: dict[str, Any] = {
            "strain_id": strain_id,
            "isolate_id": isolate,
            "features": features,
            "checks": checks,
            "qc": _qc_evidence(summary, assembly_only=assembly_only),
        }
        entry.update(binding)
        groups.setdefault(isolate, []).append(entry)

    explicit = scope.get("representative_dataset") or {}
    strains: list[dict[str, Any]] = []
    representative_runs: dict[str, dict[str, Any]] = {}
    superseded: list[dict[str, str]] = []
    for isolate, entries in sorted(groups.items()):
        wanted = explicit.get(isolate)
        if wanted:
            chosen = [e for e in entries if e["strain_id"] == wanted]
            if not chosen:
                excluded.append(
                    {
                        "strain_id": wanted,
                        "isolate_id": isolate,
                        "reason": "representative_dataset_missing",
                    }
                )
                continue
            pick, reason = chosen[0], "explicit"
        else:

            def _entry_sort_key(entry: dict[str, Any]) -> tuple[Any, ...]:
                started = entry.get("_started_epoch")
                if started is not None:
                    return (1, float(started), entry["strain_id"])
                return (0, float(entry.get("_mtime") or 0), entry["strain_id"])

            pick = max(entries, key=_entry_sort_key)
            reason = "latest"
        for e in entries:
            if e is not pick:
                superseded.append(
                    {"isolate_id": isolate, "dataset_id": e["strain_id"], "reason": reason}
                )
        representative_runs[isolate] = {
            "dataset_id": pick["strain_id"],
            "summary_path": pick["summary_path"],
            "summary_sha256": pick.get("summary_sha256", ""),
            "run_id": pick.get("run_id"),
            "object_id": pick.get("object_id"),
            "object_version": pick.get("object_version"),
            "reason": reason,
        }
        strains.append({k: v for k, v in pick.items() if not str(k).startswith("_")})

    # 显式代表运行里指向不存在 isolate 的条目不能静默丢弃（用户会以为已生效）。
    for isolate, wanted in explicit.items():
        if isolate not in groups:
            excluded.append(
                {
                    "isolate_id": isolate,
                    "strain_id": str(wanted),
                    "reason": "representative_isolate_missing",
                }
            )

    return {
        "schema": _CANDIDATE_SCHEMA,
        "home": str(home),
        "scope": scope,
        "strains": strains,
        "excluded": excluded,
        "representative_runs": representative_runs,
        "superseded": superseded,
        "built_at": datetime.now(UTC).isoformat(),
    }


def recheck_candidate(manifest: dict[str, Any]) -> list[str]:  # noqa: C901
    """发布前独立复核候选清单（QC 证据/纳入字段/D4 白名单/结果引用）。"""
    problems: list[str] = []
    if not isinstance(manifest, dict):
        return ["malformed_candidate"]
    raw_strains = manifest.get("strains")
    if not isinstance(raw_strains, list) or any(not isinstance(item, dict) for item in raw_strains):
        problems.append("malformed_strains")
    strains = (
        [item for item in raw_strains if isinstance(item, dict)]
        if isinstance(raw_strains, list)
        else []
    )
    if not strains:
        problems.append("empty_candidate")
    top_leaked = sorted(
        _find_nested_d4_keys({k: v for k, v in manifest.items() if k != "strains"})
    )
    if top_leaked:
        problems.append(f"d4_leak:manifest:{top_leaked}")
    v2 = manifest.get("schema") == _CANDIDATE_SCHEMA
    seen: set[str] = set()
    for rec in strains:
        raw_sid = rec.get("strain_id", "")
        sid = raw_sid.strip() if isinstance(raw_sid, str) else ""
        if not sid:
            problems.append("missing_strain_id")
        elif sid in seen:
            problems.append(f"duplicate:{sid}")
        else:
            seen.add(sid)
        features = rec.get("features")
        if not isinstance(features, dict):
            problems.append(f"malformed_features:{sid}")
            features = {}
        species = str(features.get("species", "")).strip()
        if (
            not species
            or species.casefold().startswith("not_")
            or canonical_from_verdict(species) == SPECIES_UNKNOWN
        ):
            problems.append(f"species:{sid}")
        if not _non_empty_meta_field(features.get("isolation_date")):
            problems.append(f"isolation_date:{sid}")
        if not _non_empty_meta_field(features.get("sample_source")):
            problems.append(f"sample_source:{sid}")
        if not (
            _non_empty_meta_field(features.get("province"))
            or _non_empty_meta_field(features.get("city"))
        ):
            problems.append(f"region:{sid}")
        leaked = sorted(_find_nested_d4_keys(rec))
        if leaked:
            problems.append(f"d4_leak:{sid}:{leaked}")
        unexpected = sorted(
            str(key)
            for key in features
            if str(key) not in _ALLOWED_FEATURE_KEYS
            and str(key).strip().lower() not in _D4_KEYS_FOLD
        )
        if unexpected:
            problems.append(f"unexpected_feature_key:{sid}:{unexpected}")
        checks = rec.get("checks")
        if isinstance(checks, dict):
            for key in ("analysis_ok", "qc_ok", "metadata_ok"):
                if key in checks and checks.get(key) is not True:
                    problems.append(f"check:{sid}:{key}")
        qc = rec.get("qc")
        if not isinstance(qc, dict):
            problems.append(f"qc_ok:{sid}:missing")
        else:
            source = str(qc.get("source") or "")
            if qc.get("ok") is not True or str(qc.get("status") or "") != "passed":
                problems.append(f"qc_ok:{sid}")
            if source not in {"reads", "assembly_only"}:
                problems.append(f"qc_ok:{sid}:source")
            elif source == "reads":
                passed = qc.get("passed_filter_reads")
                total = qc.get("total_reads")
                if passed is not None:
                    reads_ok = (
                        isinstance(passed, int)
                        and not isinstance(passed, bool)
                        and passed > 0
                    )
                else:
                    reads_ok = (
                        isinstance(total, int)
                        and not isinstance(total, bool)
                        and total > 0
                    )
                if not reads_ok:
                    problems.append(f"qc_ok:{sid}:reads")
        if v2:
            result_ref = rec.get("result_ref")
            sha = (
                str(result_ref.get("summary_sha256") or "") if isinstance(result_ref, dict) else ""
            )
            if (
                not isinstance(result_ref, dict)
                or len(sha) != 64
                or any(c not in "0123456789abcdef" for c in sha.lower())
            ):
                problems.append(f"result_ref:{sid}")
            else:
                kind = str(result_ref.get("kind") or "")
                if kind == "gom_run":
                    if not (rec.get("run_id") and rec.get("object_id")):
                        problems.append(f"result_binding:{sid}")
                elif kind != "legacy_summary":
                    problems.append(f"result_ref:{sid}")
    return problems


def compute_stats(candidate: dict[str, Any]) -> dict[str, Any]:
    """按 病原 × 年份 × 省份 × 来源 聚合。"""
    stats: dict[str, int] = {}
    for rec in candidate.get("strains", []):
        f = rec.get("features") if isinstance(rec, dict) else {}
        if not isinstance(f, dict):
            f = {}
        year = str(f.get("isolation_date") or "")[:4] or "unknown"
        key = "|".join(
            (
                str(f.get("species") or "?"),
                year,
                str(f.get("province") or "?"),
                str(f.get("sample_source") or "?"),
            )
        )
        stats[key] = stats.get(key, 0) + 1
    return {
        "n_strains": len(candidate.get("strains", [])),
        "n_excluded": len(candidate.get("excluded", [])),
        "by_species_year_region_source": stats,
    }


# baseline.sqlite 的 schema 迁移（ADR-13，v1.5.2）；只追加。
BASELINE_MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline: candidates + releases", (CANDIDATES_DDL, RELEASES_DDL)),
    Migration(
        2,
        "baseline: source_task_id idempotency",
        (
            "ALTER TABLE baseline_releases ADD COLUMN source_task_id TEXT",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_baseline_releases_source_task_id"
            " ON baseline_releases(source_task_id) WHERE source_task_id IS NOT NULL",
        ),
    ),
)


@contextmanager
def _conn(db_path: Path, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """sqlite3 的 with 块只提交事务不关闭连接——必须显式 close。"""
    migrate(Path(db_path), BASELINE_MIGRATIONS)
    with sqlite_session(
        db_path,
        timeout=30.0,
        wal=True,
        foreign_keys=True,
        isolation_level=None if immediate else "DEFERRED",
        row_factory=True,
    ) as conn:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        else:
            with conn:
                yield conn


def save_candidate(db_path: Path, task_id: str, manifest: dict, gate: dict) -> None:
    with _conn(db_path) as conn:
        # manifest 必须按原样持久化：调用方可能把 gate 绑定到 manifest 内容哈希，
        # 擅自注入/改写字段会导致合法候选哈希不匹配。
        manifest_json = json.dumps(manifest, ensure_ascii=False)
        gate_json = json.dumps(gate, ensure_ascii=False)
        conn.execute(
            "INSERT OR REPLACE INTO baseline_candidates"
            " (task_id, manifest_json, gate_json, created_at) VALUES (?,?,?,?)",
            (task_id, manifest_json, gate_json, datetime.now(UTC).isoformat()),
        )


def load_candidate(db_path: Path, task_id: str) -> dict | None:
    with _conn(db_path) as conn:
        row = conn.execute(
            "SELECT manifest_json, gate_json FROM baseline_candidates WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "manifest": json.loads(row["manifest_json"]),
        "gate": json.loads(row["gate_json"]),
    }


def _stored_candidate_gate_problem(db_path: Path, manifest: dict[str, Any]) -> str | None:
    db = Path(db_path)
    if not db.is_file():
        return None
    try:
        current = json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None
    try:
        with sqlite_session(
            db,
            timeout=30.0,
            wal=False,
            foreign_keys=False,
            row_factory=False,
            read_only=True,
        ) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'baseline_candidates'"
            ).fetchone()
            if exists is None:
                return None
            rows = conn.execute(
                "SELECT task_id, manifest_json, gate_json FROM baseline_candidates"
            ).fetchall()
    except sqlite3.Error:
        return None
    for task_id, raw_manifest, raw_gate in rows:
        try:
            stored_manifest = json.loads(str(raw_manifest or "{}"))
            stored_gate = json.loads(str(raw_gate or "{}"))
        except (TypeError, ValueError):
            continue
        try:
            encoded = json.dumps(
                stored_manifest,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError):
            continue
        if encoded != current:
            continue
        verdict = (
            str(stored_gate.get("verdict") or "").strip().lower()
            if isinstance(stored_gate, dict)
            else ""
        )
        if verdict != "pass":
            return f"baseline candidate gate did not pass ({verdict or 'missing'}, task {task_id})"
    return None


def _canonical_manifest_digest(manifest: dict[str, Any]) -> str:
    payload = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def publish_candidate(db_path: Path, task_id: str, created_by: str, signature: str) -> int:
    """按 task_id 复核已保存候选 gate/哈希后发布（供任务/服务层统一调用）。"""
    cand = load_candidate(db_path, task_id)
    if cand is None:
        raise ValueError(f"candidate manifest missing for task {task_id!r}")
    manifest = cand.get("manifest")
    gate = cand.get("gate")
    if not isinstance(manifest, dict) or not isinstance(gate, dict):
        raise ValueError("candidate manifest/gate malformed; cannot publish")
    verdict = str(gate.get("verdict") or "").strip().lower()
    if verdict != "pass":
        raise ValueError(f"baseline candidate gate did not pass: {verdict or 'missing'}")
    recorded = str(gate.get("manifest_sha256") or "")
    if recorded and recorded != _canonical_manifest_digest(manifest):
        raise ValueError("candidate manifest hash does not match the hash bound at gate evaluation")
    return publish(db_path, manifest, created_by, signature, gate=gate, source_task_id=task_id)


def publish(
    db_path: Path,
    manifest: dict,
    created_by: str,
    signature: str,
    *,
    gate: dict[str, Any] | None = None,
    source_task_id: str = "",
) -> int:
    """写入新发布版本（INSERT-ONLY）。返回版本号。父版本记入 parent_version（ADR-19）。

    发布前重新校验候选 QC/字段/引用与保存的 gate verdict；拒绝任何失败候选
    （不信任调用方/持久化候选中的旧结论）。``source_task_id`` 非空时按任务
    幂等（重复/崩溃重试返回同一版本；同一来源不同 manifest 视为冲突）。
    """
    if not isinstance(created_by, str) or not created_by.strip():
        raise ValueError("baseline publish requires non-empty created_by")
    if not isinstance(signature, str) or not signature.strip():
        raise ValueError("baseline publish requires non-empty signature")
    problems = recheck_candidate(manifest)
    if problems:
        raise ValueError("baseline candidate rejected: " + "; ".join(problems[:10]))
    gate_obj: Any = gate
    if gate_obj is None and isinstance(manifest, dict) and "gate" in manifest:
        gate_obj = manifest.get("gate")
    if gate_obj is not None or (isinstance(manifest, dict) and "gate" in manifest):
        if not isinstance(gate_obj, dict):
            raise ValueError("baseline candidate gate is missing or malformed")
        verdict = str(gate_obj.get("verdict") or "").strip().lower()
        if verdict != "pass":
            raise ValueError(f"baseline candidate gate did not pass: {verdict or 'missing'}")
        recorded = str(gate_obj.get("manifest_sha256") or "")
        if recorded and recorded != _canonical_manifest_digest(manifest):
            raise ValueError(
                "candidate manifest hash does not match the hash bound at gate evaluation"
            )
    elif isinstance(manifest, dict):
        # 兼容调用方只把 gate 单独存进 baseline_candidates 的路径：若该库中
        # 存在与当前 manifest 完全一致的已保存候选，仍复核其 gate verdict。
        stored_problem = _stored_candidate_gate_problem(db_path, manifest)
        if stored_problem:
            raise ValueError(stored_problem)
    stats = compute_stats(manifest)
    source = str(source_task_id or "").strip()
    with _conn(db_path, immediate=True) as conn:
        if source:
            existing = conn.execute(
                "SELECT version, manifest_json FROM baseline_releases WHERE source_task_id = ?",
                (source,),
            ).fetchone()
            if existing is not None:
                try:
                    stored = json.loads(str(existing["manifest_json"] or "{}"))
                except ValueError:
                    stored = None
                if not isinstance(stored, dict) or _canonical_manifest_digest(
                    stored
                ) != _canonical_manifest_digest(manifest):
                    raise ValueError(
                        f"baseline release for task {source!r} already exists with"
                        " different content"
                    )
                return int(existing["version"])
        prev = conn.execute("SELECT MAX(version) AS v FROM baseline_releases").fetchone()
        parent = int(prev["v"]) if prev is not None and prev["v"] is not None else None
        cur = conn.execute(
            "INSERT INTO baseline_releases (created_at, created_by, signature, n_strains,"
            " scope_json, manifest_json, stats_json, parent_version, source_task_id)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                datetime.now(UTC).isoformat(),
                created_by,
                signature,
                stats["n_strains"],
                json.dumps(manifest.get("scope", {}), ensure_ascii=False),
                json.dumps(manifest, ensure_ascii=False),
                json.dumps(stats, ensure_ascii=False),
                parent,
                source or None,
            ),
        )
        return int(cur.lastrowid or 0)


def get_release(db_path: Path, version: int) -> dict | None:
    with _conn(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM baseline_releases WHERE version = ?", (version,)
        ).fetchone()
    return dict(row) if row else None


def _loads_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def release_summary(row: dict[str, Any]) -> dict[str, Any]:
    """发布行 → 对外摘要（v1.10.102）。

    **不包含 ``signature``**：审批签名是凭证（审批表单按口令录入），不进 Web/CLI 输出；
    发布人用 ``created_by`` 表示。``scope`` / ``stats`` 从 JSON 列解析为字典。
    """
    stats = _loads_dict(row.get("stats_json"))
    parent = row.get("parent_version")
    return {
        "version": int(row.get("version") or 0),
        "created_at": str(row.get("created_at") or ""),
        "created_by": str(row.get("created_by") or ""),
        "status": str(row.get("status") or "published"),
        "n_strains": int(row.get("n_strains") or 0),
        "n_excluded": int(stats.get("n_excluded") or 0),
        "scope": _loads_dict(row.get("scope_json")),
        "parent_version": int(parent) if parent is not None else None,
        "source_task_id": str(row.get("source_task_id") or "") or None,
    }


def list_releases(db_path: Path) -> list[dict[str, Any]]:
    """全部发布版本的摘要（按版本升序；不含签名与 manifest 正文）。"""
    with _conn(db_path) as conn:
        rows = conn.execute(
            "SELECT version, created_at, created_by, n_strains, status, scope_json,"
            " stats_json, parent_version, source_task_id"
            " FROM baseline_releases ORDER BY version"
        ).fetchall()
    return [release_summary(dict(r)) for r in rows]


def get_release_view(db_path: Path, version: int) -> dict[str, Any] | None:
    """单个发布版本的对外视图原料（v1.10.102）：摘要 + manifest + 聚合统计 + manifest 哈希。

    不含签名。调用方（Web/CLI）把 ``manifest`` 交给共享的 ``candidate_view`` 渲染，
    与提交前预览/审批页同一形状。
    """
    row = get_release(db_path, version)
    if row is None:
        return None
    manifest = _loads_dict(row.get("manifest_json"))
    return {
        "release": release_summary(row),
        "manifest": manifest,
        "stats": _loads_dict(row.get("stats_json")),
        "manifest_sha256": _canonical_manifest_digest(manifest),
    }
