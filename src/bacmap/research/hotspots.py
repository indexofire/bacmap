"""研究热点与查询器（v1.10.75，P1-P3）。

一个热点是一个持续关注的研究问题；热点下挂 1..N 个查询器。查询器只接受
**受控 DSL**（字段白名单 + 操作符白名单），由本模块的确定性求值器执行——
AI 只负责把自然语言翻译成 DSL，不执行 SQL、不运行任意代码。

增量语义：查询器创建时对历史数据做一次 backfill；此后 analyze/reanalyze/record
任务成功时，后台 watcher 只对本次涉及的菌株重新求值，命中去重后追加到
``research_query_matches``，并更新热点的未读计数。
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bacmap.research.store import RESEARCH_MIGRATIONS, research_db_path
from bacmap.store.migrations import migrate

MAX_CONDITIONS = 32
MAX_VALUES = 100
MAX_VALUE_LENGTH = 200
MAX_PREVIEW = 20
MAX_BACKFILL = 5000


class QueryValidationError(ValueError):
    """DSL 不在白名单内（字段/操作符/取值）。"""


class HotspotStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class QueryOp(StrEnum):
    EQ = "eq"
    NE = "ne"
    IN = "in"
    NOT_IN = "not_in"
    CONTAINS = "contains"
    CONTAINS_ANY = "contains_any"
    CONTAINS_ALL = "contains_all"
    CONTAINS_NONE = "contains_none"
    GTE = "gte"
    LTE = "lte"
    EXISTS = "exists"


class QueryCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, max_length=64)
    op: QueryOp
    value: Any = None


class QueryDSL(BaseModel):
    """两级布尔表达式：``all`` 内 AND，``any`` 内 OR，两组之间再 AND。"""

    model_config = ConfigDict(extra="forbid")

    all: list[QueryCondition] = Field(default_factory=list, max_length=MAX_CONDITIONS)
    any: list[QueryCondition] = Field(default_factory=list, max_length=MAX_CONDITIONS)

    @model_validator(mode="after")
    def _non_empty(self) -> QueryDSL:
        if not self.all and not self.any:
            raise ValueError("query must contain at least one condition")
        return self


@dataclass(frozen=True)
class FieldSpec:
    key: str
    label: str
    kind: Literal["text", "list", "date", "number", "lab"]
    ops: frozenset[QueryOp]
    source: Literal["index", "metadata", "lab"]

    @property
    def column(self) -> str:
        return _INDEX_COLUMNS.get(self.key, self.key)


_INDEX_COLUMNS = {
    "species": "species",
    "organism": "organism",
    "serotype": "serotype",
    "mlst_scheme": "mlst_scheme",
    "mlst_st": "mlst_st",
    "analysis_date": "analysis_date",
    "genome_size": "genome_size",
    "contigs": "contigs",
    "gc_pct": "gc_pct",
    "n_card": "n_card",
    "n_vfdb": "n_vfdb",
    "n_plasmid": "n_plasmid",
}

_TEXT_OPS = frozenset(
    {QueryOp.EQ, QueryOp.NE, QueryOp.IN, QueryOp.NOT_IN, QueryOp.CONTAINS,
     QueryOp.EXISTS}
)
_LIST_OPS = frozenset(
    {QueryOp.CONTAINS_ANY, QueryOp.CONTAINS_ALL, QueryOp.CONTAINS_NONE,
     QueryOp.EXISTS}
)
_DATE_OPS = frozenset(
    {QueryOp.EQ, QueryOp.NE, QueryOp.GTE, QueryOp.LTE, QueryOp.IN,
     QueryOp.NOT_IN, QueryOp.EXISTS}
)
_NUMBER_OPS = _DATE_OPS

FIELD_REGISTRY: dict[str, FieldSpec] = {
    "species": FieldSpec("species", "物种", "text", _TEXT_OPS, "index"),
    "organism": FieldSpec("organism", "物种（原始）", "text", _TEXT_OPS, "index"),
    "serotype": FieldSpec("serotype", "血清型", "text", _TEXT_OPS, "index"),
    "mlst_scheme": FieldSpec("mlst_scheme", "MLST 方案", "text", _TEXT_OPS, "index"),
    "mlst_st": FieldSpec("mlst_st", "MLST ST", "text", _TEXT_OPS, "index"),
    "amr_gene": FieldSpec("amr_gene", "耐药基因", "list", _LIST_OPS, "index"),
    "plasmid": FieldSpec("plasmid", "质粒复制子", "list", _LIST_OPS, "index"),
    "analysis_date": FieldSpec("analysis_date", "分析日期", "date", _DATE_OPS, "index"),
    "genome_size": FieldSpec("genome_size", "基因组大小", "number", _NUMBER_OPS, "index"),
    "contigs": FieldSpec("contigs", "contig 数", "number", _NUMBER_OPS, "index"),
    "gc_pct": FieldSpec("gc_pct", "GC 含量", "number", _NUMBER_OPS, "index"),
    "n_card": FieldSpec("n_card", "CARD 命中数", "number", _NUMBER_OPS, "index"),
    "n_vfdb": FieldSpec("n_vfdb", "VFDB 命中数", "number", _NUMBER_OPS, "index"),
    "n_plasmid": FieldSpec("n_plasmid", "质粒命中数", "number", _NUMBER_OPS, "index"),
    "province": FieldSpec("province", "省份", "text", _TEXT_OPS, "metadata"),
    "city": FieldSpec("city", "城市", "text", _TEXT_OPS, "metadata"),
    "district": FieldSpec("district", "区县", "text", _TEXT_OPS, "metadata"),
    "facility": FieldSpec("facility", "机构", "text", _TEXT_OPS, "metadata"),
    "institution": FieldSpec("institution", "机构", "text", _TEXT_OPS, "metadata"),
    "sample_source": FieldSpec("sample_source", "样本来源", "text", _TEXT_OPS, "metadata"),
    "sample_type": FieldSpec("sample_type", "样本类型", "text", _TEXT_OPS, "metadata"),
    "food_category": FieldSpec("food_category", "食品类别", "text", _TEXT_OPS, "metadata"),
    "food_name": FieldSpec("food_name", "食品名称", "text", _TEXT_OPS, "metadata"),
    "collection_date": FieldSpec("collection_date", "采集日期", "date", _DATE_OPS, "metadata"),
    "isolation_date": FieldSpec("isolation_date", "分离日期", "date", _DATE_OPS, "metadata"),
    "submit_date": FieldSpec("submit_date", "送检日期", "date", _DATE_OPS, "metadata"),
    "lab_test_name": FieldSpec("lab_test_name", "化验项目", "lab", _TEXT_OPS, "lab"),
    "lab_result": FieldSpec("lab_result", "化验结果", "lab", _TEXT_OPS, "lab"),
    "lab_interpretation": FieldSpec(
        "lab_interpretation", "药敏判读", "lab", _TEXT_OPS, "lab"
    ),
    "lab_category": FieldSpec("lab_category", "化验类别", "lab", _TEXT_OPS, "lab"),
}

_LAB_FIELD_TO_COLUMN = {
    "lab_test_name": "test_name",
    "lab_result": "result",
    "lab_interpretation": "interpretation",
    "lab_category": "category",
}


def field_catalog() -> list[dict[str, Any]]:
    """给前端/AI 的字段目录（不含任何真实数据）。"""
    return [
        {
            "key": spec.key,
            "label": spec.label,
            "kind": spec.kind,
            "ops": sorted(op.value for op in spec.ops),
            "source": spec.source,
        }
        for spec in FIELD_REGISTRY.values()
    ]


def validate_dsl(dsl: QueryDSL | dict[str, Any]) -> QueryDSL:
    parsed = dsl if isinstance(dsl, QueryDSL) else QueryDSL.model_validate(dsl)
    for condition in [*parsed.all, *parsed.any]:
        _validate_condition(condition)
    return parsed


def _validate_condition(condition: QueryCondition) -> None:
    spec = FIELD_REGISTRY.get(condition.field)
    if spec is None:
        raise QueryValidationError(f"unknown field: {condition.field}")
    if condition.op not in spec.ops:
        allowed = ", ".join(sorted(op.value for op in spec.ops))
        raise QueryValidationError(
            f"operator {condition.op.value!r} is not allowed for {condition.field}"
            f" (allowed: {allowed})"
        )
    value = condition.value
    if condition.op is QueryOp.EXISTS:
        if not isinstance(value, bool):
            raise QueryValidationError("exists requires a boolean value")
        return
    if condition.op in {
        QueryOp.IN,
        QueryOp.NOT_IN,
        QueryOp.CONTAINS_ANY,
        QueryOp.CONTAINS_ALL,
        QueryOp.CONTAINS_NONE,
    }:
        if not isinstance(value, list) or not value:
            raise QueryValidationError(f"{condition.op.value} requires a non-empty list")
        if len(value) > MAX_VALUES:
            raise QueryValidationError(f"at most {MAX_VALUES} values are allowed")
        for item in value:
            if isinstance(item, (dict, list)):
                raise QueryValidationError("nested values are not allowed")
            if len(str(item)) > MAX_VALUE_LENGTH:
                raise QueryValidationError("value is too long")
        return
    if isinstance(value, (dict, list)):
        raise QueryValidationError(f"{condition.op.value} requires a scalar value")
    if len(str(value)) > MAX_VALUE_LENGTH:
        raise QueryValidationError("value is too long")


@dataclass
class QuerySubject:
    strain_id: str
    species: str = ""
    organism: str = ""
    serotype: str = ""
    mlst_scheme: str = ""
    mlst_st: str = ""
    plasmid_types: list[str] = field(default_factory=list)
    amr_genes: list[str] = field(default_factory=list)
    analysis_date: str = ""
    genome_size: int | None = None
    contigs: int | None = None
    gc_pct: float | None = None
    n_card: int | None = None
    n_vfdb: int | None = None
    n_plasmid: int | None = None
    object_id: str = ""
    specimen_id: str = ""
    isolate_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    labs: list[dict[str, str]] = field(default_factory=list)

    def value(self, key: str) -> Any:
        if key in _INDEX_COLUMNS:
            return getattr(self, key)
        if key == "amr_gene":
            return self.amr_genes
        if key == "plasmid":
            return self.plasmid_types
        if key in _LAB_FIELD_TO_COLUMN:
            return [row.get(_LAB_FIELD_TO_COLUMN[key], "") for row in self.labs]
        if key == "institution":
            return self.metadata.get("facility") or self.metadata.get("institution") or ""
        return self.metadata.get(key, "")

    def summary(self) -> dict[str, Any]:
        """可安全展示的命中摘要（不含患者身份字段）。"""
        lab_hits = [
            {
                "test_name": row.get("test_name", ""),
                "result": row.get("result", ""),
                "interpretation": row.get("interpretation", ""),
            }
            for row in self.labs
            if row.get("interpretation") in {"R", "I", "S"}
            or "耐药" in row.get("interpretation", "")
        ][:5]
        return {
            "strain_id": self.strain_id,
            "specimen_id": self.specimen_id,
            "isolate_id": self.isolate_id,
            "species": self.species,
            "serotype": self.serotype,
            "mlst_st": self.mlst_st,
            "amr_genes": self.amr_genes[:12],
            "plasmid_types": self.plasmid_types[:8],
            "analysis_date": self.analysis_date,
            "province": self.metadata.get("province", ""),
            "sample_source": self.metadata.get("sample_source", ""),
            "collection_date": self.metadata.get("collection_date", ""),
            "lab_hits": lab_hits,
        }


# ---------------------------------------------------------------------------
# 求值
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip().casefold()


def _date_key(value: Any) -> tuple[int, str]:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) >= 8:
        return int(digits[:8]), ""
    return 0, _text(value)


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _scalar_match(actual: Any, op: QueryOp, expected: Any, kind: str) -> bool:
    if op is QueryOp.EXISTS:
        return bool(actual) is bool(expected)
    if op in {QueryOp.IN, QueryOp.NOT_IN}:
        values = expected if isinstance(expected, list) else [expected]
        hit = any(_scalar_eq(actual, item, kind) for item in values)
        return not hit if op is QueryOp.NOT_IN else hit
    if op is QueryOp.EQ:
        return _scalar_eq(actual, expected, kind)
    if op is QueryOp.NE:
        return not _scalar_eq(actual, expected, kind)
    if op is QueryOp.CONTAINS:
        return _text(expected) in _text(actual)
    if op is QueryOp.GTE:
        compared = _scalar_compare(actual, expected, kind)
        return compared is not None and compared >= 0
    if op is QueryOp.LTE:
        compared = _scalar_compare(actual, expected, kind)
        return compared is not None and compared <= 0
    return False


def _scalar_eq(actual: Any, expected: Any, kind: str) -> bool:
    if kind in {"date", "number"}:
        compared = _scalar_compare(actual, expected, kind)
        return compared == 0
    return _text(actual) == _text(expected)


def _scalar_compare(actual: Any, expected: Any, kind: str) -> int | None:
    if kind == "number":
        num_left, num_right = _number(actual), _number(expected)
        if num_left is None or num_right is None:
            return None
        return (num_left > num_right) - (num_left < num_right)
    if kind == "date":
        date_left, date_right = _date_key(actual), _date_key(expected)
        if date_left[0] == 0 or date_right[0] == 0:
            return None
        return (date_left > date_right) - (date_left < date_right)
    text_left, text_right = _text(actual), _text(expected)
    return (text_left > text_right) - (text_left < text_right)


def _list_match(actual: Any, op: QueryOp, expected: Any) -> bool:
    values = [str(item) for item in actual] if isinstance(actual, list) else []
    if op is QueryOp.EXISTS:
        return bool(values) is bool(expected)
    wanted = [str(item) for item in expected] if isinstance(expected, list) else [expected]
    matched = [any(_text(item) in _text(value) for value in values) for item in wanted]
    if op is QueryOp.CONTAINS_ANY:
        return any(matched)
    if op is QueryOp.CONTAINS_ALL:
        return all(matched)
    if op is QueryOp.CONTAINS_NONE:
        return not any(matched)
    return False


def _lab_condition(row: dict[str, str], condition: QueryCondition) -> bool:
    spec = FIELD_REGISTRY[condition.field]
    actual = row.get(_LAB_FIELD_TO_COLUMN[condition.field], "")
    return _scalar_match(actual, condition.op, condition.value, spec.kind)


def evaluate_condition(subject: QuerySubject, condition: QueryCondition) -> bool:
    spec = FIELD_REGISTRY[condition.field]
    if spec.source == "lab":
        return any(_lab_condition(row, condition) for row in subject.labs)
    actual = subject.value(condition.field)
    if spec.kind == "list":
        return _list_match(actual, condition.op, condition.value)
    return _scalar_match(actual, condition.op, condition.value, spec.kind)


def evaluate_dsl(subject: QuerySubject, dsl: QueryDSL) -> bool:
    lab_conditions = [c for c in dsl.all if FIELD_REGISTRY[c.field].source == "lab"]
    other_conditions = [c for c in dsl.all if FIELD_REGISTRY[c.field].source != "lab"]
    if not all(evaluate_condition(subject, c) for c in other_conditions):
        return False
    if lab_conditions and not any(
        all(_lab_condition(row, c) for c in lab_conditions) for row in subject.labs
    ):
        return False
    return not dsl.any or any(evaluate_condition(subject, c) for c in dsl.any)


# ---------------------------------------------------------------------------
# 读取本地数据
# ---------------------------------------------------------------------------


def _chunks(values: list[str], size: int = 800) -> Iterator[list[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _prefilter(dsl: QueryDSL) -> tuple[str, list[Any]]:
    """对索引字段做 SQL 预筛（只是优化；最终仍由 Python 求值器判定）。"""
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
            # Python normalizes dates by digits and numbers by float; raw SQL
            # text comparison is not a conservative superset (e.g. "2026-01-05"
            # vs "20260105", or 100.0 vs "100"). Let the evaluator decide.
            continue
        column = spec.column
        if condition.op is QueryOp.EQ:
            clauses.append(f"LOWER(COALESCE(g.{column},'')) = LOWER(?)")
            params.append(condition.value)
        elif condition.op is QueryOp.IN and isinstance(condition.value, list):
            placeholders = ",".join("LOWER(?)" for _ in condition.value)
            clauses.append(
                f"LOWER(COALESCE(g.{column},'')) IN ({placeholders})"
            )
            params.extend(condition.value)
        elif condition.op is QueryOp.CONTAINS:
            clauses.append(
                f"INSTR(LOWER(COALESCE(g.{column},'')), LOWER(?)) > 0"
            )
            params.append(condition.value)
        elif condition.op is QueryOp.GTE:
            clauses.append(f"g.{column} >= ?")
            params.append(condition.value)
        elif condition.op is QueryOp.LTE:
            clauses.append(f"g.{column} <= ?")
            params.append(condition.value)
    return (" AND ".join(clauses), params)


def _list_prefilter(condition: QueryCondition) -> tuple[list[str], list[Any]]:
    """基因/质粒列表的 SQL 预筛（子串语义，与 Python 求值一致）。"""
    clauses: list[str] = []
    params: list[Any] = []
    values = condition.value if isinstance(condition.value, list) else []
    if condition.field == "plasmid":
        exprs = [
            "INSTR(LOWER(COALESCE(g.plasmid_types,'')), LOWER(?)) > 0"
            for _ in values
        ]
        params.extend(values)
        if condition.op is QueryOp.CONTAINS_NONE:
            clauses.append("NOT (" + " OR ".join(exprs) + ")")
        elif condition.op is QueryOp.CONTAINS_ANY:
            clauses.append("(" + " OR ".join(exprs) + ")")
        else:
            # CONTAINS_ALL: every listed value must be present.
            clauses.extend(exprs)
        return clauses, params
    sub = " OR ".join(
        "INSTR(LOWER(ag.gene_name), LOWER(?)) > 0" for _ in values
    )
    if condition.op is QueryOp.CONTAINS_NONE:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM strain_amr_genes ag"  # noqa: S608
            f" WHERE ag.strain_id = g.strain_id AND ({sub}))"
        )
        params.extend(values)
        return clauses, params
    if condition.op is QueryOp.CONTAINS_ANY:
        clause = (
            "EXISTS (SELECT 1 FROM strain_amr_genes ag"  # noqa: S608 — ? placeholders only
            " WHERE ag.strain_id = g.strain_id"
            f" AND ({sub}))"
        )
        clauses.append(clause)
        params.extend(values)
        return clauses, params
    # CONTAINS_ALL: every listed value must exist in its own row.
    for value in values:
        clauses.append(
            "EXISTS (SELECT 1 FROM strain_amr_genes ag"
            " WHERE ag.strain_id = g.strain_id"
            " AND INSTR(LOWER(ag.gene_name), LOWER(?)) > 0)"
        )
        params.append(value)
    return clauses, params


def _read_index_rows(
    home: Path, *, dsl: QueryDSL | None = None, strain_ids: list[str] | None = None
) -> list[sqlite3.Row]:
    if strain_ids is not None and len(strain_ids) > 800:
        merged: list[sqlite3.Row] = []
        for chunk in _chunks(strain_ids):
            merged.extend(_read_index_rows(home, dsl=dsl, strain_ids=chunk))
        merged.sort(key=lambda row: str(row["analysis_date"] or ""), reverse=True)
        return merged
    db = home / "gom.sqlite"
    if not db.is_file():
        return []
    clauses: list[str] = []
    params: list[Any] = []
    if dsl is not None:
        where, where_params = _prefilter(dsl)
        if where:
            clauses.append(where)
            params.extend(where_params)
    if strain_ids is not None:
        if not strain_ids:
            return []
        placeholders = ",".join("?" for _ in strain_ids)
        clauses.append(f"g.strain_id IN ({placeholders})")
        params.extend(strain_ids)
    where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
    sql = (
        "SELECT g.*,"  # noqa: S608 — where 片段只含常量与 ? 占位符
        " (SELECT group_concat(ag.gene_name, '|') FROM strain_amr_genes ag"
        "  WHERE ag.strain_id = g.strain_id) AS amr_gene_list"
        " FROM strain_genotype_index g"
        + where_sql
        + " ORDER BY g.analysis_date DESC"
    )
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _load_strain_metadata_chunk(
    conn: sqlite3.Connection,
    chunk: list[str],
    specimen_ids: dict[str, str],
    strains_by_specimen: dict[str, list[str]],
    metadata: dict[str, dict[str, Any]],
) -> None:
    placeholders = ",".join("?" for _ in chunk)
    rows = conn.execute(
        "SELECT * FROM strain_metadata"  # noqa: S608
        f" WHERE strain_id IN ({placeholders})",
        chunk,
    ).fetchall()
    for row in rows:
        metadata[str(row["strain_id"])] = {
            key: row[key]
            for key in row.keys()  # noqa: SIM118 — sqlite3.Row 迭代的是值
            if key not in {"strain_id", "created_at", "updated_at"}
            and row[key] not in (None, "")
        }
    specimen_chunk = list(dict.fromkeys(
        specimen_ids[strain_id]
        for strain_id in chunk
        if specimen_ids.get(strain_id)
    ))
    for chunk_s in _chunks(specimen_chunk):
        placeholders_s = ",".join("?" for _ in chunk_s)
        rows_s = conn.execute(
            "SELECT specimen_id, data_json FROM specimen_metadata"  # noqa: S608
            f" WHERE specimen_id IN ({placeholders_s})",
            chunk_s,
        ).fetchall()
        for row_s in rows_s:
            try:
                data = json.loads(str(row_s["data_json"] or "{}"))
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            specimen_id = str(row_s["specimen_id"])
            for strain_id in strains_by_specimen.get(specimen_id, []):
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
        targets.update(strains_by_specimen.get(subject_id, []))
    elif subject_type == "isolate":
        targets.update(strains_by_isolate.get(subject_id, []))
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
    specimen_chunk = list(dict.fromkeys(
        specimen_ids[strain_id]
        for strain_id in chunk
        if specimen_ids.get(strain_id)
    ))
    isolate_chunk = list(dict.fromkeys(
        isolate_ids[strain_id]
        for strain_id in chunk
        if isolate_ids.get(strain_id)
    ))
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
    rows_lab = conn.execute(
        "SELECT strain_id, subject_type, subject_id, category, test_name,"  # noqa: S608
        " result, interpretation"
        " FROM lab_results WHERE ("
        + ") OR (".join(lab_clauses)
        + ")",
        lab_params,
    ).fetchall()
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
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            for chunk in _chunks(strain_ids):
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
    except sqlite3.Error:
        return metadata, labs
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
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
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
    except sqlite3.Error:
        return {}, {}
    return specimens, isolates


def load_subjects(
    home: Path | str,
    *,
    dsl: QueryDSL | None = None,
    strain_ids: list[str] | None = None,
    limit: int | None = None,
) -> list[QuerySubject]:
    home = Path(home)
    rows = _read_index_rows(home, dsl=dsl, strain_ids=strain_ids)
    if limit is not None:
        rows = rows[: max(0, limit)]
    if not rows:
        return []
    ids = [str(row["strain_id"]) for row in rows]
    specimen_ids, isolate_ids = _identity_ids(home, ids)
    metadata, labs = _read_metadata(home, ids, specimen_ids, isolate_ids)
    subjects: list[QuerySubject] = []
    for row in rows:
        strain_id = str(row["strain_id"])
        genes = str(row["amr_gene_list"] or "")
        plasmid_raw = str(row["plasmid_types"] or "[]")
        try:
            plasmid_types = [
                str(item) for item in json.loads(plasmid_raw) if str(item).strip()
            ]
        except ValueError:
            plasmid_types = [item for item in plasmid_raw.split("|") if item]
        subjects.append(
            QuerySubject(
                strain_id=strain_id,
                species=str(row["species"] or ""),
                organism=str(row["organism"] or ""),
                serotype=str(row["serotype"] or ""),
                mlst_scheme=str(row["mlst_scheme"] or ""),
                mlst_st=str(row["mlst_st"] or ""),
                plasmid_types=plasmid_types,
                amr_genes=[item for item in genes.split("|") if item],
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
                labs=labs.get(strain_id, []),
            )
        )
    return subjects


def preview_query(
    home: Path | str, dsl: QueryDSL | dict[str, Any], *, limit: int = MAX_PREVIEW
) -> dict[str, Any]:
    parsed = validate_dsl(dsl)
    subjects = load_subjects(home, dsl=parsed)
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


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).isoformat()


_UNREAD_COUNT_SQL = (
    " (SELECT COUNT(*) FROM research_query_matches m"
    "  WHERE m.hotspot_id = h.hotspot_id AND m.seen_at = ''"
    "  AND m.dismissed_at = ''"
    "  AND NOT EXISTS (SELECT 1 FROM research_match_reads r"
    "  WHERE r.match_id = m.match_id AND r.user_id = ?)) AS unread_count"
)


class Hotspot(BaseModel):
    hotspot_id: str
    title: str
    question: str = ""
    owner_user_id: str = ""
    status: HotspotStatus = HotspotStatus.ACTIVE
    tags: list[str] = Field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    queryer_count: int = 0
    match_count: int = 0
    unread_count: int = 0


class Queryer(BaseModel):
    queryer_id: str
    hotspot_id: str
    name: str = ""
    dsl: dict[str, Any] = Field(default_factory=dict)
    dsl_version: int = 1
    active: bool = True
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    last_run_at: str = ""
    last_match_at: str = ""
    match_count: int = 0


class HotspotMatch(BaseModel):
    match_id: str
    hotspot_id: str
    queryer_id: str
    queryer_name: str = ""
    queryer_version: int = 1
    subject_type: str = "strain"
    subject_id: str
    run_id: str = ""
    specimen_id: str = ""
    isolate_id: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    matched_at: str = ""
    seen_at: str = ""
    dismissed_at: str = ""


class HotspotEvent(BaseModel):
    event_id: str
    hotspot_id: str
    queryer_id: str = ""
    event_type: str
    actor: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""


class HotspotReport(BaseModel):
    report_id: str
    hotspot_id: str
    queryer_id: str = ""
    background: str = "all"
    sha256: str
    path: str
    summary: dict[str, Any] = Field(default_factory=dict)
    created_by: str = ""
    created_at: str = ""


def _row_to_hotspot(row: sqlite3.Row, *, queryer_count: int = 0,
                    match_count: int = 0, unread_count: int = 0) -> Hotspot:
    try:
        tags = json.loads(str(row["tags_json"] or "[]"))
    except ValueError:
        tags = []
    return Hotspot(
        hotspot_id=str(row["hotspot_id"]),
        title=str(row["title"]),
        question=str(row["question"] or ""),
        owner_user_id=str(row["owner_user_id"] or ""),
        status=HotspotStatus(str(row["status"])),
        tags=[str(tag) for tag in tags] if isinstance(tags, list) else [],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        queryer_count=queryer_count,
        match_count=match_count,
        unread_count=unread_count,
    )


def _row_to_report(row: sqlite3.Row) -> HotspotReport:
    try:
        summary = json.loads(str(row["summary_json"] or "{}"))
    except ValueError:
        summary = {}
    return HotspotReport(
        report_id=str(row["report_id"]),
        hotspot_id=str(row["hotspot_id"]),
        queryer_id=str(row["queryer_id"] or ""),
        background=str(row["background"] or "all"),
        sha256=str(row["sha256"]),
        path=str(row["path"]),
        summary=summary if isinstance(summary, dict) else {},
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
    )


def _row_to_queryer(row: sqlite3.Row, *, match_count: int = 0) -> Queryer:
    try:
        dsl = json.loads(str(row["dsl_json"] or "{}"))
    except ValueError:
        dsl = {}
    return Queryer(
        queryer_id=str(row["queryer_id"]),
        hotspot_id=str(row["hotspot_id"]),
        name=str(row["name"] or ""),
        dsl=dsl if isinstance(dsl, dict) else {},
        dsl_version=int(row["dsl_version"]),
        active=bool(row["active"]),
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        last_run_at=str(row["last_run_at"] or ""),
        last_match_at=str(row["last_match_at"] or ""),
        match_count=match_count,
    )


class HotspotStore:
    def __init__(self, home: Path | str) -> None:
        self.home = Path(home)
        self.db = research_db_path(home)
        migrate(self.db, RESEARCH_MIGRATIONS)
        self._conn = sqlite3.connect(str(self.db), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> HotspotStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- hotspots ---------------------------------------------------------
    def create_hotspot(
        self, title: str, question: str, tags: list[str], owner: str
    ) -> Hotspot:
        hotspot_id = f"hotspot-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO research_hotspots (hotspot_id, title, question,"
            " owner_user_id, status, tags_json, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                hotspot_id,
                title.strip(),
                question.strip(),
                owner,
                HotspotStatus.ACTIVE.value,
                json.dumps(tags, ensure_ascii=False),
                now,
                now,
            ),
        )
        self.append_event(hotspot_id, "hotspot.created", owner, {"title": title})
        return self.get_hotspot(hotspot_id)

    def list_hotspots(
        self,
        limit: int = 100,
        *,
        include_archived: bool = False,
        user_id: str = "cli",
    ) -> list[Hotspot]:
        where = "" if include_archived else " WHERE h.status = 'active'"
        rows = self._conn.execute(
            "SELECT h.*,"  # noqa: S608
            " (SELECT COUNT(*) FROM research_queryers q"
            "  WHERE q.hotspot_id = h.hotspot_id AND q.active = 1) AS queryer_count,"
            " (SELECT COUNT(*) FROM research_query_matches m"
            "  WHERE m.hotspot_id = h.hotspot_id AND m.dismissed_at = '') AS match_count,"
            + _UNREAD_COUNT_SQL
            + f" FROM research_hotspots h{where}"
            " ORDER BY h.updated_at DESC LIMIT ?",
            (user_id, max(1, min(limit, 500))),
        ).fetchall()
        return [
            _row_to_hotspot(
                row,
                queryer_count=int(row["queryer_count"]),
                match_count=int(row["match_count"]),
                unread_count=int(row["unread_count"]),
            )
            for row in rows
        ]

    def get_hotspot(self, hotspot_id: str, *, user_id: str = "cli") -> Hotspot:
        row = self._conn.execute(
            "SELECT h.*,"  # noqa: S608
            " (SELECT COUNT(*) FROM research_queryers q"
            "  WHERE q.hotspot_id = h.hotspot_id AND q.active = 1) AS queryer_count,"
            " (SELECT COUNT(*) FROM research_query_matches m"
            "  WHERE m.hotspot_id = h.hotspot_id AND m.dismissed_at = '') AS match_count,"
            + _UNREAD_COUNT_SQL
            + " FROM research_hotspots h WHERE h.hotspot_id = ?",
            (user_id, hotspot_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such hotspot: {hotspot_id}")
        return _row_to_hotspot(
            row,
            queryer_count=int(row["queryer_count"]),
            match_count=int(row["match_count"]),
            unread_count=int(row["unread_count"]),
        )

    def update_hotspot(
        self,
        hotspot_id: str,
        *,
        title: str | None = None,
        question: str | None = None,
        tags: list[str] | None = None,
        status: HotspotStatus | None = None,
        actor: str = "cli",
    ) -> Hotspot:
        current = self.get_hotspot(hotspot_id)
        self._conn.execute(
            "UPDATE research_hotspots SET title = ?, question = ?, tags_json = ?,"
            " status = ?, updated_at = ? WHERE hotspot_id = ?",
            (
                title.strip() if title is not None else current.title,
                question.strip() if question is not None else current.question,
                json.dumps(
                    tags if tags is not None else current.tags, ensure_ascii=False
                ),
                (status or current.status).value,
                _now(),
                hotspot_id,
            ),
        )
        self.append_event(hotspot_id, "hotspot.updated", actor, {})
        return self.get_hotspot(hotspot_id)

    # ---- queryers ---------------------------------------------------------
    def create_queryer(
        self, hotspot_id: str, name: str, dsl: dict[str, Any], actor: str
    ) -> Queryer:
        self.get_hotspot(hotspot_id)
        queryer_id = f"queryer-{uuid.uuid4().hex[:12]}"
        now = _now()
        self._conn.execute(
            "INSERT INTO research_queryers (queryer_id, hotspot_id, name,"
            " dsl_json, dsl_version, active, created_by, created_at, updated_at)"
            " VALUES (?,?,?,?,1,1,?,?,?)",
            (
                queryer_id,
                hotspot_id,
                name.strip(),
                json.dumps(dsl, ensure_ascii=False),
                actor,
                now,
                now,
            ),
        )
        self.append_event(
            hotspot_id, "queryer.created", actor, {"queryer_id": queryer_id}
        )
        return self.get_queryer(queryer_id)

    def list_queryers(self, hotspot_id: str) -> list[Queryer]:
        rows = self._conn.execute(
            "SELECT q.*,"
            " (SELECT COUNT(*) FROM research_query_matches m"
            "  WHERE m.queryer_id = q.queryer_id AND m.dismissed_at = '') AS match_count"
            " FROM research_queryers q WHERE q.hotspot_id = ?"
            " ORDER BY q.created_at",
            (hotspot_id,),
        ).fetchall()
        return [
            _row_to_queryer(row, match_count=int(row["match_count"])) for row in rows
        ]

    def get_queryer(self, queryer_id: str) -> Queryer:
        row = self._conn.execute(
            "SELECT q.*,"
            " (SELECT COUNT(*) FROM research_query_matches m"
            "  WHERE m.queryer_id = q.queryer_id AND m.dismissed_at = '') AS match_count"
            " FROM research_queryers q WHERE q.queryer_id = ?",
            (queryer_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such queryer: {queryer_id}")
        return _row_to_queryer(row, match_count=int(row["match_count"]))

    def update_queryer(
        self,
        queryer_id: str,
        *,
        name: str | None = None,
        dsl: dict[str, Any] | None = None,
        active: bool | None = None,
        bump_version: bool = False,
        actor: str = "cli",
    ) -> Queryer:
        current = self.get_queryer(queryer_id)
        version = current.dsl_version + (1 if bump_version else 0)
        self._conn.execute(
            "UPDATE research_queryers SET name = ?, dsl_json = ?, dsl_version = ?,"
            " active = ?, updated_at = ? WHERE queryer_id = ?",
            (
                name.strip() if name is not None else current.name,
                json.dumps(dsl if dsl is not None else current.dsl, ensure_ascii=False),
                version,
                1 if (active if active is not None else current.active) else 0,
                _now(),
                queryer_id,
            ),
        )
        self.append_event(
            current.hotspot_id, "queryer.updated", actor, {"queryer_id": queryer_id}
        )
        return self.get_queryer(queryer_id)

    def delete_queryer(self, queryer_id: str, actor: str = "cli") -> None:
        queryer = self.get_queryer(queryer_id)
        self._conn.execute(
            "DELETE FROM research_query_matches WHERE queryer_id = ?", (queryer_id,)
        )
        self._conn.execute(
            "DELETE FROM research_queryers WHERE queryer_id = ?", (queryer_id,)
        )
        self.append_event(
            queryer.hotspot_id,
            "queryer.deleted",
            actor,
            {"queryer_id": queryer_id},
        )

    def active_queryers(self) -> list[Queryer]:
        rows = self._conn.execute(
            "SELECT q.*, 0 AS match_count FROM research_queryers q"
            " JOIN research_hotspots h ON h.hotspot_id = q.hotspot_id"
            " WHERE q.active = 1 AND h.status = 'active'"
            " ORDER BY q.created_at"
        ).fetchall()
        return [_row_to_queryer(row) for row in rows]

    # ---- matches ----------------------------------------------------------
    def add_matches(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        inserted = 0
        for row in rows:
            subject_type = str(row.get("subject_type", "strain"))
            subject_id = str(row["subject_id"])
            existing = self._conn.execute(
                "SELECT match_id, run_id FROM research_query_matches"
                " WHERE queryer_id = ? AND queryer_version = ?"
                " AND subject_type = ? AND subject_id = ?"
                " ORDER BY matched_at DESC LIMIT 1",
                (
                    row["queryer_id"],
                    row["queryer_version"],
                    subject_type,
                    subject_id,
                ),
            ).fetchone()
            now = str(row.get("matched_at") or _now())
            evidence_json = json.dumps(row.get("evidence", {}), ensure_ascii=False)
            new_run_id = str(row.get("run_id") or "")
            if existing is not None:
                # Deduplicate per (queryer, version, subject) regardless of run_id:
                # re-analysis of the same strain must not add duplicate matches or
                # new unread items. Refresh provenance on the existing row while
                # preserving seen/dismissed state.
                self._conn.execute(
                    "UPDATE research_query_matches SET run_id = ?, specimen_id = ?,"
                    " isolate_id = ?, evidence_json = ?, matched_at = ?"
                    " WHERE match_id = ?",
                    (
                        new_run_id or str(existing["run_id"] or ""),
                        row.get("specimen_id", ""),
                        row.get("isolate_id", ""),
                        evidence_json,
                        now,
                        str(existing["match_id"]),
                    ),
                )
                continue
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO research_query_matches"
                " (match_id, hotspot_id, queryer_id, queryer_version, subject_type,"
                "  subject_id, run_id, specimen_id, isolate_id, evidence_json,"
                "  matched_at, seen_at, dismissed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,'','')",
                (
                    row["match_id"],
                    row["hotspot_id"],
                    row["queryer_id"],
                    row["queryer_version"],
                    subject_type,
                    subject_id,
                    new_run_id,
                    row.get("specimen_id", ""),
                    row.get("isolate_id", ""),
                    evidence_json,
                    now,
                ),
            )
            inserted += max(0, cur.rowcount)
        return inserted

    def delete_matches_for_queryer(self, queryer_id: str) -> None:
        self._conn.execute(
            "DELETE FROM research_query_matches WHERE queryer_id = ?",
            (queryer_id,),
        )

    def touch_queryer_run(self, queryer_id: str, *, matched: bool) -> None:
        now = _now()
        if matched:
            self._conn.execute(
                "UPDATE research_queryers SET last_run_at = ?, last_match_at = ?"
                " WHERE queryer_id = ?",
                (now, now, queryer_id),
            )
        else:
            self._conn.execute(
                "UPDATE research_queryers SET last_run_at = ? WHERE queryer_id = ?",
                (now, queryer_id),
            )
        self._conn.execute(
            "UPDATE research_hotspots SET updated_at = ? WHERE hotspot_id ="
            " (SELECT hotspot_id FROM research_queryers WHERE queryer_id = ?)",
            (now, queryer_id),
        )

    def list_matches(
        self,
        hotspot_id: str,
        *,
        queryer_id: str | None = None,
        unseen_only: bool = False,
        include_dismissed: bool = False,
        limit: int = 100,
        offset: int = 0,
        user_id: str = "cli",
    ) -> tuple[list[HotspotMatch], int]:
        clauses = ["m.hotspot_id = ?"]
        args: list[Any] = [hotspot_id]
        if queryer_id:
            clauses.append("m.queryer_id = ?")
            args.append(queryer_id)
        if unseen_only:
            clauses.append("m.seen_at = ''")
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM research_match_reads r2"
                " WHERE r2.match_id = m.match_id AND r2.user_id = ?)"
            )
            args.append(user_id)
        if not include_dismissed:
            clauses.append("m.dismissed_at = ''")
        where = " WHERE " + " AND ".join(clauses)
        total_row = self._conn.execute(
            f"SELECT COUNT(*) FROM research_query_matches m{where}",  # noqa: S608
            args,
        ).fetchone()
        total = int(total_row[0]) if total_row else 0
        rows = self._conn.execute(
            "SELECT m.*, q.name AS queryer_name, r.seen_at AS user_seen_at"  # noqa: S608
            " FROM research_query_matches m"
            " LEFT JOIN research_queryers q ON q.queryer_id = m.queryer_id"
            " LEFT JOIN research_match_reads r ON r.match_id = m.match_id"
            " AND r.user_id = ?"
            + where
            + " ORDER BY m.matched_at DESC LIMIT ? OFFSET ?",
            [user_id, *args, max(1, min(limit, 500)), max(0, offset)],
        ).fetchall()
        items: list[HotspotMatch] = []
        for row in rows:
            try:
                evidence = json.loads(str(row["evidence_json"] or "{}"))
            except ValueError:
                evidence = {}
            items.append(
                HotspotMatch(
                    match_id=str(row["match_id"]),
                    hotspot_id=str(row["hotspot_id"]),
                    queryer_id=str(row["queryer_id"]),
                    queryer_name=str(row["queryer_name"] or ""),
                    queryer_version=int(row["queryer_version"]),
                    subject_type=str(row["subject_type"]),
                    subject_id=str(row["subject_id"]),
                    run_id=str(row["run_id"] or ""),
                    specimen_id=str(row["specimen_id"] or ""),
                    isolate_id=str(row["isolate_id"] or ""),
                    evidence=evidence if isinstance(evidence, dict) else {},
                    matched_at=str(row["matched_at"]),
                    seen_at=str(row["user_seen_at"] or row["seen_at"] or ""),
                    dismissed_at=str(row["dismissed_at"] or ""),
                )
            )
        return items, total

    def mark_seen(
        self,
        hotspot_id: str,
        match_ids: list[str] | None = None,
        *,
        user_id: str = "cli",
    ) -> int:
        clauses = [
            "m.hotspot_id = ?",
            "m.dismissed_at = ''",
            "m.seen_at = ''",
            "NOT EXISTS (SELECT 1 FROM research_match_reads r"
            " WHERE r.match_id = m.match_id AND r.user_id = ?)",
        ]
        args: list[Any] = [hotspot_id, user_id]
        if match_ids:
            placeholders = ",".join("?" for _ in match_ids)
            clauses.append(f"m.match_id IN ({placeholders})")
            args.extend(match_ids)
        rows = self._conn.execute(
            "SELECT m.match_id FROM research_query_matches m WHERE "  # noqa: S608
            + " AND ".join(clauses),
            args,
        ).fetchall()
        if not rows:
            return 0
        now = _now()
        before = self._conn.total_changes
        self._conn.executemany(
            "INSERT OR IGNORE INTO research_match_reads (match_id, user_id, seen_at)"
            " VALUES (?,?,?)",
            [(str(row["match_id"]), user_id, now) for row in rows],
        )
        return self._conn.total_changes - before

    def dismiss_match(self, match_id: str, *, user_id: str = "cli") -> bool:
        now = _now()
        cur = self._conn.execute(
            "UPDATE research_query_matches SET dismissed_at = ? WHERE match_id = ?",
            (now, match_id),
        )
        if cur.rowcount:
            self._conn.execute(
                "INSERT OR IGNORE INTO research_match_reads (match_id, user_id, seen_at)"
                " VALUES (?,?,?)",
                (match_id, user_id, now),
            )
        return bool(cur.rowcount)

    def get_match(self, match_id: str) -> HotspotMatch | None:
        row = self._conn.execute(
            "SELECT m.*, q.name AS queryer_name FROM research_query_matches m"
            " LEFT JOIN research_queryers q ON q.queryer_id = m.queryer_id"
            " WHERE m.match_id = ?",
            (match_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            evidence = json.loads(str(row["evidence_json"] or "{}"))
        except ValueError:
            evidence = {}
        return HotspotMatch(
            match_id=str(row["match_id"]),
            hotspot_id=str(row["hotspot_id"]),
            queryer_id=str(row["queryer_id"]),
            queryer_name=str(row["queryer_name"] or ""),
            queryer_version=int(row["queryer_version"]),
            subject_type=str(row["subject_type"]),
            subject_id=str(row["subject_id"]),
            run_id=str(row["run_id"] or ""),
            specimen_id=str(row["specimen_id"] or ""),
            isolate_id=str(row["isolate_id"] or ""),
            evidence=evidence if isinstance(evidence, dict) else {},
            matched_at=str(row["matched_at"]),
            seen_at=str(row["seen_at"] or ""),
            dismissed_at=str(row["dismissed_at"] or ""),
        )

    # ---- events -----------------------------------------------------------
    def append_event(
        self,
        hotspot_id: str,
        event_type: str,
        actor: str,
        payload: dict[str, Any],
        *,
        queryer_id: str = "",
    ) -> None:
        self._conn.execute(
            "INSERT INTO research_hotspot_events (event_id, hotspot_id, queryer_id,"
            " event_type, actor, payload_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (
                f"hevent-{uuid.uuid4().hex[:12]}",
                hotspot_id,
                queryer_id,
                event_type,
                actor,
                json.dumps(payload, ensure_ascii=False),
                _now(),
            ),
        )

    def list_events(self, hotspot_id: str, limit: int = 50) -> list[HotspotEvent]:
        rows = self._conn.execute(
            "SELECT * FROM research_hotspot_events WHERE hotspot_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (hotspot_id, max(1, min(limit, 200))),
        ).fetchall()
        events: list[HotspotEvent] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except ValueError:
                payload = {}
            events.append(
                HotspotEvent(
                    event_id=str(row["event_id"]),
                    hotspot_id=str(row["hotspot_id"]),
                    queryer_id=str(row["queryer_id"] or ""),
                    event_type=str(row["event_type"]),
                    actor=str(row["actor"] or ""),
                    payload=payload if isinstance(payload, dict) else {},
                    created_at=str(row["created_at"]),
                )
            )
        return events

    # ---- reports ----------------------------------------------------------
    def add_report(
        self,
        report_id: str,
        hotspot_id: str,
        queryer_id: str,
        background: str,
        sha256: str,
        path: str,
        summary: dict[str, Any],
        actor: str,
    ) -> HotspotReport:
        self._conn.execute(
            "INSERT INTO research_hotspot_reports (report_id, hotspot_id, queryer_id,"
            " background, sha256, path, summary_json, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                report_id,
                hotspot_id,
                queryer_id,
                background,
                sha256,
                path,
                json.dumps(summary, ensure_ascii=False),
                actor,
                _now(),
            ),
        )
        return self.get_report(report_id)

    def get_report(self, report_id: str) -> HotspotReport:
        row = self._conn.execute(
            "SELECT * FROM research_hotspot_reports WHERE report_id = ?",
            (report_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"no such hotspot report: {report_id}")
        return _row_to_report(row)

    def list_reports(self, hotspot_id: str, limit: int = 20) -> list[HotspotReport]:
        rows = self._conn.execute(
            "SELECT * FROM research_hotspot_reports WHERE hotspot_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (hotspot_id, max(1, min(limit, 200))),
        ).fetchall()
        return [_row_to_report(row) for row in rows]

    def latest_report(self, hotspot_id: str) -> HotspotReport | None:
        rows = self.list_reports(hotspot_id, limit=1)
        return rows[0] if rows else None

    def latest_promotion(self, hotspot_id: str) -> dict[str, str]:
        row = self._conn.execute(
            "SELECT payload_json FROM research_hotspot_events"
            " WHERE hotspot_id = ? AND event_type = 'hotspot.promoted'"
            " ORDER BY created_at DESC LIMIT 1",
            (hotspot_id,),
        ).fetchone()
        if row is None:
            return {}
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
        except ValueError:
            return {}
        if not isinstance(payload, dict):
            return {}
        return {
            key: str(payload.get(key) or "")
            for key in ("study_id", "cohort_id", "plan_id")
        }

    def get_state(self, key: str) -> str:
        row = self._conn.execute(
            "SELECT value FROM research_watch_state WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row is not None else ""

    def set_state(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO research_watch_state (key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def unread_counts(self, *, user_id: str = "cli") -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT m.hotspot_id, COUNT(*) AS n FROM research_query_matches m"
            " WHERE m.seen_at = '' AND m.dismissed_at = ''"
            " AND NOT EXISTS (SELECT 1 FROM research_match_reads r"
            " WHERE r.match_id = m.match_id AND r.user_id = ?)"
            " GROUP BY m.hotspot_id",
            (user_id,),
        ).fetchall()
        return {str(row["hotspot_id"]): int(row["n"]) for row in rows}


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


class HotspotService:
    def __init__(self, home: Path | str) -> None:
        self.home = Path(home)

    def _store(self) -> HotspotStore:
        return HotspotStore(self.home)

    def create_hotspot(
        self,
        title: str,
        question: str = "",
        tags: list[str] | None = None,
        *,
        actor: str = "cli",
    ) -> Hotspot:
        title = title.strip()
        if not title:
            raise QueryValidationError("hotspot title is required")
        with self._store() as store:
            return store.create_hotspot(title, question, tags or [], actor)

    def list_hotspots(
        self,
        limit: int = 100,
        *,
        include_archived: bool = False,
        user_id: str = "cli",
    ) -> list[Hotspot]:
        with self._store() as store:
            return store.list_hotspots(
                limit, include_archived=include_archived, user_id=user_id
            )

    def get_hotspot(
        self,
        hotspot_id: str,
        *,
        match_limit: int = 50,
        user_id: str = "cli",
        queryer_id: str | None = None,
    ) -> dict[str, Any]:
        with self._store() as store:
            hotspot = store.get_hotspot(hotspot_id, user_id=user_id)
            queryers = store.list_queryers(hotspot_id)
            if queryer_id is not None:
                known = {queryer.queryer_id for queryer in queryers}
                if queryer_id not in known:
                    raise KeyError(f"no such queryer in hotspot: {queryer_id}")
                queryers = [
                    queryer for queryer in queryers
                    if queryer.queryer_id == queryer_id
                ]
            matches, total = store.list_matches(
                hotspot_id,
                queryer_id=queryer_id,
                limit=match_limit,
                user_id=user_id,
            )
            events = store.list_events(hotspot_id)
            promotion = store.latest_promotion(hotspot_id)
        return {
            "hotspot": hotspot.model_dump(mode="json"),
            "queryers": [q.model_dump(mode="json") for q in queryers],
            "matches": [m.model_dump(mode="json") for m in matches],
            "match_total": total,
            "promotion": promotion,
            "events": [e.model_dump(mode="json") for e in events],
        }

    def update_hotspot(
        self,
        hotspot_id: str,
        *,
        title: str | None = None,
        question: str | None = None,
        tags: list[str] | None = None,
        status: HotspotStatus | None = None,
        actor: str = "cli",
    ) -> Hotspot:
        with self._store() as store:
            return store.update_hotspot(
                hotspot_id,
                title=title,
                question=question,
                tags=tags,
                status=status,
                actor=actor,
            )

    def preview(
        self, dsl: QueryDSL | dict[str, Any], *, limit: int = MAX_PREVIEW
    ) -> dict[str, Any]:
        return preview_query(self.home, dsl, limit=limit)

    def create_queryer(
        self,
        hotspot_id: str,
        name: str,
        dsl: QueryDSL | dict[str, Any],
        *,
        actor: str = "cli",
        backfill: bool = True,
    ) -> Queryer:
        parsed = validate_dsl(dsl)
        with self._store() as store:
            queryer = store.create_queryer(
                hotspot_id, name, parsed.model_dump(mode="json"), actor
            )
            if backfill:
                self._scan_queryer(store, queryer, parsed, actor=actor)
                queryer = store.get_queryer(queryer.queryer_id)
            return queryer

    def update_queryer(
        self,
        queryer_id: str,
        *,
        name: str | None = None,
        dsl: QueryDSL | dict[str, Any] | None = None,
        active: bool | None = None,
        actor: str = "cli",
    ) -> Queryer:
        parsed = validate_dsl(dsl) if dsl is not None else None
        with self._store() as store:
            current = store.get_queryer(queryer_id)
            changed_dsl = parsed is not None and parsed.model_dump(
                mode="json"
            ) != current.dsl
            queryer = store.update_queryer(
                queryer_id,
                name=name,
                dsl=parsed.model_dump(mode="json") if parsed is not None else None,
                active=active,
                bump_version=changed_dsl,
                actor=actor,
            )
            if changed_dsl:
                # 条件变更后旧命中不再代表当前查询器；保留事件审计，清空命中后重扫。
                store.delete_matches_for_queryer(queryer_id)
            if changed_dsl and queryer.active:
                self._scan_queryer(
                    store, queryer, parsed or validate_dsl(queryer.dsl), actor=actor
                )
                queryer = store.get_queryer(queryer_id)
            return queryer

    def delete_queryer(self, queryer_id: str, *, actor: str = "cli") -> None:
        with self._store() as store:
            store.delete_queryer(queryer_id, actor)

    def scan_queryer(self, queryer_id: str, *, actor: str = "cli") -> dict[str, Any]:
        with self._store() as store:
            queryer = store.get_queryer(queryer_id)
            if not queryer.active:
                raise QueryValidationError("queryer is inactive")
            result = self._scan_queryer(
                store, queryer, validate_dsl(queryer.dsl), actor=actor
            )
        return result

    def scan_hotspot(self, hotspot_id: str, *, actor: str = "cli") -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        with self._store() as store:
            store.get_hotspot(hotspot_id)
            for queryer in store.list_queryers(hotspot_id):
                if not queryer.active:
                    continue
                try:
                    parsed = validate_dsl(queryer.dsl)
                except QueryValidationError as exc:
                    store.append_event(
                        hotspot_id,
                        "queryer.invalid",
                        actor,
                        {"error": str(exc)},
                        queryer_id=queryer.queryer_id,
                    )
                    results.append(
                        {
                            "queryer_id": queryer.queryer_id,
                            "error": str(exc),
                            "new_matches": 0,
                        }
                    )
                    continue
                results.append(self._scan_queryer(store, queryer, parsed, actor=actor))
        return {
            "hotspot_id": hotspot_id,
            "queryers": results,
            "new_matches": sum(item["new_matches"] for item in results),
        }

    def scan_subjects(
        self,
        strain_ids: list[str],
        *,
        task_id: str = "",
        run_id: str = "",
        actor: str = "system",
    ) -> dict[str, Any]:
        """增量入口：只对本次分析涉及的菌株求值所有活跃查询器。"""
        ids = sorted({str(item) for item in strain_ids if str(item).strip()})
        if not ids:
            return {"subjects": 0, "queryers": 0, "new_matches": 0}
        subjects = load_subjects(self.home, strain_ids=ids)
        by_id = {subject.strain_id: subject for subject in subjects}
        new_matches = 0
        scanned = 0
        invalid = 0
        with self._store() as store:
            for queryer in store.active_queryers():
                try:
                    parsed = validate_dsl(queryer.dsl)
                except QueryValidationError as exc:
                    invalid += 1
                    store.append_event(
                        queryer.hotspot_id,
                        "queryer.invalid",
                        actor,
                        {"error": str(exc)},
                        queryer_id=queryer.queryer_id,
                    )
                    continue
                rows: list[dict[str, Any]] = []
                for strain_id in ids:
                    subject = by_id.get(strain_id)
                    if subject is None or not evaluate_dsl(subject, parsed):
                        continue
                    rows.append(
                        self._match_row(
                            queryer, subject, parsed, run_id=run_id, task_id=task_id
                        )
                    )
                inserted = store.add_matches(rows)
                new_matches += inserted
                scanned += 1
                if inserted:
                    store.touch_queryer_run(queryer.queryer_id, matched=True)
                    store.append_event(
                        queryer.hotspot_id,
                        "queryer.matched",
                        actor,
                        {
                            "queryer_id": queryer.queryer_id,
                            "new_matches": inserted,
                            "task_id": task_id,
                            "run_id": run_id,
                        },
                        queryer_id=queryer.queryer_id,
                    )
                else:
                    store.touch_queryer_run(queryer.queryer_id, matched=False)
        return {
            "subjects": len(ids),
            "queryers": scanned,
            "invalid_queryers": invalid,
            "new_matches": new_matches,
        }

    def _scan_queryer(
        self,
        store: HotspotStore,
        queryer: Queryer,
        dsl: QueryDSL,
        *,
        actor: str,
    ) -> dict[str, Any]:
        subjects = load_subjects(self.home, dsl=dsl)
        rows: list[dict[str, Any]] = []
        for subject in subjects:
            if not evaluate_dsl(subject, dsl):
                continue
            rows.append(self._match_row(queryer, subject, dsl))
            if len(rows) >= MAX_BACKFILL:
                break
        inserted = store.add_matches(rows)
        store.touch_queryer_run(queryer.queryer_id, matched=bool(rows))
        if inserted:
            store.append_event(
                queryer.hotspot_id,
                "queryer.matched",
                actor,
                {"queryer_id": queryer.queryer_id, "new_matches": inserted},
                queryer_id=queryer.queryer_id,
            )
        return {
            "queryer_id": queryer.queryer_id,
            "scanned": len(subjects),
            "matched": len(rows),
            "new_matches": inserted,
            "truncated": len(rows) >= MAX_BACKFILL,
        }

    @staticmethod
    def _match_row(
        queryer: Queryer,
        subject: QuerySubject,
        dsl: QueryDSL,
        *,
        run_id: str = "",
        task_id: str = "",
    ) -> dict[str, Any]:
        return {
            "match_id": f"match-{uuid.uuid4().hex[:16]}",
            "hotspot_id": queryer.hotspot_id,
            "queryer_id": queryer.queryer_id,
            "queryer_version": queryer.dsl_version,
            "subject_type": "strain",
            "subject_id": subject.strain_id,
            "run_id": run_id,
            "specimen_id": subject.specimen_id,
            "isolate_id": subject.isolate_id,
            "evidence": {
                "queryer_name": queryer.name,
                "task_id": task_id,
                "summary": subject.summary(),
            },
            "matched_at": _now(),
        }

    def list_matches(
        self,
        hotspot_id: str,
        *,
        queryer_id: str | None = None,
        unseen_only: bool = False,
        include_dismissed: bool = False,
        limit: int = 100,
        offset: int = 0,
        user_id: str = "cli",
    ) -> dict[str, Any]:
        with self._store() as store:
            items, total = store.list_matches(
                hotspot_id,
                queryer_id=queryer_id,
                unseen_only=unseen_only,
                include_dismissed=include_dismissed,
                limit=limit,
                offset=offset,
                user_id=user_id,
            )
        return {"items": [m.model_dump(mode="json") for m in items], "total": total}

    def mark_seen(
        self,
        hotspot_id: str,
        match_ids: list[str] | None = None,
        *,
        user_id: str = "cli",
    ) -> int:
        with self._store() as store:
            return store.mark_seen(hotspot_id, match_ids, user_id=user_id)

    def dismiss_match(self, match_id: str, *, user_id: str = "cli") -> bool:
        with self._store() as store:
            return store.dismiss_match(match_id, user_id=user_id)

    def unread_counts(self, *, user_id: str = "cli") -> dict[str, Any]:
        with self._store() as store:
            counts = store.unread_counts(user_id=user_id)
        return {"items": counts, "total": sum(counts.values())}

    def create_claim_draft(
        self,
        hotspot_id: str,
        *,
        study_id: str,
        claim_type: str,
        wording: str,
        evidence_level: str = "E0",
        report_id: str | None = None,
        actor: str = "cli",
    ):
        """人工触发：用热点报告作为证据，创建一条待审核 Claim 草案。"""
        from bacmap.research.hotspot_report import read_hotspot_report
        from bacmap.research.models import ClaimType, EvidenceLevel
        from bacmap.research.service import ResearchObjectService

        try:
            parsed_type = ClaimType(claim_type)
            parsed_level = EvidenceLevel(evidence_level)
        except ValueError as exc:
            raise QueryValidationError(str(exc)) from exc
        if not wording.strip():
            raise QueryValidationError("claim wording is required")
        report, _path, _text = read_hotspot_report(
            self.home, hotspot_id, report_id
        )
        scoped_queryer_id = report.queryer_id or None
        with self._store() as store:
            store.get_hotspot(hotspot_id)
            all_queryers = store.list_queryers(hotspot_id)
            if scoped_queryer_id is not None:
                queryers = [
                    queryer for queryer in all_queryers
                    if queryer.queryer_id == scoped_queryer_id
                ]
            else:
                queryers = all_queryers
            matches, _ = store.list_matches(
                hotspot_id,
                queryer_id=scoped_queryer_id,
                limit=5000,
                include_dismissed=False,
            )
            promotion = store.latest_promotion(hotspot_id)
        service = ResearchObjectService(self.home)
        service.get_study(study_id)
        evidence = {
            "hotspot_id": hotspot_id,
            "study_id": study_id,
            "report_id": report.report_id,
            "report_sha256": report.sha256,
            "report_path": report.path,
            "promotion": promotion,
            "queryer_ids": [queryer.queryer_id for queryer in queryers],
            "match_ids": [match.match_id for match in matches],
            "mining": {
                "n_matches": report.summary.get("n_matches", 0),
                "n_unique_strains": report.summary.get("n_unique_strains", 0),
                "n_background": report.summary.get("n_background", 0),
                "top_genes": [
                    row.get("gene")
                    for row in (report.summary.get("genes") or {}).get(
                        "enrichment", []
                    )[:5]
                ],
            },
        }
        claim = service.create_claim(
            study_id,
            parsed_type,
            wording.strip(),
            parsed_level,
            evidence,
            actor,
        )
        from bacmap.research.store import ResearchObjectStore

        with ResearchObjectStore(self.home) as objects:
            objects.ensure_edge(
                "claim",
                claim.claim_id,
                "SUPPORTED_BY",
                "report",
                report.report_id,
                "hotspot report evidence",
                actor,
            )
            objects.ensure_edge(
                "claim",
                claim.claim_id,
                "DERIVED_FROM",
                "hotspot",
                hotspot_id,
                "claim draft generated from hotspot",
                actor,
            )
        with self._store() as store:
            store.append_event(
                hotspot_id,
                "hotspot.claim_draft",
                actor,
                {"claim_id": claim.claim_id, "report_id": report.report_id},
            )
        return claim

    def promote(
        self,
        hotspot_id: str,
        *,
        match_ids: list[str] | None = None,
        question: str = "",
        create_plan: bool = True,
        actor: str = "cli",
    ) -> dict[str, Any]:
        """把命中集提升为 Study + Cohort，并生成一份分析计划草案。"""
        from bacmap.research.service import ResearchObjectService

        with self._store() as store:
            hotspot = store.get_hotspot(hotspot_id)
            matches, _ = store.list_matches(
                hotspot_id, limit=5000, include_dismissed=False
            )
        if match_ids:
            wanted = set(match_ids)
            matches = [m for m in matches if m.match_id in wanted]
        if not matches:
            raise QueryValidationError("no matches to promote")
        members: list[dict[str, str]] = []
        seen: set[str] = set()
        for match in matches:
            isolate_id = match.isolate_id or match.subject_id
            if not isolate_id or isolate_id in seen:
                continue
            seen.add(isolate_id)
            members.append({"isolate_id": isolate_id, "run_id": match.run_id})
        service = ResearchObjectService(self.home)
        study = service.create_study(
            question or hotspot.question or hotspot.title,
            pathogen_scope="",
            data_class=2,
            actor=actor,
        )
        cohort = service.create_cohort(
            study.study_id,
            members,
            rules={
                "hotspot_id": hotspot_id,
                "match_ids": [m.match_id for m in matches],
            },
            name=f"{hotspot.title} 命中集",
            actor=actor,
        )
        plan = None
        plan_warnings: list[str] = []
        if create_plan:
            from bacmap.research.hotspot_mining import summarize_hotspot

            mining = summarize_hotspot(
                self.home, hotspot_id, background="same_species", min_matches=1
            )
            genes = [
                str(row.get("gene") or "")
                for row in mining.get("genes", {}).get("enrichment", [])
                if row.get("gene")
            ][:3]
            if not genes:
                genes = [
                    str(row.get("name") or "")
                    for row in mining.get("genes", {}).get("distribution", [])
                    if row.get("name")
                ][:3]
            outcomes = [
                str(row.get("test_name") or "")
                for row in mining.get("lab_tests", [])
                if int(row.get("resistant", 0)) > 0
                and int(row.get("susceptible", 0)) > 0
            ][:3]
            if genes:
                # 计划只能基于冻结队列；提升是命中集快照，冻结成员后再建草案。
                service.freeze_cohort(cohort.cohort_id, actor)
                plan = service.create_plan(
                    study.study_id,
                    cohort.cohort_id,
                    {
                        "analysis_type": "association",
                        "cohort_id": cohort.cohort_id,
                        "exposures": [{"kind": "gene", "name": gene} for gene in genes],
                        "outcomes": [{"test_name": test} for test in outcomes],
                        "multiple_testing": "bh",
                        "source": {
                            "hotspot_id": hotspot_id,
                            "match_ids": [m.match_id for m in matches],
                        },
                        "note": (
                            "draft generated from hotspot matches; review exposures/"
                            "outcomes before freezing"
                        ),
                    },
                    actor=actor,
                )
                if not outcomes:
                    plan_warnings.append(
                        "no binary lab outcome with both R and S; add outcomes before running"
                    )
            else:
                plan_warnings.append("no AMR gene exposures available; plan not created")
        with self._store() as store:
            store.append_event(
                hotspot_id,
                "hotspot.promoted",
                actor,
                {
                    "study_id": study.study_id,
                    "cohort_id": cohort.cohort_id,
                    "plan_id": plan.plan_id if plan is not None else "",
                    "members": len(members),
                },
            )
        return {
            "study": study.model_dump(mode="json"),
            "cohort": cohort.model_dump(mode="json"),
            "plan": plan.model_dump(mode="json") if plan is not None else None,
            "plan_warnings": plan_warnings,
            "members": len(members),
        }
