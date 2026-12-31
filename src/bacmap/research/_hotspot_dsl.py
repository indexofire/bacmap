"""Controlled query DSL, field whitelist, date parser, and evaluator for hotspots."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_CONDITIONS = 32
MAX_VALUES = 100
MAX_VALUE_LENGTH = 200
MAX_PREVIEW = 20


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
    {
        QueryOp.EQ,
        QueryOp.NE,
        QueryOp.IN,
        QueryOp.NOT_IN,
        QueryOp.CONTAINS,
        QueryOp.EXISTS,
    }
)
_LIST_OPS = frozenset(
    {
        QueryOp.CONTAINS_ANY,
        QueryOp.CONTAINS_ALL,
        QueryOp.CONTAINS_NONE,
        QueryOp.EXISTS,
    }
)
_DATE_OPS = frozenset(
    {
        QueryOp.EQ,
        QueryOp.NE,
        QueryOp.GTE,
        QueryOp.LTE,
        QueryOp.IN,
        QueryOp.NOT_IN,
        QueryOp.EXISTS,
    }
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
        if (
            kind in {"date", "number"}
            and _scalar_compare(actual, expected, kind) is None
        ):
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
        return (date_left.start > date_right.start) - (
            date_left.start < date_right.start
        )
    text_left, text_right = _text(actual), _text(expected)
    return (text_left > text_right) - (text_left < text_right)


def _list_match(actual: Any, op: QueryOp, expected: Any) -> bool:
    values = [str(item) for item in actual] if isinstance(actual, list) else []
    if op is QueryOp.EXISTS:
        return bool(values) is bool(expected)
    wanted = (
        [str(item) for item in expected] if isinstance(expected, list) else [expected]
    )
    matched = [
        any(_text(item) in _text(value) for value in values) for item in wanted
    ]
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
    nonlab_all = [c for c in dsl.all if FIELD_REGISTRY[c.field].source != "lab"]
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
