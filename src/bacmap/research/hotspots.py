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
import math
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bacmap.research.store import RESEARCH_MIGRATIONS, research_db_path
from bacmap.store.migrations import migrate

if TYPE_CHECKING:
    from bacmap.research.models import Claim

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
        lab_hits: list[dict[str, str]] = []
        seen_labs: set[tuple[str, str, str]] = set()
        for row in self.labs:
            if not (
                row.get("interpretation") in {"R", "I", "S"}
                or "耐药" in row.get("interpretation", "")
            ):
                continue
            hit = {
                "test_name": row.get("test_name", ""),
                "result": row.get("result", ""),
                "interpretation": row.get("interpretation", ""),
            }
            key = (hit["test_name"], hit["result"], hit["interpretation"])
            if key in seen_labs:
                continue
            seen_labs.add(key)
            lab_hits.append(hit)
            if len(lab_hits) >= 5:
                break
        return {
            "strain_id": self.strain_id,
            "specimen_id": self.specimen_id,
            "isolate_id": self.isolate_id,
            "species": self.species,
            "serotype": self.serotype,
            "mlst_st": self.mlst_st,
            "amr_genes": list(dict.fromkeys(self.amr_genes))[:12],
            "plasmid_types": list(dict.fromkeys(self.plasmid_types))[:8],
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


@dataclass(frozen=True)
class ParsedDate:
    """日期值及其精度（1=年，2=月，3=日）。"""

    year: int
    month: int
    day: int
    precision: int
    start: date
    end: date


_DATE_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^(\d{4})$"), 1),
    (re.compile(r"^(\d{4})[-/.](\d{1,2})$"), 2),
    (re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T ].*)?$"), 3),
    (re.compile(r"^(\d{4})(\d{2})(\d{2})$"), 3),
    (re.compile(r"^(\d{4})(\d{2})$"), 2),
)


def parse_date(value: Any) -> ParsedDate | None:
    """严格解析文档允许的日期（YYYY / YYYY-MM / YYYY-MM-DD）。

    只接受以四位年份开头的 ISO 风格日期及紧凑 ``YYYYMMDD``/``YYYYMM``；
    ``05/01/2026`` 等歧义格式返回 ``None``，不再静默按数字切片。
    """
    raw = str(value if value is not None else "").strip()
    if not raw:
        return None
    for pattern, precision in _DATE_PATTERNS:
        match = pattern.match(raw)
        if match is None:
            continue
        try:
            year = int(match.group(1))
            month = int(match.group(2)) if precision >= 2 else 1
            day = int(match.group(3)) if precision >= 3 else 1
            if not 1 <= year <= 9999:
                return None
            start = date(year, month, day)
        except ValueError:
            return None
        if precision == 1:
            end = date(year + 1, 1, 1) if year < 9999 else date.max
        elif precision == 2:
            if month == 12:
                end = date(year + 1, 1, 1) if year < 9999 else date.max
            else:
                end = date(year, month + 1, 1)
        else:
            end = start + timedelta(days=1) if start < date.max else date.max
        return ParsedDate(year, start.month, start.day, precision, start, end)
    return None


def period_key(value: Any) -> str:
    """把日期降精度到时间桶（年或年月）；无法解析返回空串。"""
    parsed = parse_date(value)
    if parsed is None:
        return ""
    if parsed.precision >= 2:
        return f"{parsed.year:04d}-{parsed.month:02d}"
    return f"{parsed.year:04d}"


def _date_key(value: Any) -> tuple[int, str]:
    parsed = parse_date(value)
    if parsed is None:
        return 0, _text(value)
    return parsed.start.year * 10000 + parsed.start.month * 100 + parsed.start.day, ""


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _scalar_match(actual: Any, op: QueryOp, expected: Any, kind: str) -> bool:
    if op is QueryOp.EXISTS:
        present = _number(actual) is not None if kind == "number" else bool(actual)
        return present is bool(expected)
    if op in {QueryOp.IN, QueryOp.NOT_IN}:
        values = expected if isinstance(expected, list) else [expected]
        if kind in {"date", "number"}:
            if kind == "date" and parse_date(actual) is None:
                return False
            if kind == "number" and _number(actual) is None:
                return False
        hit = any(_scalar_eq(actual, item, kind) for item in values)
        return not hit if op is QueryOp.NOT_IN else hit
    if op is QueryOp.EQ:
        return _scalar_eq(actual, expected, kind)
    if op is QueryOp.NE:
        if kind in {"date", "number"} and _scalar_compare(actual, expected, kind) is None:
            return False
        return not _scalar_eq(actual, expected, kind)
    if op is QueryOp.CONTAINS:
        return _text(expected) in _text(actual)
    if op is QueryOp.GTE:
        if kind == "date":
            left, right = parse_date(actual), parse_date(expected)
            return left is not None and right is not None and left.end > right.start
        compared = _scalar_compare(actual, expected, kind)
        return compared is not None and compared >= 0
    if op is QueryOp.LTE:
        if kind == "date":
            left, right = parse_date(actual), parse_date(expected)
            return left is not None and right is not None and left.start < right.end
        compared = _scalar_compare(actual, expected, kind)
        return compared is not None and compared <= 0
    return False


def _scalar_eq(actual: Any, expected: Any, kind: str) -> bool:
    if kind == "date":
        left, right = parse_date(actual), parse_date(expected)
        if left is None or right is None:
            return False
        # 期望值的精度决定匹配区间：如 "2026-01" 覆盖整个一月，
        # 而实际只精确到月/年的日期也可被更粗的期望区间匹配。
        return right.start <= left.start and left.end <= right.end
    if kind == "number":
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
        date_left, date_right = parse_date(actual), parse_date(expected)
        if date_left is None or date_right is None:
            return None
        return (date_left.start > date_right.start) - (date_left.start < date_right.start)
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


def _is_negating_lab_condition(condition: QueryCondition) -> bool:
    return condition.op in {QueryOp.NE, QueryOp.NOT_IN} or (
        condition.op is QueryOp.EXISTS and bool(condition.value) is False
    )


def _positive_lab_condition(condition: QueryCondition) -> QueryCondition:
    if condition.op is QueryOp.NE:
        return condition.model_copy(update={"op": QueryOp.EQ})
    if condition.op is QueryOp.NOT_IN:
        return condition.model_copy(update={"op": QueryOp.IN})
    if condition.op is QueryOp.EXISTS:
        return condition.model_copy(update={"value": True})
    return condition


def _lab_positive_match(row: dict[str, str], condition: QueryCondition) -> bool:
    return _lab_condition(row, _positive_lab_condition(condition))


def _lab_negative_holds(subject: QuerySubject, condition: QueryCondition) -> bool:
    """否定谓词：不存在满足对应正条件的化验行（空实验室集合下为真）。"""
    positive = _positive_lab_condition(condition)
    return not any(_lab_positive_match(row, positive) for row in subject.labs)


def evaluate_condition(subject: QuerySubject, condition: QueryCondition) -> bool:
    spec = FIELD_REGISTRY[condition.field]
    if spec.source == "lab":
        if _is_negating_lab_condition(condition):
            return _lab_negative_holds(subject, condition)
        return any(_lab_positive_match(row, condition) for row in subject.labs)
    actual = subject.value(condition.field)
    if spec.kind == "list":
        return _list_match(actual, condition.op, condition.value)
    return _scalar_match(actual, condition.op, condition.value, spec.kind)


def evaluate_dsl(subject: QuerySubject, dsl: QueryDSL) -> bool:
    """行级语义：阳性化验条件须由同一化验行同时满足，否定条件按“无满足行”判定。

    - ``all`` 内的非化验条件为常量，必须全部为真；
    - 阳性化验条件（eq/in/contains/gte/lte/exists=true）在 ``all`` 与 ``any``
      之间共享同一行作用域：``exists row: all_lab(row) AND any_lab(row)``；
    - 否定化验谓词（ne/not_in/exists=false）等价于其正条件不存在满足行，
      因此空 ``labs`` 集合下 ``exists false``、``ne``、``not_in`` 为真；
    - ``any`` 中的非化验条件与否定化验谓词仍按 OR 组合。
    """
    nonlab_all = [
        c for c in dsl.all if FIELD_REGISTRY[c.field].source != "lab"
    ]
    if not all(evaluate_condition(subject, c) for c in nonlab_all):
        return False

    lab_all = [c for c in dsl.all if FIELD_REGISTRY[c.field].source == "lab"]
    lab_all_negative = [c for c in lab_all if _is_negating_lab_condition(c)]
    lab_all_positive = [c for c in lab_all if not _is_negating_lab_condition(c)]
    if not all(_lab_negative_holds(subject, c) for c in lab_all_negative):
        return False
    if lab_all_positive and not any(
        all(_lab_positive_match(row, c) for c in lab_all_positive)
        for row in subject.labs
    ):
        return False
    if not dsl.any:
        return True

    lab_any = [c for c in dsl.any if FIELD_REGISTRY[c.field].source == "lab"]
    nonlab_any = [c for c in dsl.any if FIELD_REGISTRY[c.field].source != "lab"]
    if any(evaluate_condition(subject, c) for c in nonlab_any):
        return True
    lab_any_negative = [c for c in lab_any if _is_negating_lab_condition(c)]
    if any(_lab_negative_holds(subject, c) for c in lab_any_negative):
        return True
    lab_any_positive = [c for c in lab_any if not _is_negating_lab_condition(c)]
    if not lab_any_positive:
        return False
    for row in subject.labs:
        if lab_all_positive and not all(
            _lab_positive_match(row, c) for c in lab_all_positive
        ):
            continue
        if any(_lab_positive_match(row, c) for c in lab_any_positive):
            return True
    return False


# ---------------------------------------------------------------------------
# 读取本地数据
# ---------------------------------------------------------------------------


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
                for r in conn.execute("PRAGMA table_info(strain_genotype_index)").fetchall()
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
    specimen_chunk = list(dict.fromkeys(
        specimen_ids[strain_id]
        for strain_id in chunk
        if specimen_ids.get(strain_id)
    ))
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
    home: Path, rows: list[sqlite3.Row], *, include_metadata: bool = True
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
        specimen_ids, isolate_ids = _identity_ids(home, ids)
    if include_metadata:
        metadata, labs = _read_metadata(home, ids, specimen_ids, isolate_ids)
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
) -> list[QuerySubject]:
    home = Path(home)
    rows = _read_index_rows(home, dsl=dsl, strain_ids=strain_ids)
    if limit is not None:
        rows = rows[: max(0, limit)]
    return _subjects_from_rows(home, rows, include_metadata=include_metadata)


def _load_subject_page(
    home: Path,
    dsl: QueryDSL,
    *,
    after_strain_id: str | None,
    limit: int,
) -> list[QuerySubject]:
    """按 strain_id keyset 分页加载求值对象（确定性遍历全量索引）。"""
    rows = _read_index_rows(
        home,
        dsl=dsl,
        after_strain_id=after_strain_id,
        limit=max(1, limit),
        order_by_strain_id=True,
    )
    return _subjects_from_rows(home, rows)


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


def _row_to_match(row: sqlite3.Row) -> HotspotMatch:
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
        seen_at=str(row["user_seen_at"] or row["seen_at"] or ""),
        dismissed_at=str(row["dismissed_at"] or ""),
    )


class HotspotStore:
    def __init__(
        self, home: Path | str, *, conn: sqlite3.Connection | None = None
    ) -> None:
        self.home = Path(home)
        self.db = research_db_path(home)
        self._owns_conn = conn is None
        if conn is not None:
            self._conn = conn
        else:
            migrate(self.db, RESEARCH_MIGRATIONS)
            self._conn = sqlite3.connect(
                str(self.db), isolation_level=None, timeout=30
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA busy_timeout = 30000")

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    def __enter__(self) -> HotspotStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """Write transaction serializing read-modify-write across connections.

        ``isolation_level=None`` means autocommit by default; matching
        reconciliation and add_matches need an explicit ``BEGIN IMMEDIATE`` so
        two watcher/scan connections cannot both observe "no row" and insert
        duplicates with different run ids.
        """
        if self._conn.in_transaction:
            yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        else:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")

    # ---- hotspots ---------------------------------------------------------
    def create_hotspot(
        self, title: str, question: str, tags: list[str], owner: str
    ) -> Hotspot:
        hotspot_id = f"hotspot-{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._transaction():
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
        if title is not None and not title.strip():
            raise QueryValidationError("hotspot title must not be empty")
        with self._transaction():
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
        queryer_id = f"queryer-{uuid.uuid4().hex[:12]}"
        now = _now()
        with self._transaction():
            self.get_hotspot(hotspot_id)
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
        with self._transaction():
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
        with self._transaction():
            queryer = self.get_queryer(queryer_id)
            match_ids = [
                str(row["match_id"])
                for row in self._conn.execute(
                    "SELECT match_id FROM research_query_matches WHERE queryer_id = ?",
                    (queryer_id,),
                ).fetchall()
            ]
            for chunk in _chunks(match_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM research_match_reads WHERE match_id IN ({placeholders})",  # noqa: S608
                    chunk,
                )
            self._conn.execute(
                "DELETE FROM research_query_matches WHERE queryer_id = ?",
                (queryer_id,),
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
        with self._transaction():
            queryer_ids = list(dict.fromkeys(str(row["queryer_id"]) for row in rows))
            live_queryers: dict[str, tuple[str, int]] = {}
            for chunk in _chunks(queryer_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                for qrow in self._conn.execute(
                    "SELECT queryer_id, hotspot_id, dsl_version"  # noqa: S608
                    f" FROM research_queryers WHERE queryer_id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    live_queryers[str(qrow["queryer_id"])] = (
                        str(qrow["hotspot_id"]),
                        int(qrow["dsl_version"]),
                    )
            for row in rows:
                qid = str(row["queryer_id"])
                hid = str(row["hotspot_id"])
                qver = int(row["queryer_version"])
                # Ignore rows from a stale scan whose queryer was deleted, moved,
                # or bumped to a newer DSL version before this transaction acquired
                # the write lock.
                if live_queryers.get(qid) != (hid, qver):
                    continue
                subject_type = str(row.get("subject_type", "strain"))
                subject_id = str(row["subject_id"])
                existing = self._conn.execute(
                    "SELECT match_id, run_id FROM research_query_matches"
                    " WHERE queryer_id = ? AND queryer_version = ?"
                    " AND subject_type = ? AND subject_id = ?"
                    " ORDER BY matched_at DESC, match_id DESC LIMIT 1",
                    (
                        qid,
                        qver,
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
                        hid,
                        qid,
                        qver,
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

    def reconcile_matches(
        self,
        queryer_id: str,
        queryer_version: int,
        keep_subject_ids: set[str],
        *,
        evaluated_subject_ids: set[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Remove matches for subjects that no longer satisfy the queryer.

        ``evaluated_subject_ids`` limits reconciliation to the incrementally
        evaluated subjects; ``None`` means full reconciliation across all
        existing matches of this queryer version. Also purges any lingering
        rows belonging to obsolete ``queryer_version`` values once the live
        version is verified inside the transaction. Returns removed
        ``(match_id, subject_id)`` pairs and deletes their per-user read rows.
        """
        with self._transaction():
            live_q = self._conn.execute(
                "SELECT dsl_version FROM research_queryers WHERE queryer_id = ?",
                (queryer_id,),
            ).fetchone()
            if live_q is None or int(live_q["dsl_version"]) != int(queryer_version):
                return []
            if evaluated_subject_ids is not None:
                if not evaluated_subject_ids:
                    return []
                candidates: list[tuple[str, str]] = []
                stale_removed: list[tuple[str, str]] = []
                ids_list = sorted(evaluated_subject_ids)
                for chunk in _chunks(ids_list, 500):
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        "SELECT match_id, subject_id FROM research_query_matches"  # noqa: S608
                        " WHERE queryer_id = ? AND queryer_version = ?"
                        " AND subject_type = 'strain'"
                        f" AND subject_id IN ({placeholders})",
                        [queryer_id, queryer_version, *chunk],
                    ).fetchall()
                    candidates.extend(
                        (str(row["match_id"]), str(row["subject_id"]))
                        for row in rows
                    )
                    stale_rows = self._conn.execute(
                        "SELECT match_id, subject_id FROM research_query_matches"  # noqa: S608
                        " WHERE queryer_id = ? AND queryer_version != ?"
                        " AND subject_type = 'strain'"
                        f" AND subject_id IN ({placeholders})",
                        [queryer_id, queryer_version, *chunk],
                    ).fetchall()
                    stale_removed.extend(
                        (str(row["match_id"]), str(row["subject_id"]))
                        for row in stale_rows
                    )
            else:
                rows = self._conn.execute(
                    "SELECT match_id, subject_id FROM research_query_matches"
                    " WHERE queryer_id = ? AND queryer_version = ?"
                    " AND subject_type = 'strain'",
                    (queryer_id, queryer_version),
                ).fetchall()
                candidates = [
                    (str(row["match_id"]), str(row["subject_id"])) for row in rows
                ]
                stale_rows = self._conn.execute(
                    "SELECT match_id, subject_id FROM research_query_matches"
                    " WHERE queryer_id = ? AND queryer_version != ?",
                    (queryer_id, queryer_version),
                ).fetchall()
                stale_removed = [
                    (str(row["match_id"]), str(row["subject_id"]))
                    for row in stale_rows
                ]
            removed = [
                (match_id, subject_id)
                for match_id, subject_id in candidates
                if subject_id not in keep_subject_ids
            ]
            removed.extend(stale_removed)
            if not removed:
                return []
            match_ids = [match_id for match_id, _ in removed]
            for chunk in _chunks(match_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM research_match_reads WHERE match_id IN ({placeholders})",  # noqa: S608
                    chunk,
                )
                self._conn.execute(
                    f"DELETE FROM research_query_matches WHERE match_id IN ({placeholders})",  # noqa: S608
                    chunk,
                )
            return removed

    def invalidate_matches(
        self,
        queryer_id: str,
        queryer_version: int,
        subject_ids: set[str],
    ) -> list[tuple[str, str]]:
        return self.reconcile_matches(
            queryer_id,
            queryer_version,
            set(),
            evaluated_subject_ids=subject_ids,
        )

    def delete_matches_for_queryer(self, queryer_id: str) -> None:
        with self._transaction():
            match_ids = [
                str(row["match_id"])
                for row in self._conn.execute(
                    "SELECT match_id FROM research_query_matches WHERE queryer_id = ?",
                    (queryer_id,),
                ).fetchall()
            ]
            for chunk in _chunks(match_ids, 500):
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM research_match_reads WHERE match_id IN ({placeholders})",  # noqa: S608
                    chunk,
                )
            self._conn.execute(
                "DELETE FROM research_query_matches WHERE queryer_id = ?",
                (queryer_id,),
            )

    def touch_queryer_run(self, queryer_id: str, *, matched: bool) -> None:
        now = _now()
        with self._transaction():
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

    def _match_where(
        self,
        hotspot_id: str,
        *,
        queryer_id: str | None,
        unseen_only: bool,
        include_dismissed: bool,
        user_id: str,
    ) -> tuple[str, list[Any]]:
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
        return " WHERE " + " AND ".join(clauses), args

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
        where, args = self._match_where(
            hotspot_id,
            queryer_id=queryer_id,
            unseen_only=unseen_only,
            include_dismissed=include_dismissed,
            user_id=user_id,
        )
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
            + " ORDER BY m.matched_at DESC, m.match_id DESC LIMIT ? OFFSET ?",
            [user_id, *args, max(1, min(limit, 500)), max(0, offset)],
        ).fetchall()
        return [_row_to_match(row) for row in rows], total

    def iter_matches(
        self,
        hotspot_id: str,
        *,
        queryer_id: str | None = None,
        unseen_only: bool = False,
        include_dismissed: bool = False,
        user_id: str = "cli",
        batch_size: int = 500,
        match_ids: list[str] | None = None,
    ) -> Iterator[HotspotMatch]:
        """确定性 keyset 分页读取全部命中（不受 list_matches 的 500 上限影响）。"""
        if match_ids is not None and not match_ids:
            return
        wanted = set(match_ids) if match_ids is not None else None
        page_size = max(1, min(batch_size, 500))
        last: tuple[str, str] | None = None
        while True:
            where, args = self._match_where(
                hotspot_id,
                queryer_id=queryer_id,
                unseen_only=unseen_only,
                include_dismissed=include_dismissed,
                user_id=user_id,
            )
            where_sql = where
            select_args = [user_id, *args]
            if last is not None:
                where_sql += " AND (m.matched_at < ? OR (m.matched_at = ? AND m.match_id < ?))"
                select_args.extend([last[0], last[0], last[1]])
            select_args.append(page_size)
            rows = self._conn.execute(
                "SELECT m.*, q.name AS queryer_name, r.seen_at AS user_seen_at"  # noqa: S608
                " FROM research_query_matches m"
                " LEFT JOIN research_queryers q ON q.queryer_id = m.queryer_id"
                " LEFT JOIN research_match_reads r ON r.match_id = m.match_id"
                " AND r.user_id = ?"
                + where_sql
                + " ORDER BY m.matched_at DESC, m.match_id DESC LIMIT ?",
                select_args,
            ).fetchall()
            if not rows:
                return
            for row in rows:
                item = _row_to_match(row)
                if wanted is None or item.match_id in wanted:
                    yield item
            last = (str(rows[-1]["matched_at"]), str(rows[-1]["match_id"]))
            if len(rows) < page_size:
                return

    def mark_seen(
        self,
        hotspot_id: str,
        match_ids: list[str] | None = None,
        *,
        user_id: str = "cli",
    ) -> int:
        if match_ids is not None and len(match_ids) == 0:
            return 0
        base_clauses = [
            "m.hotspot_id = ?",
            "m.dismissed_at = ''",
            "m.seen_at = ''",
            "NOT EXISTS (SELECT 1 FROM research_match_reads r"
            " WHERE r.match_id = m.match_id AND r.user_id = ?)",
        ]
        with self._transaction():
            found_ids: list[str] = []
            if match_ids is None:
                rows = self._conn.execute(
                    "SELECT m.match_id FROM research_query_matches m WHERE "  # noqa: S608
                    + " AND ".join(base_clauses),
                    [hotspot_id, user_id],
                ).fetchall()
                found_ids = [str(row["match_id"]) for row in rows]
            else:
                unique_ids = list(dict.fromkeys(str(mid) for mid in match_ids))
                for start in range(0, len(unique_ids), 500):
                    chunk = unique_ids[start : start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    clauses = [*base_clauses, f"m.match_id IN ({placeholders})"]
                    rows = self._conn.execute(
                        "SELECT m.match_id FROM research_query_matches m WHERE "  # noqa: S608
                        + " AND ".join(clauses),
                        [hotspot_id, user_id, *chunk],
                    ).fetchall()
                    found_ids.extend(str(row["match_id"]) for row in rows)
            if not found_ids:
                return 0
            now = _now()
            before = self._conn.total_changes
            self._conn.executemany(
                "INSERT OR IGNORE INTO research_match_reads (match_id, user_id, seen_at)"
                " VALUES (?,?,?)",
                [(mid, user_id, now) for mid in found_ids],
            )
            return self._conn.total_changes - before

    def dismiss_match(self, match_id: str, *, user_id: str = "cli") -> bool:
        now = _now()
        with self._transaction():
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
            " INNER JOIN research_hotspots h ON h.hotspot_id = m.hotspot_id"
            " WHERE h.status = 'active' AND m.seen_at = '' AND m.dismissed_at = ''"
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
            with store._transaction():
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
            return {
                "subjects": 0,
                "queryers": 0,
                "invalid_queryers": 0,
                "new_matches": 0,
                "removed_matches": 0,
            }
        subjects = load_subjects(self.home, strain_ids=ids)
        by_id = {subject.strain_id: subject for subject in subjects}
        new_matches = 0
        removed_matches = 0
        scanned = 0
        invalid = 0
        evaluated_ids = set(ids)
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
                matched_ids: set[str] = set()
                for strain_id in ids:
                    subject = by_id.get(strain_id)
                    if subject is None or not evaluate_dsl(subject, parsed):
                        continue
                    matched_ids.add(strain_id)
                    rows.append(
                        self._match_row(
                            queryer, subject, parsed, run_id=run_id, task_id=task_id
                        )
                    )
                inserted = store.add_matches(rows)
                removed = store.reconcile_matches(
                    queryer.queryer_id,
                    queryer.dsl_version,
                    matched_ids,
                    evaluated_subject_ids=evaluated_ids,
                )
                new_matches += inserted
                removed_matches += len(removed)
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
                if removed:
                    store.append_event(
                        queryer.hotspot_id,
                        "queryer.unmatched",
                        actor,
                        {
                            "queryer_id": queryer.queryer_id,
                            "queryer_version": queryer.dsl_version,
                            "removed_matches": len(removed),
                            "match_ids": [match_id for match_id, _ in removed],
                            "subject_ids": sorted(
                                {subject_id for _, subject_id in removed}
                            ),
                            "task_id": task_id,
                            "run_id": run_id,
                        },
                        queryer_id=queryer.queryer_id,
                    )
        return {
            "subjects": len(ids),
            "queryers": scanned,
            "invalid_queryers": invalid,
            "new_matches": new_matches,
            "removed_matches": removed_matches,
        }

    def scan_all(
        self,
        *,
        task_id: str = "",
        run_id: str = "",
        actor: str = "system",
    ) -> dict[str, Any]:
        """全量对账所有活跃查询器（未知受影响主体的保守回退入口）。"""
        results: list[dict[str, Any]] = []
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
                results.append(
                    self._scan_queryer(
                        store,
                        queryer,
                        parsed,
                        actor=actor,
                        task_id=task_id,
                        run_id=run_id,
                    )
                )
        return {
            "queryers": len(results),
            "invalid_queryers": invalid,
            "new_matches": sum(int(item["new_matches"]) for item in results),
            "removed_matches": sum(int(item["removed_matches"]) for item in results),
        }

    def _scan_queryer(
        self,
        store: HotspotStore,
        queryer: Queryer,
        dsl: QueryDSL,
        *,
        actor: str,
        task_id: str = "",
        run_id: str = "",
    ) -> dict[str, Any]:
        page_size = max(1, int(MAX_BACKFILL))
        after_strain_id: str | None = None
        matched_ids: set[str] = set()
        scanned = 0
        inserted = 0
        while True:
            page = _load_subject_page(
                self.home,
                dsl,
                after_strain_id=after_strain_id,
                limit=page_size,
            )
            if not page:
                break
            rows: list[dict[str, Any]] = []
            for subject in page:
                if not evaluate_dsl(subject, dsl):
                    continue
                matched_ids.add(subject.strain_id)
                rows.append(
                    self._match_row(
                        queryer,
                        subject,
                        dsl,
                        run_id=run_id,
                        task_id=task_id,
                    )
                )
            scanned += len(page)
            inserted += store.add_matches(rows)
            after_strain_id = page[-1].strain_id
            if len(page) < page_size:
                break
        removed = store.reconcile_matches(
            queryer.queryer_id, queryer.dsl_version, matched_ids
        )
        store.touch_queryer_run(queryer.queryer_id, matched=bool(matched_ids))
        if inserted:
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
        if removed:
            store.append_event(
                queryer.hotspot_id,
                "queryer.unmatched",
                actor,
                {
                    "queryer_id": queryer.queryer_id,
                    "queryer_version": queryer.dsl_version,
                    "removed_matches": len(removed),
                    "match_ids": [match_id for match_id, _ in removed],
                    "subject_ids": sorted(
                        {subject_id for _, subject_id in removed}
                    ),
                    "task_id": task_id,
                    "run_id": run_id,
                },
                queryer_id=queryer.queryer_id,
            )
        return {
            "queryer_id": queryer.queryer_id,
            "scanned": scanned,
            "matched": len(matched_ids),
            "new_matches": inserted,
            "removed_matches": len(removed),
            "truncated": False,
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
    ) -> Claim:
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
        # Claim 证据必须与报告 SHA256 绑定同一不可变快照：只读取报告
        # summary_json 中冻结的 match_ids/queryer_ids，不重新查询实时命中。
        snapshot = report.summary.get("snapshot")
        snapshot_dict = snapshot if isinstance(snapshot, dict) else {}
        raw_match_ids = report.summary.get("match_ids")
        if not isinstance(raw_match_ids, list):
            raw_match_ids = snapshot_dict.get("match_ids")
        raw_queryer_ids = report.summary.get("queryer_ids")
        if not isinstance(raw_queryer_ids, list):
            raw_queryer_ids = snapshot_dict.get("queryer_ids")
        match_ids = [
            str(item) for item in (raw_match_ids or []) if str(item).strip()
        ]
        queryer_ids = [
            str(item) for item in (raw_queryer_ids or []) if str(item).strip()
        ]
        with self._store() as store:
            store.get_hotspot(hotspot_id)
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
            "queryer_ids": queryer_ids,
            "match_ids": match_ids,
            "match_total": len(match_ids),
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
            all_matches = list(
                store.iter_matches(hotspot_id, include_dismissed=True)
            )
        active_matches = [m for m in all_matches if not m.dismissed_at]
        if match_ids is not None:
            requested = [str(item) for item in match_ids]
            if not requested:
                raise QueryValidationError("no matches to promote")
            by_id = {m.match_id: m for m in all_matches}
            unknown = sorted(set(requested) - set(by_id))
            if unknown:
                raise QueryValidationError(
                    "unknown match_ids: " + ", ".join(unknown[:10])
                )
            dismissed = sorted(
                {mid for mid in requested if by_id[mid].dismissed_at}
            )
            if dismissed:
                raise QueryValidationError(
                    "dismissed match_ids cannot be promoted: "
                    + ", ".join(dismissed[:10])
                )
            matches = [by_id[mid] for mid in dict.fromkeys(requested)]
        else:
            matches = active_matches
        if not matches:
            raise QueryValidationError("no matches to promote")
        selected_match_ids = [m.match_id for m in matches]
        members: list[dict[str, str]] = []
        seen: set[str] = set()
        seen_datasets: set[str] = set()
        for match in matches:
            isolate_id = match.isolate_id or match.subject_id
            if not isolate_id or isolate_id in seen:
                continue
            seen.add(isolate_id)
            dataset_id = (
                match.subject_id
                if (
                    match.subject_id
                    and match.subject_id != isolate_id
                    and match.subject_id not in seen_datasets
                )
                else ""
            )
            if dataset_id:
                seen_datasets.add(dataset_id)
            members.append(
                {
                    "isolate_id": isolate_id,
                    "dataset_id": dataset_id,
                    "run_id": match.run_id,
                }
            )
        from bacmap.research.store import research_transaction

        genes: list[str] = []
        outcomes: list[str] = []
        if create_plan:
            from bacmap.research.hotspot_mining import summarize_hotspot

            mining = summarize_hotspot(
                self.home,
                hotspot_id,
                background="same_species",
                min_matches=1,
                match_ids=selected_match_ids,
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

        plan = None
        plan_warnings: list[str] = []
        with research_transaction(self.home) as conn:
            service = ResearchObjectService(self.home, conn=conn)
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
                    "match_ids": selected_match_ids,
                },
                name=f"{hotspot.title} 命中集",
                actor=actor,
            )
            if create_plan:
                if genes:
                    # 计划只能基于冻结队列；提升是命中集快照，冻结成员后再建草案。
                    cohort = service.freeze_cohort(cohort.cohort_id, actor)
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
                                "match_ids": selected_match_ids,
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
            with HotspotStore(self.home, conn=conn) as store:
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
