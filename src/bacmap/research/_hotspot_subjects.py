"""Read-only SQLite prefiltering and subject assembly for research hotspot evaluation."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from bacmap.research._hotspot_dsl import (
    FIELD_REGISTRY,
    MAX_PREVIEW,
    QueryCondition,
    QueryDSL,
    QueryOp,
    QuerySubject,
    _text,
    evaluate_dsl,
    validate_dsl,
)


def _chunks(values: list[str], size: int = 800) -> Iterator[list[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _safe_ascii_needle(value: Any) -> str | None:
    """若规范化后的值只含可打印 ASCII，则返回它；否则返回 None（跳过预筛）。"""
    normalized = _text(value)
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in normalized):
        return None
    return normalized


def _non_ascii_fallback(expression: str) -> str:
    # 任何包含控制字符/非 ASCII 的行都可能是 Python casefold/trim 后的命中，
    # 必须无条件作为候选保留；仅纯 ASCII 行才可用 SQLite 的 TRIM/LOWER 等价判断。
    return f"COALESCE({expression},'') GLOB '*[^ -~]*'"


def _prefilter(dsl: QueryDSL) -> tuple[str, list[Any]]:
    """对索引字段做 SQL 预筛（只是优化；最终仍由 Python 求值器判定）。

    预筛谓词必须严格是 Python 求值器命中集的超集：仅对可打印 ASCII 查询值
    启用，并对含非 ASCII/控制字符的存储行无条件放行（Python casefold/strip
    与 SQLite 的 LOWER/TRIM 并不完全等价）。
    """
    clauses: list[str] = []
    params: list[Any] = []
    for condition in dsl.all:
        spec = FIELD_REGISTRY[condition.field]
        if spec.source != "index" or condition.op is QueryOp.EXISTS:
            continue
        if condition.field in {"amr_gene", "plasmid"}:
            list_clauses, list_params = _list_prefilter(condition)
            clauses.extend(list_clauses)
            params.extend(list_params)
            continue
        if spec.kind in {"date", "number"}:
            # Python 按日期精度区间 / float 解析比较；SQL 文本比较不是超集。
            continue
        column = spec.column
        col_expr = f"g.{column}"
        fallback = _non_ascii_fallback(col_expr)
        sql_col = f"LOWER(TRIM(COALESCE({col_expr},'')))"
        if condition.op is QueryOp.EQ and not isinstance(
            condition.value, (list, dict)
        ):
            needle = _safe_ascii_needle(condition.value)
            if needle is None:
                continue
            clauses.append(f"({sql_col} = ? OR {fallback})")
            params.append(needle)
        elif condition.op is QueryOp.IN and isinstance(condition.value, list):
            needles: list[str] = []
            safe = True
            for item in condition.value:
                needle = _safe_ascii_needle(item)
                if needle is None:
                    safe = False
                    break
                needles.append(needle)
            if not safe or not needles:
                continue
            placeholders = ",".join("?" for _ in needles)
            clauses.append(f"({sql_col} IN ({placeholders}) OR {fallback})")
            params.extend(needles)
        elif condition.op is QueryOp.CONTAINS:
            needle = _safe_ascii_needle(condition.value)
            if needle is None:
                continue
            clauses.append(f"(INSTR({sql_col}, ?) > 0 OR {fallback})")
            params.append(needle)
    return (" AND ".join(clauses), params)


def _list_prefilter(condition: QueryCondition) -> tuple[list[str], list[Any]]:
    """基因列表的保守 SQL 预筛；质粒 JSON 文本（含转义/Unicode）不做预筛。"""
    if condition.field == "plasmid":
        # plasmid_types 是 ensure_ascii JSON 文本，SQL 子串会被 \\uXXXX 与转义
        # 引号破坏；N<=100 的受控 DSL 由 Python json.loads 后判断。
        return [], []
    values = condition.value if isinstance(condition.value, list) else []
    needles: list[str] = []
    safe = True
    for value in values:
        needle = _safe_ascii_needle(value)
        if needle is None:
            safe = False
            break
        needles.append(needle)
    gene_expr = "ag.gene_name"
    fallback = _non_ascii_fallback(gene_expr)
    match_sql = f"(INSTR(LOWER(TRIM(COALESCE({gene_expr},''))), ?) > 0 OR {fallback})"

    def _exists(needle: str) -> tuple[str, list[Any]]:
        return (
            "EXISTS (SELECT 1 FROM strain_amr_genes ag"  # noqa: S608 — 常量片段 + ? 占位符
            " WHERE ag.strain_id = g.strain_id"
            f" AND {match_sql})",
            [needle],
        )

    clauses: list[str] = []
    params: list[Any] = []
    if condition.op is QueryOp.CONTAINS_NONE:
        if not safe or not needles:
            return [], []
        # NOT EXISTS 内部必须使用保守子集（排除非 ASCII 基因行），避免德摩根反转误删命中。
        strict_match_sql = (
            f"(INSTR(LOWER(TRIM(COALESCE({gene_expr},''))), ?) > 0 AND NOT ({fallback}))"
        )
        parts = " OR ".join(strict_match_sql for _ in needles)
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM strain_amr_genes ag"  # noqa: S608 — 常量片段 + ? 占位符
            " WHERE ag.strain_id = g.strain_id"
            f" AND ({parts}))"
        )
        params.extend(needles)
        return clauses, params
    if condition.op is QueryOp.CONTAINS_ANY:
        # 任一 needle 无法安全预筛时整体跳过（否则可能误删命中）。
        if not safe or not needles:
            return [], []
        parts = " OR ".join(match_sql for _ in needles)
        clauses.append(
            "EXISTS (SELECT 1 FROM strain_amr_genes ag"  # noqa: S608 — 常量片段 + ? 占位符
            " WHERE ag.strain_id = g.strain_id"
            f" AND ({parts}))"
        )
        params.extend(needles)
        return clauses, params
    # CONTAINS_ALL：每个 value 独立要求存在一行；不可安全预筛的 needle 略过。
    for needle in needles:
        clause, clause_params = _exists(needle)
        clauses.append(clause)
        params.extend(clause_params)
    return clauses, params


def _is_missing_table_error(exc: sqlite3.Error) -> bool:
    return "no such table" in str(exc).lower()


def _build_index_clauses(
    *,
    dsl: QueryDSL | None,
    strain_ids: list[str] | None,
    after_strain_id: str | None,
    limit: int | None,
) -> tuple[list[str], list[Any], str]:
    clauses: list[str] = []
    params: list[Any] = []
    if dsl is not None:
        where, where_params = _prefilter(dsl)
        if where:
            clauses.append(where)
            params.extend(where_params)
    if strain_ids is not None:
        placeholders = ",".join("?" for _ in strain_ids)
        clauses.append(f"g.strain_id IN ({placeholders})")
        params.extend(strain_ids)
    if after_strain_id is not None:
        clauses.append("g.strain_id > ?")
        params.append(after_strain_id)
    limit_sql = ""
    if limit is not None:
        limit_sql = " LIMIT ?"
        params.append(max(1, int(limit)))
    return clauses, params, limit_sql


def _read_index_rows(
    home: Path,
    *,
    dsl: QueryDSL | None = None,
    strain_ids: list[str] | None = None,
    after_strain_id: str | None = None,
    limit: int | None = None,
    order_by_strain_id: bool = False,
) -> list[sqlite3.Row]:
    if strain_ids is not None:
        strain_ids = list(dict.fromkeys(strain_ids))
        if not strain_ids:
            return []
        if len(strain_ids) > 800:
            merged: list[sqlite3.Row] = []
            for chunk in _chunks(strain_ids):
                merged.extend(_read_index_rows(home, dsl=dsl, strain_ids=chunk))
            merged.sort(key=lambda row: str(row["analysis_date"] or ""), reverse=True)
            return merged
    db = home / "gom.sqlite"
    if not db.is_file():
        return []
    clauses, params, limit_sql = _build_index_clauses(
        dsl=dsl,
        strain_ids=strain_ids,
        after_strain_id=after_strain_id,
        limit=limit,
    )
    if order_by_strain_id or after_strain_id is not None:
        order_sql = " ORDER BY g.strain_id ASC"
    else:
        order_sql = " ORDER BY g.analysis_date DESC"
    try:
        conn = sqlite3.connect(
            f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10
        )
        conn.row_factory = sqlite3.Row
        try:
            cols = {
                str(r[1])
                for r in conn.execute(
                    "PRAGMA table_info(strain_genotype_index)"
                ).fetchall()
            }
            eff_clauses = list(clauses)
            if "qc_status" in cols:
                # 红色未通过 CheckM2 质控的基因组禁止纳入热点匹配与挖掘
                eff_clauses.append("LOWER(TRIM(COALESCE(g.qc_status, ''))) != 'red'")
            eff_where = " WHERE " + " AND ".join(eff_clauses) if eff_clauses else ""
            sql = (
                "SELECT g.*,"  # noqa: S608 — where 片段只含常量与 ? 占位符
                " (SELECT group_concat(ag.gene_name, '|') FROM strain_amr_genes ag"
                "  WHERE ag.strain_id = g.strain_id) AS amr_gene_list"
                " FROM strain_genotype_index g"
                + eff_where
                + order_sql
                + limit_sql
            )
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if _is_missing_table_error(exc):
            return []
        raise


def _load_strain_metadata_chunk(
    conn: sqlite3.Connection,
    chunk: list[str],
    specimen_ids: dict[str, str],
    strains_by_specimen: dict[str, list[str]],
    metadata: dict[str, dict[str, Any]],
) -> None:
    placeholders = ",".join("?" for _ in chunk)
    try:
        rows = conn.execute(
            "SELECT * FROM strain_metadata"  # noqa: S608
            f" WHERE strain_id IN ({placeholders})",
            chunk,
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if not _is_missing_table_error(exc):
            raise
        rows = []
    for row in rows:
        metadata[str(row["strain_id"])] = {
            key: row[key]
            for key in row.keys()  # noqa: SIM118 — sqlite3.Row 迭代的是值
            if key not in {"strain_id", "created_at", "updated_at"}
            and row[key] not in (None, "")
        }
    specimen_chunk = list(
        dict.fromkeys(
            specimen_ids[strain_id]
            for strain_id in chunk
            if specimen_ids.get(strain_id)
        )
    )
    for chunk_s in _chunks(specimen_chunk):
        placeholders_s = ",".join("?" for _ in chunk_s)
        try:
            rows_s = conn.execute(
                "SELECT specimen_id, data_json FROM specimen_metadata"  # noqa: S608
                f" WHERE specimen_id IN ({placeholders_s})",
                chunk_s,
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_missing_table_error(exc):
                raise
            rows_s = []
        chunk_set = set(chunk)
        for row_s in rows_s:
            try:
                data = json.loads(str(row_s["data_json"] or "{}"))
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            specimen_id = str(row_s["specimen_id"])
            for strain_id in strains_by_specimen.get(specimen_id, []):
                if strain_id not in chunk_set:
                    continue
                target = metadata.setdefault(strain_id, {})
                target.update(
                    {k: v for k, v in data.items() if v not in (None, "")}
                )


def _lab_target_strains(
    row: sqlite3.Row,
    strain_set: set[str],
    strains_by_specimen: dict[str, list[str]],
    strains_by_isolate: dict[str, list[str]],
) -> set[str]:
    subject_type = str(row["subject_type"] or "")
    subject_id = str(row["subject_id"] or "")
    targets: set[str] = set()
    if subject_type == "specimen":
        targets.update(
            sid
            for sid in strains_by_specimen.get(subject_id, [])
            if sid in strain_set
        )
    elif subject_type == "isolate":
        targets.update(
            sid
            for sid in strains_by_isolate.get(subject_id, [])
            if sid in strain_set
        )
        if subject_id in strain_set:
            targets.add(subject_id)
    row_strain = str(row["strain_id"] or "")
    if row_strain in strain_set:
        targets.add(row_strain)
    return targets


def _load_lab_chunk(
    conn: sqlite3.Connection,
    chunk: list[str],
    specimen_ids: dict[str, str],
    isolate_ids: dict[str, str],
    strains_by_specimen: dict[str, list[str]],
    strains_by_isolate: dict[str, list[str]],
    labs: dict[str, list[dict[str, str]]],
) -> None:
    placeholders = ",".join("?" for _ in chunk)
    specimen_chunk = list(
        dict.fromkeys(
            specimen_ids[strain_id]
            for strain_id in chunk
            if specimen_ids.get(strain_id)
        )
    )
    isolate_chunk = list(
        dict.fromkeys(
            isolate_ids[strain_id]
            for strain_id in chunk
            if isolate_ids.get(strain_id)
        )
    )
    lab_clauses = [f"strain_id IN ({placeholders})"]
    lab_params: list[Any] = [*chunk]
    if specimen_chunk:
        placeholders_sp = ",".join("?" for _ in specimen_chunk)
        lab_clauses.append(
            "subject_type = 'specimen' AND subject_id IN"
            f" ({placeholders_sp})"
        )
        lab_params.extend(specimen_chunk)
    if isolate_chunk:
        placeholders_i = ",".join("?" for _ in isolate_chunk)
        lab_clauses.append(
            "subject_type = 'isolate' AND subject_id IN"
            f" ({placeholders_i})"
        )
        lab_params.extend(isolate_chunk)
    try:
        rows_lab = conn.execute(
            "SELECT strain_id, subject_type, subject_id, category, test_name,"  # noqa: S608
            " result, interpretation"
            " FROM lab_results WHERE ("
            + ") OR (".join(lab_clauses)
            + ") ORDER BY created_at DESC, rowid DESC",
            lab_params,
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if not _is_missing_table_error(exc):
            raise
        return
    strain_set = set(chunk)
    for row_lab in rows_lab:
        targets = _lab_target_strains(
            row_lab, strain_set, strains_by_specimen, strains_by_isolate
        )
        payload = {
            "category": str(row_lab["category"] or ""),
            "test_name": str(row_lab["test_name"] or ""),
            "result": str(row_lab["result"] or ""),
            "interpretation": str(row_lab["interpretation"] or ""),
        }
        for strain_id in targets:
            labs.setdefault(strain_id, []).append(dict(payload))


def _read_metadata(
    home: Path,
    strain_ids: list[str],
    specimen_ids: dict[str, str],
    isolate_ids: dict[str, str],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, str]]]]:
    db = home / "data" / "bacmap.sqlite"
    if not db.is_file() or not strain_ids:
        return {}, {}
    metadata: dict[str, dict[str, Any]] = {}
    labs: dict[str, list[dict[str, str]]] = {}
    strains_by_specimen: dict[str, list[str]] = {}
    for strain_id, specimen_id in specimen_ids.items():
        if specimen_id:
            strains_by_specimen.setdefault(specimen_id, []).append(strain_id)
    strains_by_isolate: dict[str, list[str]] = {}
    for strain_id, isolate_id in isolate_ids.items():
        if isolate_id:
            strains_by_isolate.setdefault(isolate_id, []).append(strain_id)
    try:
        conn = sqlite3.connect(
            f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10
        )
        conn.row_factory = sqlite3.Row
        try:
            # 300 strains => at most 900 bind variables across strain/specimen/isolate
            # clauses in _load_lab_chunk (< SQLITE_MAX_VARIABLE_NUMBER=999).
            for chunk in _chunks(list(dict.fromkeys(strain_ids)), 300):
                _load_strain_metadata_chunk(
                    conn, chunk, specimen_ids, strains_by_specimen, metadata
                )
                _load_lab_chunk(
                    conn,
                    chunk,
                    specimen_ids,
                    isolate_ids,
                    strains_by_specimen,
                    strains_by_isolate,
                    labs,
                )
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if _is_missing_table_error(exc):
            return metadata, labs
        raise
    return metadata, labs


def _identity_ids(
    home: Path, strain_ids: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """返回 ``(strain_id -> specimen_id, strain_id -> isolate_id)``（只读）。"""
    db = home / "gom.sqlite"
    if not db.is_file() or not strain_ids:
        return {}, {}
    specimens: dict[str, str] = {}
    isolates: dict[str, str] = {}
    try:
        conn = sqlite3.connect(
            f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10
        )
        conn.row_factory = sqlite3.Row
        try:
            for chunk in _chunks(strain_ids):
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT strain_id, specimen_id, isolate_id"  # noqa: S608
                    " FROM strain_genotype_index"
                    f" WHERE strain_id IN ({placeholders})",
                    chunk,
                ):
                    strain_id = str(row["strain_id"])
                    specimens[strain_id] = str(row["specimen_id"] or "")
                    isolates[strain_id] = str(row["isolate_id"] or "")
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if _is_missing_table_error(exc):
            return {}, {}
        raise
    return specimens, isolates


def _subjects_from_rows(
    home: Path,
    rows: list[sqlite3.Row],
    *,
    include_metadata: bool = True,
    read_metadata_fn: Callable[
        [Path, list[str], dict[str, str], dict[str, str]],
        tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, str]]]],
    ] = _read_metadata,
    identity_ids_fn: Callable[
        [Path, list[str]], tuple[dict[str, str], dict[str, str]]
    ] = _identity_ids,
) -> list[QuerySubject]:
    if not rows:
        return []
    ids = [str(row["strain_id"]) for row in rows]
    sample_keys = set(rows[0].keys())
    if "specimen_id" in sample_keys and "isolate_id" in sample_keys:
        specimen_ids = {
            str(row["strain_id"]): str(row["specimen_id"] or "") for row in rows
        }
        isolate_ids = {
            str(row["strain_id"]): str(row["isolate_id"] or "") for row in rows
        }
    else:
        specimen_ids, isolate_ids = identity_ids_fn(home, ids)
    if include_metadata:
        metadata, labs = read_metadata_fn(home, ids, specimen_ids, isolate_ids)
    else:
        metadata, labs = {}, {}
    subjects: list[QuerySubject] = []
    for row in rows:
        strain_id = str(row["strain_id"])
        genes = str(row["amr_gene_list"] or "")
        plasmid_raw = str(row["plasmid_types"] or "[]")
        try:
            plasmid_items = [
                str(item) for item in json.loads(plasmid_raw) if str(item).strip()
            ]
        except ValueError:
            plasmid_items = [item for item in plasmid_raw.split("|") if item]
        # 同一 test_name 以最新行（created_at DESC, rowid DESC）为准，与
        # stats.load_lab_phenotypes 的最新结果优先规则保持一致。
        seen_tests: set[str] = set()
        subject_labs: list[dict[str, str]] = []
        for row_lab in labs.get(strain_id, []):
            test_key = str(row_lab.get("test_name") or "").strip().casefold()
            if test_key and test_key in seen_tests:
                continue
            if test_key:
                seen_tests.add(test_key)
            subject_labs.append(dict(row_lab))
        subjects.append(
            QuerySubject(
                strain_id=strain_id,
                species=str(row["species"] or ""),
                organism=str(row["organism"] or ""),
                serotype=str(row["serotype"] or ""),
                mlst_scheme=str(row["mlst_scheme"] or ""),
                mlst_st=str(row["mlst_st"] or ""),
                plasmid_types=list(dict.fromkeys(plasmid_items)),
                amr_genes=list(
                    dict.fromkeys(item for item in genes.split("|") if item)
                ),
                analysis_date=str(row["analysis_date"] or ""),
                genome_size=row["genome_size"],
                contigs=row["contigs"],
                gc_pct=row["gc_pct"],
                n_card=row["n_card"],
                n_vfdb=row["n_vfdb"],
                n_plasmid=row["n_plasmid"],
                object_id=str(row["object_id"] or ""),
                specimen_id=specimen_ids.get(strain_id, "")
                or str(row["specimen_id"] or ""),
                isolate_id=str(row["isolate_id"] or ""),
                metadata=metadata.get(strain_id, {}),
                labs=subject_labs,
            )
        )
    return subjects


def load_subjects(
    home: Path | str,
    *,
    dsl: QueryDSL | None = None,
    strain_ids: list[str] | None = None,
    limit: int | None = None,
    include_metadata: bool = True,
    read_metadata_fn: Callable[
        [Path, list[str], dict[str, str], dict[str, str]],
        tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, str]]]],
    ] = _read_metadata,
    identity_ids_fn: Callable[
        [Path, list[str]], tuple[dict[str, str], dict[str, str]]
    ] = _identity_ids,
) -> list[QuerySubject]:
    home = Path(home)
    rows = _read_index_rows(home, dsl=dsl, strain_ids=strain_ids)
    if limit is not None:
        rows = rows[: max(0, limit)]
    return _subjects_from_rows(
        home,
        rows,
        include_metadata=include_metadata,
        read_metadata_fn=read_metadata_fn,
        identity_ids_fn=identity_ids_fn,
    )


def _load_subject_page(
    home: Path,
    dsl: QueryDSL,
    *,
    after_strain_id: str | None,
    limit: int,
    read_metadata_fn: Callable[
        [Path, list[str], dict[str, str], dict[str, str]],
        tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, str]]]],
    ] = _read_metadata,
    identity_ids_fn: Callable[
        [Path, list[str]], tuple[dict[str, str], dict[str, str]]
    ] = _identity_ids,
) -> list[QuerySubject]:
    """按 strain_id keyset 分页加载求值对象（确定性遍历全量索引）。"""
    rows = _read_index_rows(
        home,
        dsl=dsl,
        after_strain_id=after_strain_id,
        limit=max(1, limit),
        order_by_strain_id=True,
    )
    return _subjects_from_rows(
        home,
        rows,
        read_metadata_fn=read_metadata_fn,
        identity_ids_fn=identity_ids_fn,
    )


def preview_query(
    home: Path | str,
    dsl: QueryDSL | dict[str, Any],
    *,
    limit: int = MAX_PREVIEW,
    load_subjects_fn: Callable[..., list[QuerySubject]] = load_subjects,
) -> dict[str, Any]:
    parsed = validate_dsl(dsl)
    subjects = load_subjects_fn(home, dsl=parsed)
    matched = [subject for subject in subjects if evaluate_dsl(subject, parsed)]
    fields = sorted({c.field for c in [*parsed.all, *parsed.any]})
    return {
        "count": len(matched),
        "scanned": len(subjects),
        "truncated": False,
        "fields": fields,
        "items": [subject.summary() for subject in matched[: max(1, limit)]],
        "warnings": [],
    }
